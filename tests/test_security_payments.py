"""Security tests for auth, email verification, payments, webhooks, and premium access.

Runs against a throwaway SQLite file. The real .env (production Neon) is never loaded:
LUMORA_ENV_FILE points at a file that does not exist. Midtrans and email calls are mocked,
so nothing leaves this machine.

    python -m unittest tests.test_security_payments -v
"""
import hashlib
import os
import re
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="lumora-test-")
os.environ.update({
    "LUMORA_ENV_FILE": os.path.join(_TMP, "no-such.env"),
    "DATABASE_URL": "sqlite:///" + os.path.join(_TMP, "test.db").replace("\\", "/"),
    "SECRET_KEY": "test-secret-key-for-unit-tests-only",
    "COOKIE_SECURE": "false",
    "PAYMENT_SANDBOX_SIMULATOR": "false",
    "MIDTRANS_SERVER_KEY": "SB-Mid-server-UNITTEST-NOT-A-REAL-KEY",
    "MIDTRANS_IS_PRODUCTION": "false",
    "OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "RESEND_API_KEY": "", "EMAIL_FROM": "",
    "APP_BASE_URL": "http://testserver",
})

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import payments  # noqa: E402
from sqlmodel import create_engine  # noqa: E402

# Another test module may have imported `database` first with an in-memory SQLite URL
# (each connection gets an empty DB). Always point the app at this module's own file DB.
database.engine = create_engine(os.environ["DATABASE_URL"] if "test.db" in os.environ["DATABASE_URL"]
                                else "sqlite:///" + os.path.join(_TMP, "test.db").replace("\\", "/"),
                                connect_args={"check_same_thread": False})
engine = database.engine
create_db_and_tables = database.create_db_and_tables
from models import (Arcana, Entitlement, Order, Payment, RateLimit, Reading, Service, TarotCard, User,  # noqa: E402
                    WebhookEvent, ZodiacSign, utcnow)
from security import hash_password  # noqa: E402

SERVER_KEY = os.environ["MIDTRANS_SERVER_KEY"]
PASSWORD = "correct horse battery"
GATEWAY = {}   # order_code -> fake Midtrans Status API response
EMAILS = []    # (to, link)


def fake_fetch_status(order_code):
    return GATEWAY.get(order_code, {"status_code": "404"})


def fake_create_snap(order_code, amount, *args, **kwargs):
    return f"https://app.sandbox.midtrans.com/snap/v4/redirection/{order_code}"


def fake_send_verification_email(to, name, link, changing_email=False):
    EMAILS.append((to, link))


def signed(order_code, status_code, gross_amount, **extra):
    body = {"order_id": order_code, "status_code": status_code, "gross_amount": gross_amount, **extra}
    body["signature_key"] = hashlib.sha512(f"{order_code}{status_code}{gross_amount}{SERVER_KEY}".encode()).hexdigest()
    return body


def csrf_of(client, path="/login"):
    html = client.get(path).text
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def setUpModule():
    create_db_and_tables()
    with Session(engine) as s:
        s.add_all([Service(code="chat", name="Chat Analysis", price=10000),
                   Service(code="tarot", name="Personalized Tarot", price=5000),
                   Service(code="matrix", name="Destiny Matrix", price=10000)])
        s.add(ZodiacSign(name="Capricorn", start_month=1, start_day=1, end_month=12, end_day=31,
                         element="Earth", traits="Practical"))
        for n in range(1, 23):
            s.add(Arcana(number=n, name=f"Arcana {n}", keywords="test"))
        for name in ("The Fool", "The Magician", "The Star", "The Moon"):
            s.add(TarotCard(name=name, suit="Major Arcana", upright=f"{name} upright", reversed_meaning=f"{name} reversed"))
        s.commit()
    for patcher in (mock.patch.object(payments, "fetch_status", fake_fetch_status),
                    mock.patch.object(payments, "create_snap", fake_create_snap),
                    mock.patch.object(main, "send_verification_email", fake_send_verification_email)):
        patcher.start()


def tearDownModule():
    mock.patch.stopall()


class Base(unittest.TestCase):
    def setUp(self):
        GATEWAY.clear()
        EMAILS.clear()
        with Session(engine) as s:  # every test starts with fresh rate-limit counters
            for row in s.exec(select(RateLimit)).all():
                s.delete(row)
            s.commit()

    def make_user(self, email, verified=True):
        with Session(engine) as s:
            user = User(name="Tester", email=email, password_hash=hash_password(PASSWORD),
                        birth_date=date(2000, 5, 17), email_verified_at=utcnow() if verified else None)
            s.add(user)
            s.commit()
            return user.id

    def login(self, email, password=PASSWORD):
        client = TestClient(main.app)
        r = client.post("/login", data={"email": email, "password": password, "csrf_token": csrf_of(client)},
                        follow_redirects=False)
        return client, r

    def logged_in(self, email):
        client, r = self.login(email)
        self.assertEqual(r.status_code, 303, r.text[:300])
        return client

    def order(self, order_id):
        with Session(engine) as s:
            return s.get(Order, order_id)


class RegistrationAndVerification(Base):
    def test_invalid_email_is_rejected(self):
        client = TestClient(main.app)
        for bad in ("abc", "a@b", "a b@example.com", "x@example", "x@@example.com"):
            r = client.post("/register", data={"name": "A", "email": bad, "password": PASSWORD,
                                               "csrf_token": csrf_of(client, "/register")})
            self.assertEqual(r.status_code, 400, bad)

    def test_register_requires_verification_before_login(self):
        client = TestClient(main.app)
        r = client.post("/register", data={"name": "New", "email": "new@example.com", "password": PASSWORD,
                                           "csrf_token": csrf_of(client, "/register")}, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/verify/sent")
        self.assertEqual(len(EMAILS), 1)
        _, r = self.login("new@example.com")
        self.assertEqual(r.status_code, 403)  # correct password, but email not verified
        token = EMAILS[0][1].split("token=")[1]
        client = TestClient(main.app)
        r = client.post("/verify-email", data={"token": token, "csrf_token": csrf_of(client, "/verify/resend")},
                        follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = client.post("/verify-email", data={"token": token, "csrf_token": csrf_of(client, "/verify/resend")})
        self.assertEqual(r.status_code, 400)  # single use
        self.logged_in("new@example.com")

    def test_forged_or_expired_token_fails(self):
        client = TestClient(main.app)
        r = client.post("/verify-email", data={"token": "forged", "csrf_token": csrf_of(client, "/verify/resend")})
        self.assertEqual(r.status_code, 400)

    def test_duplicate_registration_gives_same_answer_and_no_new_account(self):
        self.make_user("dup@example.com")
        client = TestClient(main.app)
        r = client.post("/register", data={"name": "Evil", "email": "DUP@example.com", "password": "another-pass",
                                           "csrf_token": csrf_of(client, "/register")}, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/verify/sent")
        with Session(engine) as s:
            self.assertEqual(len(s.exec(select(User).where(User.email == "dup@example.com")).all()), 1)
        self.assertEqual(EMAILS, [])  # verified account: nothing sent

    def test_resend_is_generic_and_rate_limited(self):
        self.make_user("unver@example.com", verified=False)
        client = TestClient(main.app)
        for _ in range(5):
            r = client.post("/verify/resend", data={"email": "unver@example.com", "csrf_token": csrf_of(client, "/verify/resend")})
            self.assertEqual(r.status_code, 200)
        self.assertEqual(len(EMAILS), 3)  # 3 per hour per address
        r = client.post("/verify/resend", data={"email": "nobody@example.com", "csrf_token": csrf_of(client, "/verify/resend")})
        self.assertIn("If that address can be used", r.text)

    def test_password_is_bcrypt(self):
        self.make_user("hash@example.com")
        with Session(engine) as s:
            user = s.exec(select(User).where(User.email == "hash@example.com")).one()
            self.assertTrue(user.password_hash.startswith("$2b$12$"))


class LoginAndSessions(Base):
    def test_errors_do_not_reveal_which_emails_exist(self):
        self.make_user("known@example.com")
        _, unknown = self.login("unknown@example.com")
        _, wrong = self.login("known@example.com", "wrong-password")
        self.assertIn("Email or password is incorrect", unknown.text)
        self.assertIn("Email or password is incorrect", wrong.text)

    def test_login_is_rate_limited(self):
        self.make_user("brute@example.com")
        codes = [self.login("brute@example.com", f"guess{i}")[1].status_code for i in range(12)]
        self.assertIn(429, codes)

    def test_logout_revokes_a_copied_cookie(self):
        self.make_user("logout@example.com")
        client = self.logged_in("logout@example.com")
        stolen = dict(client.cookies)
        client.post("/logout", data={"csrf_token": csrf_of(client, "/dashboard")})
        attacker = TestClient(main.app, cookies=stolen)
        r = attacker.get("/dashboard", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/login"))

    def test_email_change_needs_password_and_confirmation(self):
        uid = self.make_user("owner@example.com")
        client = self.logged_in("owner@example.com")
        data = {"name": "Tester", "email": "attacker@example.com", "birth_date": "2000-05-17",
                "csrf_token": csrf_of(client, "/profile")}
        r = client.post("/profile", data=data)
        self.assertEqual(r.status_code, 400)
        r = client.post("/profile", data={**data, "current_password": PASSWORD}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with Session(engine) as s:
            self.assertEqual(s.get(User, uid).email, "owner@example.com")  # unchanged until confirmed
        self.assertEqual(EMAILS[0][0], "attacker@example.com")

    def test_security_headers(self):
        r = TestClient(main.app).get("/login")
        self.assertIn("frame-ancestors 'none'", r.headers["content-security-policy"])
        self.assertEqual(r.headers["x-frame-options"], "DENY")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")


class Payments(Base):
    def chat_order(self, client):
        r = client.post("/chat/unlock", data={"csrf_token": csrf_of(client, "/chat"), "amount": "1", "price": "1"},
                        follow_redirects=False)
        return int(r.headers["location"].rsplit("/", 1)[1])

    def test_chat_is_locked_without_payment(self):
        self.make_user("free@example.com")
        client = self.logged_in("free@example.com")
        r = client.post("/chat/analyze", data={"consent": "yes", "csrf_token": csrf_of(client, "/chat")},
                        files={"chat_file": ("chat.txt", b"x", "text/plain")})
        self.assertEqual(r.status_code, 402)

    def test_price_comes_from_server_not_from_request(self):
        self.make_user("price@example.com")
        client = self.logged_in("price@example.com")
        order = self.order(self.chat_order(client))
        self.assertEqual(order.amount, 10000)
        r = client.post(f"/orders/{order.id}/pay", data={"csrf_token": csrf_of(client, "/chat"), "amount": "1"},
                        follow_redirects=False)
        self.assertTrue(r.headers["location"].startswith("https://app.sandbox.midtrans.com/"))

    def test_sandbox_simulator_is_disabled(self):
        self.make_user("sim@example.com")
        client = self.logged_in("sim@example.com")
        oid = self.chat_order(client)
        r = client.post(f"/orders/{oid}/sandbox-pay", data={"csrf_token": csrf_of(client, "/chat")})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.order(oid).status, "pending")

    def test_webhook_rejects_bad_signature_and_tampered_amount(self):
        self.make_user("hook@example.com")
        client = self.logged_in("hook@example.com")
        order = self.order(self.chat_order(client))
        fake = signed(order.order_code, "200", "10000.00", transaction_status="settlement")
        fake["signature_key"] = "0" * 128
        r = TestClient(main.app).post("/payments/midtrans/notification", json=fake)
        self.assertEqual(r.status_code, 401)
        cheap = signed(order.order_code, "200", "1.00", transaction_status="settlement", transaction_id="t1")
        GATEWAY[order.order_code] = {**cheap, "gross_amount": "1.00"}
        r = TestClient(main.app).post("/payments/midtrans/notification", json=cheap)
        self.assertEqual(r.json()["status"], "rejected")
        self.assertEqual(self.order(order.id).status, "pending")

    def test_webhook_payload_is_rechecked_with_status_api(self):
        self.make_user("recheck@example.com")
        client = self.logged_in("recheck@example.com")
        order = self.order(self.chat_order(client))
        GATEWAY[order.order_code] = {"order_id": order.order_code, "gross_amount": "10000.00",
                                     "transaction_status": "pending", "transaction_id": "t-pend"}
        # Signed "settlement" notification, but Midtrans itself still says pending.
        body = signed(order.order_code, "200", "10000.00", transaction_status="settlement", transaction_id="t-pend")
        TestClient(main.app).post("/payments/midtrans/notification", json=body)
        self.assertEqual(self.order(order.id).status, "pending")

    def test_success_unlocks_chat_once_and_duplicates_are_ignored(self):
        uid = self.make_user("paid@example.com")
        client = self.logged_in("paid@example.com")
        order = self.order(self.chat_order(client))
        status = {"order_id": order.order_code, "status_code": "200", "gross_amount": "10000.00",
                  "transaction_status": "settlement", "transaction_id": "t-ok", "payment_type": "qris"}
        GATEWAY[order.order_code] = status
        body = signed(order.order_code, "200", "10000.00", transaction_status="settlement", transaction_id="t-ok")
        first = TestClient(main.app).post("/payments/midtrans/notification", json=body).json()
        second = TestClient(main.app).post("/payments/midtrans/notification", json=body).json()
        self.assertEqual((first["status"], second["status"]), ("ok", "duplicate"))
        with Session(engine) as s:
            self.assertEqual(s.get(Order, order.id).status, "paid")
            self.assertEqual(len(s.exec(select(Entitlement).where(Entitlement.user_id == uid)).all()), 1)
            self.assertEqual(len(s.exec(select(WebhookEvent).where(WebhookEvent.order_code == order.order_code)).all()), 1)
            payment = s.exec(select(Payment).where(Payment.order_id == order.id)).one()
            self.assertEqual((payment.gateway_ref, payment.amount, payment.status), ("t-ok", 10000, "settlement"))
        # Later "expire" cannot downgrade a paid order.
        GATEWAY[order.order_code] = {**status, "transaction_status": "expire", "transaction_id": "t-ok"}
        TestClient(main.app).post("/payments/midtrans/notification",
                                  json=signed(order.order_code, "407", "10000.00", transaction_status="expire"))
        self.assertEqual(self.order(order.id).status, "paid")
        # Paywall now passes (consent error instead of 402).
        r = client.post("/chat/analyze", data={"csrf_token": csrf_of(client, "/chat")},
                        files={"chat_file": ("chat.txt", b"x", "text/plain")})
        self.assertEqual(r.status_code, 400)
        # Second unlock does not create a new order.
        r = client.post("/chat/unlock", data={"csrf_token": csrf_of(client, "/chat")}, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/chat")

    def test_failed_and_pending_statuses(self):
        self.make_user("states@example.com")
        client = self.logged_in("states@example.com")
        order = self.order(self.chat_order(client))
        GATEWAY[order.order_code] = {"order_id": order.order_code, "gross_amount": "10000.00",
                                     "transaction_status": "pending", "transaction_id": "t-s"}
        client.post(f"/orders/{order.id}/check", data={"csrf_token": csrf_of(client, "/chat")})
        self.assertEqual(self.order(order.id).status, "pending")
        GATEWAY[order.order_code]["transaction_status"] = "deny"
        client.post(f"/orders/{order.id}/check", data={"csrf_token": csrf_of(client, "/chat")})
        self.assertEqual(self.order(order.id).status, "failed")
        r = client.post("/chat/analyze", data={"consent": "yes", "csrf_token": csrf_of(client, "/chat")},
                        files={"chat_file": ("chat.txt", b"x", "text/plain")})
        self.assertEqual(r.status_code, 402)

    def test_finish_redirect_query_is_not_trusted(self):
        self.make_user("finish@example.com")
        client = self.logged_in("finish@example.com")
        order = self.order(self.chat_order(client))
        client.get(f"/orders/finish?order_id={order.order_code}&status_code=200&transaction_status=settlement")
        self.assertEqual(self.order(order.id).status, "pending")

    def test_other_users_cannot_see_or_touch_orders(self):
        self.make_user("alice@example.com")
        self.make_user("bob@example.com")
        alice = self.logged_in("alice@example.com")
        oid = self.chat_order(alice)
        bob = self.logged_in("bob@example.com")
        token = csrf_of(bob, "/chat")
        self.assertEqual(bob.get(f"/orders/{oid}").status_code, 404)
        self.assertEqual(bob.post(f"/orders/{oid}/pay", data={"csrf_token": token}).status_code, 404)
        self.assertEqual(bob.post(f"/orders/{oid}/check", data={"csrf_token": token}).status_code, 404)
        self.assertNotIn(self.order(oid).order_code, bob.get("/orders").text)
        self.assertEqual(TestClient(main.app).get(f"/orders/{oid}", follow_redirects=False).status_code, 303)

    def test_tarot_and_chat_are_separate_products(self):
        uid = self.make_user("tarot@example.com")
        with Session(engine) as s:  # this user already owns Chat Analysis
            chat = s.exec(select(Service).where(Service.code == "chat")).one()
            paid = Order(user_id=uid, service_id=chat.id, amount=10000, status="paid", order_code="ORD-CHATPAID01")
            s.add(paid); s.flush()
            s.add(Entitlement(user_id=uid, product="chat", order_id=paid.id)); s.commit()
            chat_order_id = paid.id
        client = self.logged_in("tarot@example.com")
        r = client.post("/tarot/draw", data={"question": "Should I change jobs?", "birth_date": "2000-05-17",
                                             "csrf_token": csrf_of(client, "/tarot")}, follow_redirects=False)
        reading_id = int(r.headers["location"].split("reading=")[1].split("&")[0])
        self.assertIn('data-unlocked="false"', client.get(f"/tarot?reading={reading_id}").text)
        with Session(engine) as s:  # pointing the reading at the paid chat order must not unlock tarot
            reading = s.get(Reading, reading_id); reading.order_id = chat_order_id; s.add(reading); s.commit()
        self.assertIn('data-unlocked="false"', client.get(f"/tarot?reading={reading_id}").text)
        r = client.post(f"/tarot/{reading_id}/unlock", data={"csrf_token": csrf_of(client, "/tarot")}, follow_redirects=False)
        order = self.order(int(r.headers["location"].rsplit("/", 1)[1]))
        self.assertEqual(order.amount, 5000)
        GATEWAY[order.order_code] = {"order_id": order.order_code, "gross_amount": "5000.00",
                                     "transaction_status": "settlement", "transaction_id": "t-tarot"}
        TestClient(main.app).post("/payments/midtrans/notification",
                                  json=signed(order.order_code, "200", "5000.00", transaction_status="settlement"))
        page = client.get(f"/tarot?reading={reading_id}").text
        self.assertIn('data-unlocked="true"', page)
        self.assertIn("Life Path", page)
        bob_id = self.make_user("peek@example.com")
        bob = self.logged_in("peek@example.com")
        self.assertNotIn("Should I change jobs?", bob.get(f"/tarot?reading={reading_id}").text)
        self.assertEqual(bob.get(f"/reports/{reading_id}").status_code, 404)
        del bob_id

    def test_expired_order_cannot_be_paid(self):
        self.make_user("late@example.com")
        client = self.logged_in("late@example.com")
        oid = self.chat_order(client)
        with Session(engine) as s:
            order = s.get(Order, oid); order.expires_at = utcnow() - timedelta(seconds=1); s.add(order); s.commit()
        r = client.post(f"/orders/{oid}/pay", data={"csrf_token": csrf_of(client, "/chat")}, follow_redirects=False)
        self.assertEqual(r.headers["location"], f"/orders/{oid}")
        self.assertEqual(self.order(oid).status, "expired")


if __name__ == "__main__":
    unittest.main()
