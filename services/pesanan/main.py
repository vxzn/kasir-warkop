"""Layanan Pesanan: membuat pesanan, memotong stok (via Layanan Menu),
dan meminta tagihan (via Layanan Pembayaran)."""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

import auth

DB_PATH = os.getenv("DB_PATH", "pesanan.db")
MENU_URL = os.getenv("MENU_URL", "http://menu:8000").rstrip("/")
PEMBAYARAN_URL = os.getenv("PEMBAYARAN_URL", "http://pembayaran:8000").rstrip("/")
WIB = timezone(timedelta(hours=7))

auth.muat_konfigurasi()  # gagal sejak awal bila JWT_SECRET / SERVICE_KEY belum diatur

app = FastAPI(title="Layanan Pesanan - Warkop Londho")

# Status yang boleh dituju dari status sekarang.
TRANSISI = {
    "MENUNGGU_PEMBAYARAN": {"DIBAYAR", "BATAL"},
    "DIBAYAR": {"SELESAI"},
    "SELESAI": set(),
    "BATAL": set(),
}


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
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pesanan (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nama_pelanggan TEXT NOT NULL,
                meja TEXT,
                total INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'MENUNGGU_PEMBAYARAN',
                dibuat TEXT NOT NULL,
                dibuat_oleh TEXT,
                dibuat_oleh_nama TEXT,
                dibayar_oleh TEXT,
                dibayar_oleh_nama TEXT
            );
            CREATE TABLE IF NOT EXISTS item_pesanan (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pesanan_id INTEGER NOT NULL REFERENCES pesanan(id),
                menu_id INTEGER NOT NULL,
                nama TEXT NOT NULL,
                harga INTEGER NOT NULL,
                jumlah INTEGER NOT NULL
            );
            """
        )
        # Database lama (sebelum ada pencatatan kasir) ditambah kolomnya tanpa menghapus data.
        ada = {r["name"] for r in conn.execute("PRAGMA table_info(pesanan)")}
        for kolom in ("dibuat_oleh", "dibuat_oleh_nama", "dibayar_oleh", "dibayar_oleh_nama"):
            if kolom not in ada:
                conn.execute(f"ALTER TABLE pesanan ADD COLUMN {kolom} TEXT")


init_db()


class ItemBaru(BaseModel):
    menu_id: int
    jumlah: int = Field(gt=0)


class PesananBaru(BaseModel):
    nama_pelanggan: str = Field(default="Pelanggan", min_length=1)
    meja: str | None = None
    item: list[ItemBaru] = Field(min_length=1)


class UbahStatus(BaseModel):
    # BATAL sengaja tidak ada di sini; gunakan POST /pesanan/{id}/batal
    # supaya stok ikut dikembalikan.
    status: Literal["DIBAYAR", "SELESAI"]


def _ambil(conn, pesanan_id: int):
    p = conn.execute("SELECT * FROM pesanan WHERE id = ?", (pesanan_id,)).fetchone()
    if p is None:
        return None
    hasil = dict(p)
    hasil["item"] = [
        dict(i)
        for i in conn.execute(
            "SELECT menu_id, nama, harga, jumlah FROM item_pesanan WHERE pesanan_id = ?",
            (pesanan_id,),
        ).fetchall()
    ]
    return hasil


def _pulihkan_stok(item: list[tuple[int, int]], headers: dict):
    """Kembalikan stok ke Layanan Menu (best effort)."""
    with httpx.Client(timeout=5, headers=headers) as client:
        for menu_id, jumlah in item:
            try:
                client.post(f"{MENU_URL}/menu/{menu_id}/stok", json={"delta": jumlah})
            except httpx.HTTPError:
                pass


def _gagalkan(dipotong: list[tuple[int, int]], pesanan_id: int | None, headers: dict):
    """Batalkan efek pesanan yang gagal dibuat: stok kembali, data dihapus."""
    _pulihkan_stok(dipotong, headers)
    if pesanan_id is not None:
        with db() as conn:
            conn.execute("DELETE FROM item_pesanan WHERE pesanan_id = ?", (pesanan_id,))
            conn.execute("DELETE FROM pesanan WHERE id = ?", (pesanan_id,))


@app.get("/health")
def health():
    return {"status": "ok", "service": "pesanan"}


# Aturan akses: kasir dan pemilik mengelola pesanan. Status DIBAYAR hanya boleh diatur
# oleh layanan pembayaran (lihat ubah_status), supaya pesanan tidak bisa "dilunasi" tanpa bayar.
@app.post("/pesanan", status_code=201)
def buat_pesanan(data: PesananBaru, klaim: dict = Depends(auth.dibutuhkan("kasir", "pemilik"))):
    pengguna = auth.identitas(klaim)
    # Panggilan antar-layanan memakai kunci layanan; X-User meneruskan siapa kasir yang memicunya.
    headers = auth.header_layanan(pengguna)
    dipotong: list[tuple[int, int]] = []
    pesanan_id = None
    try:
        with httpx.Client(timeout=5, headers=headers) as client:
            baris = []
            for it in data.item:
                r = client.get(f"{MENU_URL}/menu/{it.menu_id}")
                if r.status_code == 404:
                    raise HTTPException(404, f"Menu dengan id {it.menu_id} tidak ditemukan")
                r.raise_for_status()
                menu = r.json()

                r = client.post(
                    f"{MENU_URL}/menu/{it.menu_id}/stok", json={"delta": -it.jumlah}
                )
                if r.status_code == 409:
                    raise HTTPException(409, f"Stok {menu['nama']} tidak cukup")
                r.raise_for_status()

                dipotong.append((it.menu_id, it.jumlah))
                baris.append((it.menu_id, menu["nama"], menu["harga"], it.jumlah))

            total = sum(harga * jumlah for _, _, harga, jumlah in baris)
            with db() as conn:
                cur = conn.execute(
                    "INSERT INTO pesanan (nama_pelanggan, meja, total, status, dibuat, dibuat_oleh, dibuat_oleh_nama) "
                    "VALUES (?, ?, ?, 'MENUNGGU_PEMBAYARAN', ?, ?, ?)",
                    (
                        data.nama_pelanggan,
                        data.meja,
                        total,
                        datetime.now(WIB).isoformat(timespec="seconds"),
                        pengguna["sub"],
                        pengguna["nama"],
                    ),
                )
                pesanan_id = cur.lastrowid
                conn.executemany(
                    "INSERT INTO item_pesanan (pesanan_id, menu_id, nama, harga, jumlah) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(pesanan_id, *b) for b in baris],
                )

            r = client.post(
                f"{PEMBAYARAN_URL}/tagihan",
                json={"pesanan_id": pesanan_id, "jumlah": total},
            )
            r.raise_for_status()
    except HTTPException:
        _gagalkan(dipotong, pesanan_id, headers)
        raise
    except httpx.HTTPError:
        _gagalkan(dipotong, pesanan_id, headers)
        raise HTTPException(502, "Layanan menu/pembayaran tidak dapat dihubungi")

    with db() as conn:
        return _ambil(conn, pesanan_id)


@app.get("/pesanan", dependencies=[Depends(auth.dibutuhkan("kasir", "pemilik"))])
def daftar_pesanan(status: str | None = None, limit: int = 50):
    with db() as conn:
        if status:
            rows = conn.execute(
                "SELECT id FROM pesanan WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM pesanan ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_ambil(conn, r["id"]) for r in rows]


@app.get("/pesanan/{pesanan_id}", dependencies=[Depends(auth.dibutuhkan("kasir", "pemilik"))])
def detail_pesanan(pesanan_id: int):
    with db() as conn:
        p = _ambil(conn, pesanan_id)
    if p is None:
        raise HTTPException(404, "Pesanan tidak ditemukan")
    return p


@app.patch("/pesanan/{pesanan_id}/status")
def ubah_status(
    pesanan_id: int,
    data: UbahStatus,
    klaim: dict = Depends(auth.dibutuhkan("kasir", "pemilik", layanan=True)),
):
    """Dipakai Layanan Pembayaran (-> DIBAYAR) dan tombol 'Selesai' di kasir."""
    dari_layanan = klaim["role"] == "layanan"
    penerima = auth.identitas(klaim) if data.status == "DIBAYAR" else None
    if data.status == "DIBAYAR" and dari_layanan and penerima is None:
        # Tanpa identitas kita tidak akan tahu siapa yang menerima pembayaran.
        raise HTTPException(400, "Identitas penerima pembayaran (X-User) wajib disertakan")
    if data.status == "DIBAYAR" and not dari_layanan:
        raise HTTPException(403, "Status DIBAYAR hanya boleh diatur oleh layanan pembayaran")
    if data.status == "SELESAI" and dari_layanan:
        raise HTTPException(403, "Status SELESAI hanya boleh diatur oleh kasir atau pemilik")
    with db() as conn:
        p = _ambil(conn, pesanan_id)
        if p is None:
            raise HTTPException(404, "Pesanan tidak ditemukan")
        if data.status not in TRANSISI[p["status"]]:
            raise HTTPException(
                409, f"Pesanan berstatus {p['status']}, tidak bisa diubah ke {data.status}"
            )
        if penerima is not None:
            cur = conn.execute(
                "UPDATE pesanan SET status = ?, dibayar_oleh = ?, dibayar_oleh_nama = ? "
                "WHERE id = ? AND status = ?",
                (data.status, penerima["sub"], penerima["nama"], pesanan_id, p["status"]),
            )
        else:
            cur = conn.execute(
                "UPDATE pesanan SET status = ? WHERE id = ? AND status = ?",
                (data.status, pesanan_id, p["status"]),
            )
        if cur.rowcount == 0:
            raise HTTPException(409, "Status pesanan baru saja berubah, coba lagi")
        return _ambil(conn, pesanan_id)


@app.post("/pesanan/{pesanan_id}/batal")
def batalkan_pesanan(pesanan_id: int, klaim: dict = Depends(auth.dibutuhkan("kasir", "pemilik"))):
    """Batalkan pesanan yang belum dibayar: stok dikembalikan, tagihan dibatalkan."""
    headers = auth.header_layanan(auth.identitas(klaim))
    with db() as conn:
        p = _ambil(conn, pesanan_id)
        if p is None:
            raise HTTPException(404, "Pesanan tidak ditemukan")
        cur = conn.execute(
            "UPDATE pesanan SET status = 'BATAL' "
            "WHERE id = ? AND status = 'MENUNGGU_PEMBAYARAN'",
            (pesanan_id,),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                409, f"Pesanan berstatus {p['status']}, hanya pesanan yang belum dibayar bisa dibatalkan"
            )

    _pulihkan_stok([(i["menu_id"], i["jumlah"]) for i in p["item"]], headers)
    try:
        httpx.post(
            f"{PEMBAYARAN_URL}/tagihan/{pesanan_id}/batal",
            headers=headers,
            timeout=5,
        )
    except httpx.HTTPError:
        pass

    with db() as conn:
        return _ambil(conn, pesanan_id)
