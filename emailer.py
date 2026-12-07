"""Kirim email lewat Resend (https://resend.com/docs/api-reference/emails/send-email)."""
import html
import json
import os
import urllib.error
import urllib.request


class EmailError(RuntimeError):
    pass


def email_configured() -> bool:
    return bool(os.getenv("RESEND_API_KEY") and os.getenv("EMAIL_FROM"))


def send_email(to: str, subject: str, text: str, html_body: str) -> None:
    api_key, sender = os.getenv("RESEND_API_KEY", "").strip(), os.getenv("EMAIL_FROM", "").strip()
    if not api_key or not sender:
        # Mode development tanpa Resend: link ditulis ke log server, bukan dikirim.
        if os.getenv("COOKIE_SECURE", "false").lower() == "true":
            raise EmailError("RESEND_API_KEY / EMAIL_FROM belum diisi")
        print(f"[DEV EMAIL] to={to} subject={subject}\n{text}")
        return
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
