# [PDC-6] PDF Export Engine

Kirim `POST /export/pdf` dengan body `{"portfolio_id":"<uuid>"}`. Backend mengambil judul dan daftar item dari [PDC-5](https://github.com/drestanto/portfolio-organizer/issues/11#issuecomment-8242288428) sebelum membuat job.

- `404 PORTFOLIO_NOT_FOUND` jika ID portofolio tidak ditemukan.
- `422 EMPTY_PORTFOLIO` jika portofolio masih kosong.
- `501` jika PDC-5 atau PDC-7 belum tersedia. Mock hanya dipakai saat tes.

Kalau datanya valid, backend membuat job `pdf_export` lewat [PDC-7](https://github.com/drestanto/portfolio-organizer/issues/13) dan langsung membalas `202 {"job_id":"<uuid>"}`. Klien tidak perlu menunggu PDF selesai dibuat.

## Proses ekspor

ReportLab menyusun sampul, aktivitas, foto, dan cerita di halaman A4 sesuai urutan item di portofolio. Untuk menghitung jumlah halaman, renderer cukup memakai ukuran tiap foto. Foto baru dimasukkan saat PDF dibuat.

Renderer memakai foto versi `print` dari [PDC-3](https://github.com/drestanto/portfolio-organizer/issues/9) di `media/renditions/print/<ref_id>.jpg`. Kalau file hilang atau rusak, renderer mencoba versi `preview`. Jika keduanya gagal dibaca, foto dilewati dan alasannya dicatat di `result.errors`. Ekspor tetap berjalan untuk item lainnya. Jika semua item gagal dimuat, status job menjadi `failed`.

Cek status lewat `GET /jobs/{job_id}` setiap 0,5–1 detik. Progres naik setiap kali satu halaman selesai, sampai 99%. Setelah PDF selesai ditulis, backend memindahkan file ke `data/exports/` lalu menandai job sebagai `completed` (100%). Nilai `result.path` dihitung dari folder `data/`, misalnya `exports/<job_id>.pdf`.

Untuk membatalkan ekspor, kirim `POST /jobs/{job_id}/cancel`. Status job berubah menjadi `cancelled` setelah proses berhenti dan file sementara dihapus.

## Penerapan PDC (SPEC §8)

- **Process pool.** Setiap ekspor memakai maksimal empat worker untuk menyiapkan foto secara paralel. Satu proses menyusun halaman sesuai urutan di portofolio, terlepas dari foto mana yang selesai lebih dulu.
- **Satu mesin.** Database dan foto ada di komputer pengguna. Ekspor bisa berjalan tanpa internet atau server tambahan. Setiap proses backend bisa menjalankan dua ekspor sekaligus. Sisanya menunggu di antrean dengan status `queued`.
- **FTS5.** Indeks FTS5 di PDC-4 mencatat dokumen mana saja yang memuat tiap kata. Untuk sekitar 30.000 file media, pencarian cukup lewat indeks ini tanpa memeriksa semua dokumen atau membagi tugas ke beberapa proses. PDC-6 langsung memakai daftar item dari PDC-5.
- **SQLite dan WAL.** Di SQLite, hanya satu proses yang bisa menulis ke database pada satu waktu. Dengan WAL, backend tetap bisa membaca data saat proses impor sedang menulis. Hanya proses utama yang mengirim progres ke PDC-7. Sebelum menyimpan PDF, backend mengecek ulang folder data dan job untuk mencegah file masuk ke folder yang salah saat [impor paket](https://github.com/drestanto/portfolio-organizer/issues/15#issuecomment-8220229644).

## Benchmark

Jalankan `python -m app.export.media_layout --benchmark` dari `apps/backend`.

Data uji berisi 300 aktivitas selama 2022–2026 dan 30.000 foto JPEG. Setiap pengujian mengekspor 48 foto yang sama ke satu PDF. Resolusi foto yang dipilih 1.920 × 1.200 piksel. Foto lainnya berukuran 32 × 24 piksel.

Benchmark dijalankan di Linux dengan Python 3.12. Ekspor diuji dengan 1, 2, dan 4 worker. Jumlah CPU dibatasi sesuai jumlah worker. Tiap konfigurasi dijalankan tiga kali secara bergiliran. Tabel di bawah ini menampilkan median waktu tiap tahap dan median waktu total.

| Worker | Persiapan foto (detik) | Penyusunan PDF (detik) | Total (detik) | Speedup (T1/Tn) |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1,9925 | 3,4091 | 5,2239 | 1,00× |
| 2 | 1,1942 | 3,6799 | 4,7660 | 1,10× |
| 4 | 0,8881 | 2,8092 | 3,6973 | 1,41× |

Waktu total dihitung sejak process pool dibuat sampai PDF selesai ditulis. Pembuatan data uji, request HTTP, dan waktu tunggu di antrean tidak ikut dihitung.

Dengan empat worker, persiapan foto 2,24× lebih cepat dibandingkan dengan satu worker. Halaman PDF tetap disusun satu per satu. Waktu ekspor turun dari 5,22 detik menjadi 3,70 detik (speedup 1,41×).
