"""Layanan Pembayaran: membuat tagihan, menerima pembayaran, menghitung
kembalian, lalu memberi tahu Layanan Pesanan bahwa pesanan sudah dibayar."""
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

import auth
import contoh_data
import rekap

DB_PATH = os.getenv("DB_PATH", "pembayaran.db")
PESANAN_URL = os.getenv("PESANAN_URL", "http://pesanan:8000").rstrip("/")
DEMO_DATA = os.getenv("DEMO_DATA", "false").strip().lower() in ("1", "true", "ya", "yes")
WIB = timezone(timedelta(hours=7))

auth.muat_konfigurasi()  # gagal sejak awal bila JWT_SECRET / SERVICE_KEY belum diatur

app = FastAPI(title="Layanan Pembayaran - Kasir Warkop")


def sekarang() -> datetime:
    return datetime.now(WIB)


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tagihan (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pesanan_id INTEGER NOT NULL UNIQUE,
                jumlah INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'BELUM_BAYAR',
                metode TEXT,
                dibayar INTEGER,
                kembalian INTEGER,
                dibuat TEXT NOT NULL,
                waktu_bayar TEXT,
                dibayar_oleh TEXT,
                dibayar_oleh_nama TEXT
            )
            """
        )
        # Database lama (sebelum ada pencatatan penerima pembayaran) ditambah kolomnya, data tetap.
        ada = {r["name"] for r in conn.execute("PRAGMA table_info(tagihan)")}
        for kolom in ("dibayar_oleh", "dibayar_oleh_nama"):
            if kolom not in ada:
                conn.execute(f"ALTER TABLE tagihan ADD COLUMN {kolom} TEXT")
        # Mempercepat rekap, yang selalu menyaring status dan rentang waktu bayar.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tagihan_waktu ON tagihan (status, waktu_bayar)")
        if DEMO_DATA:
            contoh_data.isi(conn, sekarang().date())


init_db()


class TagihanBaru(BaseModel):
    pesanan_id: int
    jumlah: int = Field(gt=0)


class Pembayaran(BaseModel):
    metode: Literal["TUNAI", "QRIS", "TRANSFER"] = "TUNAI"
    # Kosong = uang pas.
    jumlah_bayar: int | None = Field(default=None, gt=0)


def _ambil(conn, pesanan_id: int):
    row = conn.execute(
        "SELECT * FROM tagihan WHERE pesanan_id = ?", (pesanan_id,)
    ).fetchone()
    return dict(row) if row else None


@app.get("/health")
def health():
    return {"status": "ok", "service": "pembayaran"}


# Aturan akses: tagihan dibuat dan dibatalkan hanya oleh layanan pesanan (bukan oleh pengguna
# langsung). Kasir dan pemilik boleh melihat tagihan dan menerima pembayaran. Rekap penjualan
# berisi data keuangan, jadi hanya untuk pemilik.
@app.post("/tagihan", status_code=201, dependencies=[Depends(auth.dibutuhkan(layanan=True))])
def buat_tagihan(data: TagihanBaru):
    with db() as conn:
        try:
            conn.execute(
                "INSERT INTO tagihan (pesanan_id, jumlah, status, dibuat) "
                "VALUES (?, ?, 'BELUM_BAYAR', ?)",
                (data.pesanan_id, data.jumlah, sekarang().isoformat(timespec="seconds")),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Tagihan untuk pesanan ini sudah ada")
        return _ambil(conn, data.pesanan_id)


@app.get("/tagihan", dependencies=[Depends(auth.dibutuhkan("kasir", "pemilik"))])
def daftar_tagihan(status: str | None = None, limit: int = Query(default=50, ge=1, le=200)):
    """Riwayat tagihan terbaru (termasuk siapa yang menerima pembayaran).

    Baris data contoh (pesanan_id negatif, dari DEMO_DATA) tidak ditampilkan di riwayat.
    Untuk status LUNAS, urutan menurut waktu bayar terbaru.
    """
    urut = "waktu_bayar DESC, id DESC" if status == "LUNAS" else "id DESC"
    with db() as conn:
        if status:
            rows = conn.execute(
                f"SELECT * FROM tagihan WHERE status = ? AND pesanan_id > 0 ORDER BY {urut} LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT * FROM tagihan WHERE pesanan_id > 0 ORDER BY {urut} LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


# Rute tetap (laporan, rekap) harus dideklarasikan sebelum /tagihan/{pesanan_id}.
@app.get("/tagihan/laporan", dependencies=[Depends(auth.dibutuhkan("kasir", "pemilik"))])
def laporan_hari_ini():
    hari_ini = sekarang().date().isoformat()
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(jumlah), 0) AS total "
            "FROM tagihan WHERE status = 'LUNAS' AND waktu_bayar LIKE ?",
            (hari_ini + "%",),
        ).fetchone()
    return {
        "tanggal": hari_ini,
        "jumlah_transaksi": row["n"],
        "total_pendapatan": row["total"],
    }


@app.get("/tagihan/rekap", dependencies=[Depends(auth.dibutuhkan("pemilik"))])
def rekap_penjualan(
    periode: Literal["harian", "mingguan", "bulanan"] = "harian",
    tanggal: str | None = None,
):
    """Rekap penjualan satu periode (harian, mingguan, atau bulanan).

    tanggal: tanggal acuan (YYYY-MM-DD); bawaan hari ini. Mingguan = Senin-Minggu yang memuat
    tanggal itu, bulanan = bulan kalender yang memuat tanggal itu.
    """
    try:
        acuan = date.fromisoformat(tanggal) if tanggal else sekarang().date()
    except ValueError:
        raise HTTPException(422, "Format tanggal harus YYYY-MM-DD, contoh 2026-11-18")
    with db() as conn:
        return rekap.ambil_rekap(conn, periode, acuan)


@app.get("/tagihan/{pesanan_id}", dependencies=[Depends(auth.dibutuhkan("kasir", "pemilik"))])
def detail_tagihan(pesanan_id: int):
    with db() as conn:
        t = _ambil(conn, pesanan_id)
    if t is None:
        raise HTTPException(404, "Tagihan tidak ditemukan")
    return t


@app.post("/tagihan/{pesanan_id}/bayar")
def bayar(pesanan_id: int, data: Pembayaran, klaim: dict = Depends(auth.dibutuhkan("kasir", "pemilik"))):
    penerima = auth.identitas(klaim)     # kasir/pemilik yang menerima uang
    with db() as conn:
        t = _ambil(conn, pesanan_id)
    if t is None:
        raise HTTPException(404, "Tagihan tidak ditemukan")
    if t["status"] != "BELUM_BAYAR":
        raise HTTPException(409, f"Tagihan sudah berstatus {t['status']}")

    dibayar = data.jumlah_bayar if data.jumlah_bayar is not None else t["jumlah"]
    if dibayar < t["jumlah"]:
        raise HTTPException(
            400, f"Uang kurang Rp {t['jumlah'] - dibayar:,}".replace(",", ".")
        )
    kembalian = dibayar - t["jumlah"]

    # Tandai LUNAS secara atomik supaya tidak bisa dibayar dua kali.
    with db() as conn:
        cur = conn.execute(
            "UPDATE tagihan SET status = 'LUNAS', metode = ?, dibayar = ?, "
            "kembalian = ?, waktu_bayar = ?, dibayar_oleh = ?, dibayar_oleh_nama = ? "
            "WHERE pesanan_id = ? AND status = 'BELUM_BAYAR'",
            (
                data.metode,
                dibayar,
                kembalian,
                sekarang().isoformat(timespec="seconds"),
                penerima["sub"],
                penerima["nama"],
                pesanan_id,
            ),
        )
        if cur.rowcount == 0:
            raise HTTPException(409, "Tagihan baru saja diproses, coba muat ulang")

    # Beri tahu Layanan Pesanan. Kalau gagal, kembalikan status tagihan.
    try:
        r = httpx.patch(
            f"{PESANAN_URL}/pesanan/{pesanan_id}/status",
            json={"status": "DIBAYAR"},
            headers=auth.header_layanan(penerima),     # X-User: siapa yang menerima pembayaran
            timeout=5,
        )
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        status_baru = "BATAL" if e.response.status_code == 409 else "BELUM_BAYAR"
        _set_status(pesanan_id, status_baru)
        if e.response.status_code == 409:
            raise HTTPException(409, "Pesanan tidak bisa dibayar (mungkin sudah dibatalkan)")
        raise HTTPException(502, "Layanan pesanan menolak pembaruan status")
    except httpx.HTTPError:
        _set_status(pesanan_id, "BELUM_BAYAR")
        raise HTTPException(502, "Layanan pesanan tidak dapat dihubungi")

    with db() as conn:
        return _ambil(conn, pesanan_id)


def _set_status(pesanan_id: int, status: str):
    with db() as conn:
        conn.execute(
            "UPDATE tagihan SET status = ?, metode = NULL, dibayar = NULL, "
            "kembalian = NULL, waktu_bayar = NULL, dibayar_oleh = NULL, dibayar_oleh_nama = NULL "
            "WHERE pesanan_id = ?",
            (status, pesanan_id),
        )


@app.post("/tagihan/{pesanan_id}/batal", dependencies=[Depends(auth.dibutuhkan(layanan=True))])
def batalkan_tagihan(pesanan_id: int):
    with db() as conn:
        t = _ambil(conn, pesanan_id)
        if t is None:
            raise HTTPException(404, "Tagihan tidak ditemukan")
        conn.execute(
            "UPDATE tagihan SET status = 'BATAL' "
            "WHERE pesanan_id = ? AND status = 'BELUM_BAYAR'",
            (pesanan_id,),
        )
        return _ambil(conn, pesanan_id)
