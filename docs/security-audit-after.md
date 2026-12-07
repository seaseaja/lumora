# Lumora: Security Audit (sesudah perbaikan)

Tanggal: 2026-12-07. Lanjutan dari [security-audit-before.md](security-audit-before.md).

> **Status verifikasi:** tes otomatis `tests/test_security_payments.py` sudah dijalankan pada 2026-12-07: **22 tes, semua lulus** (SQLite sementara, Midtrans dan email di-mock). Tes lama (`closeness`, `patterns`, `narrative`, `lunar_new_year`) belum dijalankan ulang setelah perubahan ini. Uji end-to-end dengan Midtrans sandbox dan Resend sungguhan menunggu branch Neon dev serta API key dari pemilik project.

## Status per temuan

| # | Risiko awal | Status | Perbaikan |
|---|---|---|---|
| 1 | Kritis | Diperbaiki | `sandbox-pay` hanya hidup bila `PAYMENT_SANDBOX_SIMULATOR=true` **dan** `COOKIE_SECURE=false`; selain itu 404. Pembayaran nyata lewat Midtrans Snap. |
| 2 | Tinggi | Diperbaiki | Validasi format email di server, verifikasi email wajib sebelum login (`users.email_verified_at`), token sekali pakai berlaku 24 jam (hanya hash SHA-256 yang disimpan di `email_tokens`), kirim ulang link dengan rate limit. |
| 3 | Tinggi | Diperbaiki | Ganti email butuh password saat ini; email baru baru berlaku setelah link di alamat baru dikonfirmasi; semua session lain dicabut. |
| 4 | Tinggi | Diperbaiki | Webhook `POST /payments/midtrans/notification`: cek signature SHA-512, cek nominal dengan `orders.amount`, konfirmasi ulang ke Midtrans Status API, idempotensi via `webhook_events` (unique), baris order dikunci (`SELECT ... FOR UPDATE`). |
| 5 | Sedang | Diperbaiki | Cookie hanya membawa token acak; status session dicek di `login_sessions` (tabel yang sudah ada). Logout mencabut token, idle 8 jam. |
| 6 | Sedang | Diperbaiki | Pesan login seragam ("Email or password is incorrect"), register dan resend memberi jawaban yang sama untuk email terdaftar maupun baru, waktu respons disamakan dengan bcrypt dummy. |
| 7 | Sedang | Dikurangi | Rate limit per IP (30/15 menit) dan per email (10/15 menit) di depan lockout akun. Sisa risiko: penyerang yang punya banyak IP tetap bisa memicu lockout 15 menit untuk satu akun. |
| 8 | Sedang | Diperbaiki | Rate limit di database (`rate_limits`, aman untuk Vercel serverless): register, resend, verifikasi, buat order, cek status, chat analyze (20/hari), tarot draw (30/hari). |
| 9 | Sedang | Diperbaiki | CSP (`frame-ancestors 'none'`, `object-src 'none'`, `form-action` dibatasi ke self + Midtrans), X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy, HSTS di production, `Cache-Control: no-store` untuk halaman akun/pembayaran. Catatan: `script-src` masih perlu `'unsafe-inline'` karena ada script inline di template. |
| 10 | Rendah | Diperbaiki | Semua perubahan status lewat `apply_payment_result()` dengan lock baris; AI tarot dipindah dari jalur pembayaran ke saat reading pertama kali dibuka. |
| 11 | Rendah | Diperbaiki | Audit log tidak lagi menyimpan email yang diketik saat login gagal. |
| 12 | Rendah | Diperbaiki | `create_order` mengecek pemilik reading sendiri. |
| 13 | Info | Terbuka | Pengujian tetap harus memakai branch Neon terpisah (`LUMORA_ENV_FILE=.env.development`). |

## Desain pembayaran

1. Browser hanya mengirim "saya mau beli produk X". Harga diambil dari `services.price` dan disalin ke `orders.amount`.
2. Server membuat transaksi Snap dengan nominal itu, lalu mengarahkan browser ke halaman Midtrans. Data kartu tidak pernah melewati Lumora.
3. Status berubah hanya di `apply_payment_result()`, dipanggil dari webhook atau tombol "cek status", dan selalu memakai data Status API Midtrans. Parameter `?transaction_status=` di URL finish diabaikan.
4. State machine: `pending → paid | failed | expired`. Order `paid` tidak pernah turun status. Pembayaran yang settle setelah batas waktu lokal tetap diberi akses, karena uangnya sudah diterima.
5. Riwayat transaksi: `orders` (order_code, user_id, amount, status, created_at, paid_at) + `payments` (transaction_id Midtrans, metode, status gateway, settled_at). Label status di UI: Pending / Success / Failed / Expired.

## Akses premium

| Produk | Harga default | Penyimpanan akses | Pengecekan |
|---|---|---|---|
| Chat Analysis | Rp10.000 sekali | `entitlements(user_id, product="chat")`, unique | `has_chat_access()` di setiap `POST /chat/analyze` |
| Personalized Tarot | Rp5.000 per reading | `readings.order_id` → order `paid` dengan service `tarot` | `paid_order_for(..., "tarot")` |
| Destiny Matrix | Rp10.000 per reading | sama seperti tarot | `paid_order_for(..., "matrix")` |

Order chat yang sudah dibayar tidak bisa dipakai untuk membuka tarot (dan sebaliknya), karena kode service dicek, bukan cuma status `paid`.

Tarot personal: tanggal lahir wajib diisi saat draw. Server menghitung zodiak, elemen, life path, personal year tahun ini, dan Arcana dari Destiny Matrix. Data itu (bukan tanggal lahirnya) dikirim ke AI dengan instruksi untuk mengaitkan setiap kartu ke pertanyaan dan ke minimal satu detail profil, serta menghindari kalimat generik. Tanpa AI, fallback tetap memakai profil tersebut.

## Perubahan skema (semuanya menambah, tidak ada yang dihapus)

- `users.email_verified_at` (akun lama ditandai terverifikasi satu kali saat kolom dibuat)
- `payments.redirect_url`
- Tabel baru: `email_tokens`, `rate_limits`, `entitlements`

## Skenario tes otomatis

`tests/test_security_payments.py`: email tidak valid ditolak; login ditolak sebelum verifikasi; token sekali pakai dan token palsu; registrasi ganda; resend generik + rate limit; bcrypt; pesan login seragam; brute force → 429; cookie yang disalin tidak berlaku setelah logout; ganti email butuh password; security header; chat terkunci tanpa bayar; harga dari server (field `amount` di request diabaikan); simulator mati; webhook dengan signature palsu dan nominal diubah ditolak; notifikasi "settlement" palsu bertanda tangan valid tetap ditolak bila Status API bilang pending; sukses + duplikat webhook (1 entitlement, 1 event); paid tidak turun jadi expired; status pending dan failed; URL finish tidak dipercaya; pengguna lain tidak bisa lihat/bayar/cek order orang lain; chat dan tarot terpisah; order kedaluwarsa tidak bisa dibayar.
