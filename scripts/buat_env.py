"""Buat berkas .env berisi rahasia ACAK (tidak ikut ke GitHub).

Pemakaian:
    python scripts/buat_env.py            # buat .env baru (menolak menimpa yang sudah ada)
    python scripts/buat_env.py --demo     # sekaligus aktifkan data contoh 60 hari untuk Rekap
    python scripts/buat_env.py --paksa    # timpa .env yang sudah ada (rahasia lama hilang)

Rahasia dibuat dengan modul `secrets` (acak kriptografis) dan tidak pernah disimpan di kode.
Kata sandi akun ditampilkan SEKALI di layar; simpan, atau lihat lagi di berkas .env.
"""
import argparse
import os
import pathlib
import secrets
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
HURUF = "abcdefghjkmnpqrstuvwxyz23456789"      # tanpa karakter yang mudah tertukar (0/o, 1/l/i)


def sandi_acak(panjang: int = 12) -> str:
    return "".join(secrets.choice(HURUF) for _ in range(panjang))


def isi_env(demo: bool, nilai: dict) -> str:
    return f"""# Dibuat oleh scripts/buat_env.py. JANGAN dibagikan dan JANGAN di-commit (sudah ada di .gitignore).
# Docker Compose membaca berkas ini otomatis.

# Rahasia penandatangan token login (JWT) dan kunci komunikasi antar-layanan.
JWT_SECRET={nilai['JWT_SECRET']}
SERVICE_KEY={nilai['SERVICE_KEY']}

# Kata sandi akun awal. Hanya dipakai SAAT database akun masih kosong (pertama kali jalan).
# Mengubahnya di sini tidak mengubah akun yang sudah ada; untuk itu pakai `docker compose down -v`
# (menghapus data) atau fitur ganti sandi.
PEMILIK_PASSWORD={nilai['PEMILIK_PASSWORD']}
KASIR_PASSWORD={nilai['KASIR_PASSWORD']}

# Lama sesi login (jam).
TOKEN_JAM=8

# Data penjualan CONTOH 60 hari agar Rekap terisi saat demo. Jangan dipakai untuk data sungguhan.
DEMO_DATA={'true' if demo else 'false'}
"""


def main():
    ap = argparse.ArgumentParser(description="Buat berkas .env dengan rahasia acak")
    ap.add_argument("--paksa", action="store_true", help="timpa .env yang sudah ada")
    ap.add_argument("--demo", action="store_true", help="aktifkan DEMO_DATA=true")
    ap.add_argument("--keluaran", default=str(ROOT / ".env"), help="lokasi berkas (bawaan: .env di akar proyek)")
    a = ap.parse_args()

    tujuan = pathlib.Path(a.keluaran)
    if tujuan.exists() and not a.paksa:
        print(f"{tujuan} sudah ada, tidak ditimpa. Pakai --paksa bila memang ingin membuat ulang.")
        return 1

    nilai = {
        "JWT_SECRET": secrets.token_urlsafe(48),
        "SERVICE_KEY": secrets.token_urlsafe(48),
        "PEMILIK_PASSWORD": sandi_acak(),
        "KASIR_PASSWORD": sandi_acak(),
    }
    tujuan.write_text(isi_env(a.demo, nilai), encoding="utf-8")
    try:
        os.chmod(tujuan, 0o600)        # hanya pemilik berkas (diabaikan di Windows)
    except OSError:
        pass

    print(f"Berkas {tujuan} dibuat.")
    print("Akun awal (dibuat saat pertama kali dijalankan):")
    print(f"  pemilik  / {nilai['PEMILIK_PASSWORD']}")
    print(f"  kasir1   / {nilai['KASIR_PASSWORD']}")
    print("Jangan commit berkas .env. Bila docker compose pernah dijalankan dengan sandi lain,")
    print("jalankan `docker compose down -v` agar akun dibuat ulang dengan sandi baru.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
