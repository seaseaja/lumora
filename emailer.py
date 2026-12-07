"""Kirim email lewat Resend (domain sendiri) atau SMTP biasa seperti Gmail + App Password (gratis)."""
import html
import json
import os
import urllib.error
import urllib.request


class EmailError(RuntimeError):
    pass


def _smtp_settings():
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").replace(" ", "").strip()  # App Password Gmail ditampilkan berspasi
    host = os.getenv("SMTP_HOST", "").strip() or ("smtp.gmail.com" if user.endswith("@gmail.com") else "")
    port = int(os.getenv("SMTP_PORT", "465") or 465)
    return host, port, user, password


def email_configured() -> bool:
    host, _, user, password = _smtp_settings()
    return bool(os.getenv("RESEND_API_KEY") and os.getenv("EMAIL_FROM")) or bool(host and user and password)


def _send_resend(api_key: str, sender: str, to: str, subject: str, text: str, html_body: str) -> None:
    payload = {"from": sender, "to": [to], "subject": subject, "text": text, "html": html_body}
    req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(payload).encode(),
                                 headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                                          "User-Agent": "lumora-app"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        raise EmailError(f"Resend menolak email (HTTP {exc.code})") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise EmailError("Tidak bisa terhubung ke Resend") from exc


def _send_smtp(to: str, subject: str, text: str, html_body: str) -> None:
    """SMTP biasa, mis. Gmail + App Password (gratis, tanpa domain sendiri, kira-kira 500 email/hari)."""
    import smtplib
    import ssl
    from email.message import EmailMessage
    from email.utils import formataddr

    host, port, user, password = _smtp_settings()
    msg = EmailMessage()
    # Gmail: pengirim harus alamat akun SMTP itu sendiri. Layanan seperti Brevo memakai login SMTP
    # khusus (xxx@smtp-brevo.com), jadi alamat pengirim yang sudah diverifikasi diisi lewat SMTP_FROM.
    sender = os.getenv("SMTP_FROM", "").strip() or user
    msg["From"] = formataddr(("Lumora", sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    context = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=context, timeout=15) as smtp:
                smtp.login(user, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as smtp:
                smtp.starttls(context=context)
                smtp.login(user, password)
                smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise EmailError("Login SMTP ditolak (cek SMTP_USER / App Password)") from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise EmailError(f"Gagal mengirim email lewat SMTP: {type(exc).__name__}") from exc


def send_email(to: str, subject: str, text: str, html_body: str) -> None:
    api_key, sender = os.getenv("RESEND_API_KEY", "").strip(), os.getenv("EMAIL_FROM", "").strip()
    if api_key and sender:
        return _send_resend(api_key, sender, to, subject, text, html_body)
    host, _, user, password = _smtp_settings()
    if host and user and password:
        return _send_smtp(to, subject, text, html_body)
    # Mode development tanpa penyedia email: link ditulis ke log server, bukan dikirim.
    if os.getenv("COOKIE_SECURE", "false").lower() == "true":
        raise EmailError("Email belum dikonfigurasi (isi SMTP_USER + SMTP_PASSWORD, atau RESEND_API_KEY + EMAIL_FROM)")
    print(f"[DEV EMAIL] to={to} subject={subject}\n{text}")


def send_verification_email(to: str, name: str, link: str, changing_email: bool = False) -> None:
    action = "confirm your new email address" if changing_email else "verify your email and activate your account"
    text = (f"Hi {name},\n\nOpen this link to {action}:\n{link}\n\n"
            "The link works once and expires in 24 hours. If you did not ask for this, ignore this email.\n\nLumora")
    html_body = (f"<p>Hi {html.escape(name)},</p><p>Open this link to {action}:</p>"
                 f'<p><a href="{html.escape(link, quote=True)}">{html.escape(link)}</a></p>'
                 "<p>The link works once and expires in 24 hours. If you did not ask for this, ignore this email.</p>"
                 "<p>Lumora</p>")
    send_email(to, "Confirm your Lumora email", text, html_body)


def send_password_reset_email(to: str, name: str, link: str) -> None:
    text = (f"Hi {name},\n\nSomeone asked to reset the password for your Lumora account. "
            f"Open this link to choose a new password:\n{link}\n\n"
            "The link works once and expires in 1 hour. If you did not ask for this, ignore this email; "
            "your password stays the same.\n\nLumora")
    html_body = (f"<p>Hi {html.escape(name)},</p><p>Someone asked to reset the password for your Lumora account. "
                 "Open this link to choose a new password:</p>"
                 f'<p><a href="{html.escape(link, quote=True)}">{html.escape(link)}</a></p>'
                 "<p>The link works once and expires in 1 hour. If you did not ask for this, ignore this email; "
                 "your password stays the same.</p><p>Lumora</p>")
    send_email(to, "Reset your Lumora password", text, html_body)
