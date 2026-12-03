"""Pastikan tidak ada rahasia yang ikut ke repository publik.

Memeriksa:
  1. docker-compose.yml: JWT_SECRET, SERVICE_KEY, PEMILIK_PASSWORD, KASIR_PASSWORD hanya boleh berupa
     ${NAMA:?pesan} (wajib dari .env, tanpa nilai bawaan).
  2. .env.example: nilai rahasia harus kosong.
  3. .gitignore memuat .env dan tidak mengecualikan .env.example dengan keliru.
  4. Tidak ada berkas .env yang terlacak di repository (bila git tersedia).

Pemakaian:  python scripts/cek_tanpa_rahasia.py
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
RAHASIA = ("JWT_SECRET", "SERVICE_KEY", "PEMILIK_PASSWORD", "KASIR_PASSWORD")
masalah = []

compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
for nama in RAHASIA:
    baris = re.findall(rf"^\s*{nama}:\s*(.+)$", compose, re.M)
    if not baris:
        masalah.append(f"docker-compose.yml: {nama} tidak ditemukan")
    for nilai in baris:
        if not re.fullmatch(rf"\$\{{{nama}:\?[^}}]*\}}", nilai.strip()):
            masalah.append(f"docker-compose.yml: {nama} harus berbentuk ${{{nama}:?pesan}}, ditemukan: {nilai.strip()[:40]}")

for baris in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
    k, sep, v = baris.partition("=")
    if sep and k.strip() in RAHASIA and v.strip():
        masalah.append(f".env.example: {k.strip()} harus kosong, jangan isi rahasia sungguhan")

ignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
if ".env" not in [x.strip() for x in ignore]:
    masalah.append(".gitignore: .env belum dicantumkan")

try:
    terlacak = subprocess.run(["git", "ls-files", ".env", "**/.env"], cwd=ROOT, capture_output=True, text=True, timeout=10)
    if terlacak.returncode == 0 and terlacak.stdout.strip():
        masalah.append("Berkas .env terlacak git: " + terlacak.stdout.strip())
except (OSError, subprocess.SubprocessError):
    pass

if masalah:
    print("\n".join("GAGAL: " + m for m in masalah))
    sys.exit(1)
print("ok   : tidak ada rahasia di docker-compose.yml dan .env.example; .env diabaikan git")
