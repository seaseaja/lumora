import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import time
from datetime import timedelta
from html import escape as html_escape

import bcrypt
from fastapi import HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from models import AuditLog, EmailToken, LoginSession, RateLimit, utcnow

SESSION_IDLE_HOURS = 8
AUDIT_RETENTION_DAYS = 365
EMAIL_TOKEN_HOURS = 24
# Cukup ketat untuk menolak "a@b" dan spasi, tanpa mencoba meniru seluruh RFC 5322.
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,24}$")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


def valid_email(email: str) -> bool:
    return len(email) <= 150 and ".." not in email and bool(EMAIL_RE.match(email))


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def client_ip(request: Request | None) -> str:
    if request is None:
        return ""
    # Vercel menimpa X-Forwarded-For dengan IP asli klien, jadi header ini hanya dipercaya di sana.
    if os.getenv("VERCEL"):
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()[:45]
    return (request.client.host if request.client else "")[:45]


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def verify_csrf(request: Request):
    form = await request.form()
    sent = str(form.get("csrf_token", ""))
    saved = request.session.get("csrf", "")
    if not saved or not secrets.compare_digest(sent, saved):
        raise HTTPException(status_code=403, detail="CSRF token tidak valid")


# Kejadian yang mungkin berarti serangan: dikirim ke email pemilik (maks. 1 email per jenis per 15 menit).
ALERT_EVENTS = {
    "webhook_bad_signature": "Someone sent a payment notification with an invalid signature.",
    "payment_mismatch": "A payment amount or order did not match what Lumora expected.",
    "login_rate_limited": "Many failed logins from one network or for one account (possible brute force).",
    "login_2fa_rate_limited": "Many wrong two-factor codes after a correct password (password may be compromised).",
    "2fa_disabled": "A user turned off two-factor authentication.",
}


def audit(session: Session, event: str, detail: str = "", user_id=None, request: Request | None = None):
    ip = client_ip(request) or None
    session.add(AuditLog(user_id=user_id, event=event, detail=detail[:300], ip=ip))
    session.commit()
    if event in ALERT_EVENTS:
        # Baris log terstruktur: bisa dicari / dipasangi alert di Vercel Logs ("[security-alert]").
        print(f"[security-alert] event={event} user_id={user_id} ip={ip} detail={detail[:120]!r}")
        if not rate_limited(session, f"alert:{event}", 1, 900):
            send_security_alert(event, detail, user_id, ip)


def send_security_alert(event: str, detail: str, user_id, ip) -> None:
    from emailer import EmailError, send_email  # import di sini supaya tidak ada import melingkar

    to = (os.getenv("ALERT_EMAIL") or os.getenv("ADMIN_EMAIL") or "").strip()
    if not to:
        return
    text = (f"Lumora security alert: {event}\n\n{ALERT_EVENTS[event]}\n\n"
            f"User ID: {user_id}\nIP: {ip}\nDetail: {detail[:200]}\n\n"
            "Further alerts of this type are paused for 15 minutes. Check audit_logs for the full history.")
    try:
        send_email(to, f"[Lumora] Security alert: {event}", text, "<pre>" + html_escape(text) + "</pre>")
    except EmailError as exc:
        print(f"Security alert email failed: {exc}")


def cleanup_old_rows(session: Session) -> dict:
    """Hapus data teknis yang sudah tidak berguna. Order, pembayaran, dan reading tidak disentuh."""
    from sqlmodel import delete

    now = utcnow()
    rules = {
        "rate_limits": delete(RateLimit).where(RateLimit.window_start < now - timedelta(days=2)),
        "email_tokens": delete(EmailToken).where(EmailToken.expires_at < now - timedelta(days=7)),
        "login_sessions": delete(LoginSession).where(
            (LoginSession.revoked == True) | (LoginSession.last_seen_at < now - timedelta(days=30))),  # noqa: E712
        "audit_logs": delete(AuditLog).where(AuditLog.created_at < now - timedelta(days=AUDIT_RETENTION_DAYS)),
    }
    counts = {name: session.exec(stmt).rowcount for name, stmt in rules.items()}
    session.commit()
    return counts


# Rate limiting
def rate_limited(session: Session, key: str, limit: int, window_seconds: int) -> bool:
    """Hitung satu percobaan untuk `key`. True kalau batas sudah terlewati (request harus ditolak)."""
    key = key[:160]
    now = utcnow()
    for _ in range(2):
        row = session.exec(select(RateLimit).where(RateLimit.key == key).with_for_update()).first()
        if row is None:
            session.add(RateLimit(key=key, window_start=now, count=1))
            try:
                session.commit()
                return False
            except IntegrityError:  # request lain baru saja membuat baris yang sama
                session.rollback()
                continue
        if (now - row.window_start).total_seconds() >= window_seconds:
            row.window_start, row.count = now, 1
        else:
            row.count += 1
        session.add(row)
        session.commit()
        return row.count > limit
    return True


# Session yang bisa dicabut: cookie hanya membawa token acak, statusnya dicek di tabel login_sessions.
def start_login_session(session: Session, request: Request, user_id: int) -> None:
    token = secrets.token_urlsafe(32)
    session.add(LoginSession(user_id=user_id, token_hash=sha256(token),
                             user_agent=request.headers.get("user-agent", "")[:200], ip=client_ip(request) or None))
    session.commit()
    request.session.clear()  # cegah session fixation
    request.session["uid"] = user_id
    request.session["sid"] = token


def current_login_session(session: Session, request: Request):
    uid, token = request.session.get("uid"), request.session.get("sid")
    if not uid or not token:
        return None
    row = session.exec(select(LoginSession).where(LoginSession.token_hash == sha256(str(token)))).first()
    now = utcnow()
    if not row or row.revoked or row.user_id != uid or now - row.last_seen_at > timedelta(hours=SESSION_IDLE_HOURS):
        return None
    if now - row.last_seen_at > timedelta(minutes=5):
        row.last_seen_at = now
        session.add(row)
        session.commit()
    return row


def end_login_session(session: Session, request: Request) -> None:
    token = request.session.get("sid")
    if token:
        row = session.exec(select(LoginSession).where(LoginSession.token_hash == sha256(str(token)))).first()
        if row and not row.revoked:
            row.revoked = True
            session.add(row)
            session.commit()
    request.session.clear()


def revoke_other_sessions(session: Session, user_id: int, keep_token: str | None) -> None:
    keep = sha256(keep_token) if keep_token else None
    for row in session.exec(select(LoginSession).where(LoginSession.user_id == user_id,
                                                       LoginSession.revoked == False)).all():  # noqa: E712
        if row.token_hash != keep:
            row.revoked = True
            session.add(row)
    session.commit()


# Token email sekali pakai
def issue_email_token(session: Session, user_id: int, purpose: str, email: str,
                      hours: float = EMAIL_TOKEN_HOURS) -> str:
    now = utcnow()
    # Token lama untuk tujuan yang sama langsung tidak berlaku.
    for old in session.exec(select(EmailToken).where(EmailToken.user_id == user_id, EmailToken.purpose == purpose,
                                                     EmailToken.used_at == None)).all():  # noqa: E711
        old.used_at = now
        session.add(old)
    token = secrets.token_urlsafe(32)
    session.add(EmailToken(user_id=user_id, purpose=purpose, email=email, token_hash=sha256(token),
                           expires_at=now + timedelta(hours=hours)))
    session.commit()
    return token


def consume_email_token(session: Session, token: str, purposes: set[str]) -> EmailToken | None:
    """Tandai token terpakai dan kembalikan barisnya; None kalau tidak ada, kedaluwarsa, sudah dipakai,
    atau dibuat untuk tujuan lain (link reset password tidak bisa dipakai di halaman verifikasi, dst.)."""
    if not token or len(token) > 100:
        return None
    row = session.exec(select(EmailToken).where(EmailToken.token_hash == sha256(token)).with_for_update()).first()
    if not row or row.purpose not in purposes or row.used_at or row.expires_at <= utcnow():
        return None
    row.used_at = utcnow()
    session.add(row)
    return row


# TOTP (RFC 6238): kode 6 digit dari aplikasi authenticator, langkah 30 detik, HMAC-SHA1.
TOTP_STEP = 30


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def totp_code(secret: str, at: float | None = None) -> str:
    return _hotp(secret, int((time.time() if at is None else at) // TOTP_STEP))


def verify_totp(session: Session, user_id: int, secret: str, code: str) -> bool:
    """Terima kode langkah sekarang ±1 (selisih jam HP). Kode yang sudah dipakai tidak bisa dipakai ulang."""
    code = re.sub(r"\s", "", code or "")
    if not secret or not re.fullmatch(r"\d{6}", code):
        return False
    now = int(time.time() // TOTP_STEP)
    for step in (now - 1, now, now + 1):
        if hmac.compare_digest(_hotp(secret, step), code):
            # Catat langkah yang terpakai; kalau sudah pernah tercatat berarti replay.
            return not rate_limited(session, f"totp-used:{user_id}:{step}", 1, TOTP_STEP * 4)
    return False


def _totp_cipher():
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    # TOTP_ENCRYPTION_KEY (opsional) memisahkan kunci ini dari SECRET_KEY. Tanpa itu, kunci diturunkan
    # dari SECRET_KEY: mengganti SECRET_KEY berarti semua user harus setup ulang 2FA.
    material = (os.getenv("TOTP_ENCRYPTION_KEY") or os.getenv("SECRET_KEY") or "").encode()
    if not material:
        raise RuntimeError("SECRET_KEY belum diisi")
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"lumora-totp-v1").derive(material)
    return Fernet(base64.urlsafe_b64encode(key))


def seal_totp_secret(secret: str) -> str:
    """Enkripsi rahasia TOTP sebelum disimpan, supaya bocornya database saja tidak cukup untuk membuat kode."""
    return "v1:" + _totp_cipher().encrypt(secret.encode()).decode()


def open_totp_secret(stored: str | None) -> str:
    if not stored:
        return ""
    if stored.startswith("v1:"):
        from cryptography.fernet import InvalidToken
        try:
            return _totp_cipher().decrypt(stored[3:].encode()).decode()
        except InvalidToken:
            return ""  # kunci berubah: kode apa pun ditolak, user perlu reset 2FA
    return stored  # data lama sebelum enkripsi


def totp_uri(secret: str, email: str) -> str:
    from urllib.parse import quote
    return f"otpauth://totp/Lumora:{quote(email)}?secret={secret}&issuer=Lumora&digits=6&period={TOTP_STEP}"
