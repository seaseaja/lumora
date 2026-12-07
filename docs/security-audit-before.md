# Lumora: Security Audit (sebelum perbaikan)

Tanggal: 2026-12-07. Cakupan: `main.py`, `security.py`, `models.py`, `database.py`, `migrate.py`, `seed.py`, `templates/`, `static/`. Belum ada kode yang diubah.

## Gambaran sistem saat ini

| Bagian | Implementasi |
|---|---|
| Stack | FastAPI + Jinja2 (server-rendered), SQLModel/SQLAlchemy, PostgreSQL di Neon, deploy di Vercel |
| Auth | Form login → `request.session["uid"]` di cookie Starlette `SessionMiddleware` (ditandatangani dengan `SECRET_KEY`, 8 jam, `SameSite=Lax`, `Secure` di production) |
| Password | bcrypt (`bcrypt.gensalt()`, cost 12) |
| CSRF | Token per sesi, dicek `verify_csrf` di semua route POST |
| Pembayaran | **Belum ada payment gateway.** `create_order` membuat `Order` + `Payment(gateway="sandbox")`, lalu tombol "Simulasikan pembayaran berhasil" (`POST /orders/{id}/sandbox-pay`) langsung menandai order `paid` |
| Premium | Tarot (Rp10.000 per reading) dan Destiny Matrix (Rp10.000 per reading) dibuka per reading lewat `Reading.order_id` → `Order.status == "paid"`. Chat Analysis gratis (harga 0). |
| Tabel yang sudah ada tapi belum dipakai | `webhook_events`, `login_sessions`, kolom `totp_*` |

## Temuan

| # | Risiko | Kategori OWASP | Temuan | Lokasi |
|---|---|---|---|---|
| 1 | **Kritis** | A01 Broken Access Control / A04 Insecure Design | Endpoint `POST /orders/{id}/sandbox-pay` aktif di production. Pengguna mana pun yang login bisa menandai order miliknya `paid` tanpa membayar, sehingga Tarot dan Matrix premium bisa dibuka gratis. `payment.signature_valid=True` diisi tanpa ada signature. | `main.py:1137-1187`, `templates/checkout.html:22` |
| 2 | **Tinggi** | A07 Identification & Auth Failures | Tidak ada verifikasi email. Validasi hanya `"@" in email`. Akun langsung aktif. | `main.py:156`, `main.py:171` |
| 3 | **Tinggi** | A07 | Email bisa diganti di halaman Profile tanpa konfirmasi password dan tanpa verifikasi email baru. Session yang dibajak bisa mengambil alih akun sepenuhnya. | `main.py:242-312` |
| 4 | **Tinggi** | A04 | Belum ada webhook gateway, validasi signature, maupun idempotensi (`webhook_events` belum dipakai). | `models.py:WebhookEvent` |
| 5 | Sedang | A07 | Logout hanya menghapus cookie. Session berbasis cookie bertanda tangan (stateless), jadi cookie yang dicuri tetap valid sampai 8 jam dan tidak bisa dicabut. Status user dicek tiap request (`is_active`), tapi tidak ada daftar session yang bisa di-revoke (`login_sessions` tidak dipakai). | `main.py:90-95`, `main.py:230-233` |
| 6 | Sedang | A07 | User enumeration: login membedakan "No account found" dan "Incorrect password"; register menjawab "Email is already registered". | `main.py:212-218`, `main.py:168-169` |
| 7 | Sedang | A07 / A04 | Lockout per akun (5 gagal → 15 menit) tanpa rate limit per IP: penyerang bisa (a) mengunci akun orang lain berulang kali, (b) brute-force banyak akun dari satu IP. | `main.py:199-211` |
| 8 | Sedang | A04 | Tidak ada rate limit di register, `/chat/analyze` (upload 20 MB + panggilan AI berbayar tanpa kuota), maupun pembuatan order. Kuota AI hanya ada di tarot preview (10/24 jam). | `main.py:139`, `main.py:1401` |
| 9 | Sedang | A05 Security Misconfiguration | Tidak ada security header: `Content-Security-Policy`, `X-Frame-Options`/`frame-ancestors` (clickjacking), `Strict-Transport-Security`, `Referrer-Policy`. | `main.py:54-65` |
| 10 | Rendah | A04 | `sandbox-pay` tidak mengunci baris order (`SELECT ... FOR UPDATE`). Dua request bersamaan bisa sama-sama memproses order `pending` (memanggil AI dua kali). Akan relevan untuk webhook. | `main.py:1152-1179` |
| 11 | Rendah | A09 / Data Protection | `audit_logs.detail` menyimpan email yang diketik saat login gagal, termasuk email yang tidak terdaftar (salah ketik password ke kolom email juga ikut tersimpan). | `main.py:200`, `main.py:211` |
| 12 | Rendah | A01 | `create_order` memasang `reading.order_id` tanpa mengecek pemilik reading sendiri; saat ini aman karena semua pemanggil sudah mengecek, tapi rentan bila ada pemanggil baru. | `main.py:1077-1079` |
| 13 | Info | Konfigurasi | `.env` lokal menunjuk ke database Neon yang **sama dengan production** (komentar di `.env`). Pengujian keamanan tidak boleh dijalankan dengan `.env` ini. | `.env` |

## Yang sudah aman (diperiksa, bukan diasumsikan)

- **SQL Injection**: semua query lewat SQLModel `select(...).where(...)` dengan parameter terikat. Tidak ada `text()`/f-string SQL di `main.py`; `migrate.py` hanya berisi DDL statis.
- **XSS**: Jinja2Templates memakai autoescape untuk `.html`; tidak ada `|safe` atau `Markup`. Data di `<script>` lewat `|tojson` (meng-escape `<`, `>`, `&`, `'`). `innerHTML` di `lumora.js` hanya berisi angka hasil hitung fase bulan.
- **CSRF**: semua route POST memakai `verify_csrf` dengan `secrets.compare_digest`, ditambah cookie `SameSite=Lax`.
- **IDOR**: `/orders/{id}`, `/reports/{id}`, `/avatar/{id}`, `/tarot?reading=`, `/matrix?reading_id=`, unlock dan delete semuanya mengecek `user_id == user.id`.
- **Paywall di server**: kartu tarot terkunci dan Arcana Matrix tidak dikirim ke HTML sebelum dibayar; interpretasi AI baru dibuat setelah status `paid`. `sessionStorage` di `tarot.html` hanya menyimpan animasi kartu yang sudah dibuka.
- **Harga**: `Order.amount` diambil dari tabel `services` di server, bukan dari form.
- **Password hashing**: bcrypt dengan salt per user.
- **Admin**: semua route `/master/*` dan `/admin/*` memakai `require_admin`. `/docs` dimatikan di production.
- **Data chat**: isi chat mentah tidak disimpan; hanya statistik dan alias.
