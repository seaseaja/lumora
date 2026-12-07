"""Midtrans Snap. Status pembayaran hanya berubah dari data yang diverifikasi server.

- Snap API:   https://docs.midtrans.com/reference/backend-integration
- Notifikasi: signature_key = SHA512(order_id + status_code + gross_amount + ServerKey)
- Status API: GET /v2/{order_id}/status dipakai untuk mengonfirmasi ulang setiap notifikasi.
"""
import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request


class PaymentError(RuntimeError):
    pass


def is_production() -> bool:
    return os.getenv("MIDTRANS_IS_PRODUCTION", "false").lower() == "true"


def server_key() -> str:
    return os.getenv("MIDTRANS_SERVER_KEY", "").strip()


def configured() -> bool:
    return bool(server_key())


def _snap_url() -> str:
    return "https://app.midtrans.com/snap/v1/transactions" if is_production() \
        else "https://app.sandbox.midtrans.com/snap/v1/transactions"


def _api_base() -> str:
    return "https://api.midtrans.com" if is_production() else "https://api.sandbox.midtrans.com"


def _request(url: str, payload: dict | None = None) -> dict:
    key = server_key()
    if not key:
        raise PaymentError("MIDTRANS_SERVER_KEY belum diisi")
    auth = base64.b64encode(f"{key}:".encode()).decode()
    req = urllib.request.Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                                 headers={"Authorization": f"Basic {auth}", "Accept": "application/json",
                                          "Content-Type": "application/json"},
                                 method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(4096).decode(errors="replace"))
        except (json.JSONDecodeError, ValueError):
            body = {}
        if exc.code == 404 or str(body.get("status_code")) == "404":
            return {"status_code": "404"}
        raise PaymentError(f"Midtrans HTTP {exc.code}: {str(body.get('error_messages') or body.get('status_message') or '')[:200]}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise PaymentError("Tidak bisa terhubung ke Midtrans") from exc


def create_snap(order_code: str, amount: int, item_id: str, item_name: str, customer_name: str,
                customer_email: str, finish_url: str, expiry_minutes: int) -> str:
    """Buat transaksi Snap dan kembalikan redirect_url. Nominal selalu dari database, bukan dari browser."""
    payload = {
        "transaction_details": {"order_id": order_code, "gross_amount": int(amount)},
        "item_details": [{"id": item_id, "price": int(amount), "quantity": 1, "name": item_name[:50]}],
        "customer_details": {"first_name": customer_name[:50], "email": customer_email},
        "callbacks": {"finish": finish_url},
        "expiry": {"unit": "minutes", "duration": int(expiry_minutes)},
    }
    data = _request(_snap_url(), payload)
    url = data.get("redirect_url")
    if not url or not str(url).startswith(("https://app.midtrans.com/", "https://app.sandbox.midtrans.com/")):
        raise PaymentError("Midtrans tidak mengembalikan redirect_url")
    return url


def fetch_status(order_code: str) -> dict:
    """Status transaksi langsung dari Midtrans. {'status_code': '404'} kalau belum ada transaksi."""
    return _request(f"{_api_base()}/v2/{urllib.parse.quote(order_code, safe='')}/status")


def valid_signature(notification: dict) -> bool:
    key = server_key()
    parts = [str(notification.get(name, "")) for name in ("order_id", "status_code", "gross_amount")]
    sent = str(notification.get("signature_key", ""))
    if not key or not all(parts) or not sent:
        return False
    expected = hashlib.sha512(("".join(parts) + key).encode()).hexdigest()
    return hmac.compare_digest(expected, sent.lower())


def outcome(data: dict) -> str:
    """Petakan status Midtrans ke status order Lumora: paid / pending / failed / expired / ignore."""
    status = str(data.get("transaction_status", "")).lower()
    fraud = str(data.get("fraud_status", "accept") or "accept").lower()
    if status == "settlement" or (status == "capture" and fraud == "accept"):
        return "paid"
    if status in {"pending", "authorize"} or (status == "capture" and fraud == "challenge"):
        return "pending"
    if status == "expire":
        return "expired"
    if status in {"deny", "cancel", "failure"} or (status == "capture" and fraud == "deny"):
        return "failed"
    return "ignore"  # refund/chargeback dsb. tidak otomatis mengubah akses


def amount_matches(data: dict, expected: int) -> bool:
    try:
        return float(str(data.get("gross_amount", ""))) == int(expected)
    except ValueError:
        return False
