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
# LUMORA_TEST_DATABASE_URL: jalankan tes yang sama di PostgreSQL (mis. branch Neon sementara, JANGAN production).
_PG = os.environ.get("LUMORA_TEST_DATABASE_URL", "")
if _PG:
    database.engine = create_engine(_PG.replace("postgresql://", "postgresql+psycopg2://", 1), pool_pre_ping=True)
else:
    database.engine = create_engine(os.environ["DATABASE_URL"] if "test.db" in os.environ["DATABASE_URL"]
                                    else "sqlite:///" + os.path.join(_TMP, "test.db").replace("\\", "/"),
                                    connect_args={"check_same_thread": False})
engine = database.engine
create_db_and_tables = database.create_db_and_tables
from models import (Arcana, EmailToken, Entitlement, LoginSession, Order, Payment, RateLimit, Reading, Service, TarotCard, User,  # noqa: E402
                    WebhookEvent, ZodiacSign, utcnow)
from security import hash_password, issue_email_token, open_totp_secret, totp_code, verify_password, verify_totp  # noqa: E402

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


RESETS = []    # (to, link) for password reset emails


def fake_reset_email(to, name, link):
    RESETS.append((to, link))


def token_of(link):
    return re.search(r"token=([^&]+)", link).group(1)


TOTP_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 test key "12345678901234567890"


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
                    mock.patch.object(main, "send_verification_email", fake_send_verification_email),
                    mock.patch.object(main, "send_password_reset_email", fake_reset_email)):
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

    def logged_in_2fa(self, email, at=None):
        client, r = self.login(email)
        self.assertEqual(r.headers.get("location"), "/login/2fa")
        token = csrf_of(client, "/login/2fa")
        r = client.post("/login/2fa", data={"code": totp_code(TOTP_SECRET, at), "csrf_token": token},
                        follow_redirects=False)
        self.assertEqual(r.headers.get("location"), "/dashboard", r.text[:300])
        return client

    def make_2fa_user(self, email, role="user"):
        uid = self.make_user(email)
        with Session(engine) as s:
            user = s.get(User, uid)
            user.role, user.totp_secret, user.totp_enabled = role, TOTP_SECRET, True
            s.add(user)
            s.commit()
        return uid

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



# Akun: reset password, ganti password, hapus akun, export CSV, URL production
class PasswordReset(Base):
    def setUp(self):
        super().setUp()
        RESETS.clear()

    def request_reset(self, email):
        client = TestClient(main.app)
        return client.post("/password/forgot", data={"email": email, "csrf_token": csrf_of(client, "/password/forgot")})

    def reset(self, token, password, confirm=None):
        client = TestClient(main.app)
        return client.post("/password/reset", data={"token": token, "password": password,
                                                    "confirm": confirm if confirm is not None else password,
                                                    "csrf_token": csrf_of(client, "/password/forgot")},
                           follow_redirects=False)

    def test_same_answer_for_known_and_unknown_email(self):
        self.make_user("reset-known@example.com")
        known = self.request_reset("reset-known@example.com")
        unknown = self.request_reset("nobody-here@example.com")
        self.assertEqual(known.status_code, unknown.status_code)
        self.assertIn(main.RESET_SENT, known.text)
        self.assertIn(main.RESET_SENT, unknown.text)
        self.assertEqual([to for to, _ in RESETS], ["reset-known@example.com"])

    def test_reset_changes_password_once_and_logs_out_other_sessions(self):
        uid = self.make_user("reset-flow@example.com")
        old_client = self.logged_in("reset-flow@example.com")
        self.request_reset("reset-flow@example.com")
        token = token_of(RESETS[-1][1])
        r = self.reset(token, "brand new password 1")
        self.assertEqual(r.status_code, 303)
        with Session(engine) as s:
            self.assertTrue(verify_password("brand new password 1", s.get(User, uid).password_hash))
        self.assertEqual(self.reset(token, "another password 2").status_code, 400)  # single use
        self.assertEqual(old_client.get("/dashboard", follow_redirects=False).status_code, 303)  # session revoked
        _, r = self.login("reset-flow@example.com", PASSWORD)
        self.assertNotEqual(r.status_code, 303)
        _, r = self.login("reset-flow@example.com", "brand new password 1")
        self.assertEqual(r.status_code, 303)

    def test_expired_and_mismatched_and_wrong_purpose_tokens(self):
        uid = self.make_user("reset-edge@example.com")
        with Session(engine) as s:
            verify_token = issue_email_token(s, uid, "verify", "reset-edge@example.com")
        self.assertEqual(self.reset(verify_token, "brand new password 1").status_code, 400)
        self.request_reset("reset-edge@example.com")
        token = token_of(RESETS[-1][1])
        self.assertEqual(self.reset(token, "brand new password 1", "different").status_code, 400)
        with Session(engine) as s:
            row = s.exec(select(EmailToken).where(EmailToken.user_id == uid, EmailToken.purpose == "reset")).first()
            row.expires_at = utcnow() - timedelta(minutes=1)
            s.add(row)
            s.commit()
        self.assertEqual(self.reset(token, "brand new password 1").status_code, 400)

    def test_reset_token_cannot_verify_email(self):
        uid = self.make_user("reset-purpose@example.com", verified=False)
        with Session(engine) as s:
            token = issue_email_token(s, uid, "reset", "reset-purpose@example.com", hours=1)
        client = TestClient(main.app)
        r = client.post("/verify-email", data={"token": token, "csrf_token": csrf_of(client)}, follow_redirects=False)
        self.assertEqual(r.status_code, 400)


class PasswordChangeAndDeletion(Base):
    def test_change_password_requires_current_and_revokes_other_devices(self):
        uid = self.make_user("change-pw@example.com")
        other = self.logged_in("change-pw@example.com")
        me = self.logged_in("change-pw@example.com")
        token = csrf_of(me, "/profile")
        r = me.post("/profile/password", data={"current_password": "wrong", "new_password": "brand new password 1",
                                               "confirm": "brand new password 1", "csrf_token": token})
        self.assertEqual(r.status_code, 400)
        r = me.post("/profile/password", data={"current_password": PASSWORD, "new_password": "brand new password 1",
                                               "confirm": "brand new password 1", "csrf_token": token},
                    follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(me.get("/dashboard", follow_redirects=False).status_code, 200)
        self.assertEqual(other.get("/dashboard", follow_redirects=False).status_code, 303)
        with Session(engine) as s:
            self.assertTrue(verify_password("brand new password 1", s.get(User, uid).password_hash))

    def test_delete_account_removes_personal_data_and_keeps_orders(self):
        uid = self.make_user("delete-me@example.com")
        with Session(engine) as s:
            service = s.exec(select(Service).where(Service.code == "chat")).first()
            s.add(Order(user_id=uid, service_id=service.id, amount=10000, status="paid", order_code="LMR-DEL-1"))
            s.add(Reading(user_id=uid, type="chat", title="x", result_json="{}"))
            s.commit()
        client = self.logged_in("delete-me@example.com")
        token = csrf_of(client, "/profile")
        r = client.post("/profile/delete", data={"current_password": PASSWORD, "confirm_text": "nope", "csrf_token": token})
        self.assertEqual(r.status_code, 400)
        r = client.post("/profile/delete", data={"current_password": PASSWORD, "confirm_text": "DELETE",
                                                 "csrf_token": token}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with Session(engine) as s:
            user = s.get(User, uid)
            self.assertFalse(user.is_active)
            self.assertNotIn("delete-me", user.email)
            self.assertIsNone(user.birth_date)
            self.assertEqual(s.exec(select(Reading).where(Reading.user_id == uid)).all(), [])
            self.assertEqual(s.exec(select(LoginSession).where(LoginSession.user_id == uid)).all(), [])
            self.assertEqual(len(s.exec(select(Order).where(Order.user_id == uid)).all()), 1)
        _, r = self.login("delete-me@example.com")
        self.assertNotEqual(r.status_code, 303)
        self.assertEqual(client.get("/dashboard", follow_redirects=False).status_code, 303)


class SalesCsv(Base):
    def test_formula_cells_are_neutralised(self):
        uid = self.make_user("csv-evil@example.com")
        with Session(engine) as s:
            user = s.get(User, uid)
            user.name = '=HYPERLINK("http://evil.example","x")'
            admin = User(name="Admin", email="csv-admin@example.com", role="admin", totp_enabled=True,
                         totp_secret=TOTP_SECRET, password_hash=user.password_hash, email_verified_at=utcnow())
            s.add_all([user, admin])
            service = s.exec(select(Service).where(Service.code == "chat")).first()
            s.add(Order(user_id=uid, service_id=service.id, amount=10000, status="paid", order_code="LMR-CSV-1"))
            s.commit()
        client = self.logged_in_2fa("csv-admin@example.com")
        body = client.get("/admin/sales.csv").text
        self.assertIn("'=HYPERLINK", body)
        self.assertNotIn(',=HYPERLINK', body)


class ProductionUrls(unittest.TestCase):
    def test_links_never_use_host_header_in_production(self):
        request = mock.Mock(base_url="https://evil.example/")
        with mock.patch.object(main, "APP_BASE_URL", ""), mock.patch.object(main, "COOKIE_SECURE", True):
            with self.assertRaises(RuntimeError):
                main.public_url(request, "/password/reset")
        with mock.patch.object(main, "APP_BASE_URL", "https://lumora.example"):
            self.assertEqual(main.public_url(request, "/x"), "https://lumora.example/x")


if __name__ == "__main__":
    unittest.main()


class TwoFactor(Base):
    def test_rfc6238_vector(self):
        self.assertEqual(totp_code(TOTP_SECRET, 59), "287082")
        self.assertEqual(totp_code(TOTP_SECRET, 1111111109), "081804")

    def test_password_alone_does_not_log_in(self):
        self.make_2fa_user("tfa-login@example.com")
        client, r = self.login("tfa-login@example.com")
        self.assertEqual(r.headers.get("location"), "/login/2fa")
        self.assertEqual(client.get("/dashboard", follow_redirects=False).status_code, 303)
        r = client.post("/login/2fa", data={"code": "000000", "csrf_token": csrf_of(client, "/login/2fa")})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(client.get("/dashboard", follow_redirects=False).status_code, 303)

    def test_code_cannot_be_replayed(self):
        uid = self.make_2fa_user("tfa-replay@example.com")
        code = totp_code(TOTP_SECRET)
        with Session(engine) as s:
            self.assertTrue(verify_totp(s, uid, TOTP_SECRET, code))
            self.assertFalse(verify_totp(s, uid, TOTP_SECRET, code))

    def test_wrong_codes_are_rate_limited(self):
        self.make_2fa_user("tfa-brute@example.com")
        client, _ = self.login("tfa-brute@example.com")
        for _ in range(5):
            client.post("/login/2fa", data={"code": "000000", "csrf_token": csrf_of(client, "/login/2fa")})
        r = client.post("/login/2fa", data={"code": totp_code(TOTP_SECRET), "csrf_token": csrf_of(client, "/login")},
                        follow_redirects=False)
        self.assertTrue(r.headers.get("location", "").startswith("/login?"))
        self.assertEqual(client.get("/dashboard", follow_redirects=False).status_code, 303)

    def test_pending_login_expires(self):
        self.make_2fa_user("tfa-expire@example.com")
        client, _ = self.login("tfa-expire@example.com")
        token = csrf_of(client, "/login/2fa")
        with mock.patch.object(main.time, "time", return_value=main.time.time() + main.MFA_PENDING_SECONDS + 5):
            r = client.post("/login/2fa", data={"code": totp_code(TOTP_SECRET), "csrf_token": token},
                            follow_redirects=False)
        self.assertTrue(r.headers.get("location", "").startswith("/login?"))

    def test_admin_without_2fa_is_sent_to_setup(self):
        uid = self.make_user("tfa-admin-new@example.com")
        with Session(engine) as s:
            user = s.get(User, uid)
            user.role = "admin"
            s.add(user)
            s.commit()
        client = self.logged_in("tfa-admin-new@example.com")
        r = client.get("/admin/sales", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/profile/2fa"))

    def test_enable_flow_requires_password_and_valid_code(self):
        uid = self.make_user("tfa-enable@example.com")
        client = self.logged_in("tfa-enable@example.com")
        page = client.get("/profile/2fa").text
        with Session(engine) as s:
            stored = s.get(User, uid).totp_secret
        self.assertTrue(stored.startswith("v1:"))  # tersimpan terenkripsi
        secret = open_totp_secret(stored)
        self.assertNotIn(secret, stored)
        self.assertIn(" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)), page)
        token = csrf_of(client, "/profile/2fa")
        r = client.post("/profile/2fa/enable", data={"current_password": "wrong", "code": totp_code(secret),
                                                      "csrf_token": token})
        self.assertEqual(r.status_code, 400)
        r = client.post("/profile/2fa/enable", data={"current_password": PASSWORD, "code": totp_code(secret),
                                                      "csrf_token": token}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        with Session(engine) as s:
            self.assertTrue(s.get(User, uid).totp_enabled)

    def test_admin_cannot_disable_2fa(self):
        self.make_2fa_user("tfa-admin@example.com", role="admin")
        client = self.logged_in_2fa("tfa-admin@example.com", at=main.time.time() + 30)  # langkah berikutnya, belum dipakai
        self.assertEqual(client.get("/admin/sales").status_code, 200)
        r = client.post("/profile/2fa/disable", data={"current_password": PASSWORD, "code": "123456",
                                                       "csrf_token": csrf_of(client, "/profile/2fa")})
        self.assertEqual(r.status_code, 403)


class LegalPages(Base):
    def test_public_and_linked(self):
        client = TestClient(main.app)
        for path in ("/terms", "/privacy", "/refund"):
            r = client.get(path)
            self.assertEqual(r.status_code, 200, path)
        self.assertIn('href="/privacy"', client.get("/register").text)
        self.assertIn('href="/refund"', client.get("/login").text)


class HardeningExtras(Base):
    def test_csp_uses_nonce_not_unsafe_inline_for_scripts(self):
        r = TestClient(main.app).get("/login")
        csp = r.headers["content-security-policy"]
        script_src = [part for part in csp.split(";") if part.strip().startswith("script-src")][0]
        self.assertNotIn("unsafe-inline", script_src)
        nonce = re.search(r"'nonce-([^']+)'", script_src).group(1)
        self.assertNotEqual(nonce, re.search(r"'nonce-([^']+)'", TestClient(main.app).get("/login")
                                             .headers["content-security-policy"]).group(1))

    def test_templates_have_no_inline_handlers_or_unnonced_scripts(self):
        from pathlib import Path
        for path in Path(main.BASE_DIR, "templates").glob("*.html"):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\son(click|submit|load|change|input)=", text), path.name)
            for tag in re.findall(r"<script\b[^>]*>", text):
                self.assertTrue("src=" in tag or "nonce=" in tag, f"{path.name}: {tag}")

    def test_cron_cleanup_requires_secret(self):
        client = TestClient(main.app)
        with mock.patch.dict(os.environ, {"CRON_SECRET": "cron-test-secret"}):
            self.assertEqual(client.get("/internal/cron/cleanup").status_code, 404)
            self.assertEqual(client.get("/internal/cron/cleanup", headers={"Authorization": "Bearer wrong"}).status_code, 404)
            with Session(engine) as s:
                s.add(RateLimit(key="old-row", window_start=utcnow() - timedelta(days=5), count=1))
                s.commit()
            r = client.get("/internal/cron/cleanup", headers={"Authorization": "Bearer cron-test-secret"})
            self.assertEqual(r.status_code, 200)
            with Session(engine) as s:
                self.assertIsNone(s.get(RateLimit, "old-row"))
        with mock.patch.dict(os.environ, {"CRON_SECRET": ""}):
            self.assertEqual(client.get("/internal/cron/cleanup", headers={"Authorization": "Bearer "}).status_code, 404)

    def test_security_alert_is_throttled(self):
        import security
        sent = []
        with mock.patch.object(security, "send_security_alert", lambda *a: sent.append(a)):
            with Session(engine) as s:
                for _ in range(3):
                    security.audit(s, "webhook_bad_signature", detail="ORD-X")
                security.audit(s, "login", detail="normal event")
        self.assertEqual(len(sent), 1)

    def test_chat_upload_over_4mb_is_rejected(self):
        uid = self.make_user("big-upload@example.com")
        with Session(engine) as s:
            service = s.exec(select(Service).where(Service.code == "chat")).first()
            order = Order(user_id=uid, service_id=service.id, amount=10000, status="paid", order_code="ORD-BIG-1")
            s.add(order)
            s.commit()
            s.add(Entitlement(user_id=uid, product="chat", order_id=order.id))
            s.commit()
        client = self.logged_in("big-upload@example.com")
        r = client.post("/chat/analyze", data={"consent": "yes", "csrf_token": csrf_of(client, "/chat")},
                        files={"chat_file": ("chat.txt", b"x" * (main.CHAT_UPLOAD_MAX + 1), "text/plain")})
        self.assertEqual(r.status_code, 413)


class PaymentsClosedAndSmtp(Base):
    def test_without_midtrans_key_no_order_and_friendly_message(self):
        uid = self.make_user("closed-shop@example.com")
        client = self.logged_in("closed-shop@example.com")
        with mock.patch.object(payments, "configured", return_value=False), \
                mock.patch.object(main, "SANDBOX_SIMULATOR", False):
            page = client.get("/chat").text
            self.assertIn("Payments are not open yet", page)
            self.assertNotIn('action="/chat/unlock"', page)
            r = client.post("/chat/unlock", data={"csrf_token": csrf_of(client, "/chat")}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            self.assertTrue(r.headers["location"].startswith("/chat?msg="))
        with Session(engine) as s:
            self.assertEqual(s.exec(select(Order).where(Order.user_id == uid)).all(), [])

    def test_gmail_smtp_is_used_without_resend(self):
        import emailer
        sent = []

        class FakeSMTP:
            def __init__(self, host, port, context=None, timeout=None):
                sent.append(("connect", host, port))
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def login(self, user, password):
                sent.append(("login", user, password))
            def send_message(self, msg):
                sent.append(("send", msg["From"], msg["To"], msg["Subject"]))

        env = {"RESEND_API_KEY": "", "EMAIL_FROM": "", "SMTP_USER": "lumora.app@gmail.com",
               "SMTP_PASSWORD": "abcd efgh ijkl mnop", "SMTP_HOST": "", "SMTP_PORT": ""}
        with mock.patch.dict(os.environ, env), mock.patch("smtplib.SMTP_SSL", FakeSMTP):
            self.assertTrue(emailer.email_configured())
            emailer.send_email("someone@example.com", "Hi", "text", "<p>text</p>")
        self.assertEqual(sent[0], ("connect", "smtp.gmail.com", 465))
        self.assertEqual(sent[1], ("login", "lumora.app@gmail.com", "abcdefghijklmnop"))
        self.assertIn("lumora.app@gmail.com", sent[2][1])
        self.assertEqual(sent[2][2], "someone@example.com")

    def test_smtp_relay_uses_starttls_and_smtp_from(self):
        import emailer
        sent = []

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                sent.append(("connect", host, port))
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def starttls(self, context=None):
                sent.append(("starttls",))
            def login(self, user, password):
                sent.append(("login", user, password))
            def send_message(self, msg):
                sent.append(("send", msg["From"]))

        env = {"RESEND_API_KEY": "", "EMAIL_FROM": "", "SMTP_USER": "abc123@smtp-brevo.com",
               "SMTP_PASSWORD": "xsmtpsib-key", "SMTP_HOST": "smtp-relay.brevo.com", "SMTP_PORT": "587",
               "SMTP_FROM": "lumora.app@gmail.com"}
        with mock.patch.dict(os.environ, env), mock.patch("smtplib.SMTP", FakeSMTP):
            emailer.send_email("someone@example.com", "Hi", "text", "<p>text</p>")
        self.assertEqual(sent[0], ("connect", "smtp-relay.brevo.com", 587))
        self.assertEqual(sent[1], ("starttls",))
        self.assertEqual(sent[2], ("login", "abc123@smtp-brevo.com", "xsmtpsib-key"))
        self.assertIn("lumora.app@gmail.com", sent[3][1])
        self.assertNotIn("smtp-brevo", sent[3][1])
