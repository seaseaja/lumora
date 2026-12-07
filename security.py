import hashlib
import os
import re
import secrets
from datetime import timedelta

import bcrypt
from fastapi import HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from models import AuditLog, EmailToken, LoginSession, RateLimit, utcnow

SESSION_IDLE_HOURS = 8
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


def audit(session: Session, event: str, detail: str = "", user_id=None, request: Request = None):
    ip = client_ip(request) or None
    session.add(AuditLog(user_id=user_id, event=event, detail=detail[:300], ip=ip))
    session.commit()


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
