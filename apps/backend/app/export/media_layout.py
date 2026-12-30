"""PDC-6 Bagian 3: resolusi path media + layout foto di halaman PDF (ReportLab).

Contoh pemakaian dari renderer.py (decode paralel di muka, gambar sekuensial di canvas):

    from app.export.media_layout import prepare_media_batch, draw_prepared_media
    media = [it for it in portfolio["items"] if it["ref_type"] == "media"]
    prepared = prepare_media_batch(media, max_workers=4)  # urutan output = urutan input
    errors = [e for p in prepared if (e := draw_prepared_media(c, p, (50, 300, 495, 450)))]
    # errors -> return {"errors": errors}; PreparedMedia gagal digambar sebagai placeholder.
    # Untuk 1 foto saja: draw_media_item(c, item, box) (prepare + draw sekaligus).

`item` = PortfolioItem media (flat atau di bawah key "data") dengan salah satu dari:
`renditions` {tier: path relatif}, `id`/`ref_id` (konvensi media/renditions/<tier>/<id>.jpg),
`original_path`. Semua path relatif terhadap DATA_DIR. Error mengikuti SPEC.md §6:
{"code", "message", "details"}.

Benchmark: cd apps/backend && PYTHONPATH=. .venv/bin/python -m app.export.media_layout --benchmark
"""
import io
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps
from reportlab.lib.utils import ImageReader

from app.db import DATA_DIR

# DoD Issue #12: foto PDF harus print/preview, tidak boleh thumbnail yang pecah saat diperbesar.
_FORBIDDEN_TIERS = {"thumbnail", "thumb"}


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "details": details}


def resolve_media_path(
    item: dict[str, Any],
    data_dir: Path = DATA_DIR,
    prefer_tiers: tuple[str, ...] = ("print", "preview"),
) -> tuple[Path | None, dict[str, Any] | None]:
    """Cari file gambar terbaik: rendition print -> preview -> original_path.

    Return (path_absolut, None) kalau ketemu, atau (None, error_dict) dengan code
    INVALID_PATH (absolute/traversal) atau MEDIA_NOT_FOUND (tidak ada file).
    """
    src = item.get("data") if isinstance(item.get("data"), dict) else item
    media_id = src.get("id") or item.get("ref_id")
    renditions = src.get("renditions") or {}
    base = Path(data_dir).resolve()

    candidates: list[str] = []
    for tier in prefer_tiers:
        if tier in _FORBIDDEN_TIERS:
            continue
        rel = renditions.get(tier) or (f"media/renditions/{tier}/{media_id}.jpg" if media_id else None)
        if rel:
            candidates.append(rel)
    if src.get("original_path"):
        candidates.append(src["original_path"])

    for rel in candidates:
        if Path(rel).is_absolute():
            return None, _error("INVALID_PATH", "Path media harus relatif terhadap data/.",
                                file=str(rel), media_id=media_id)
        full = (base / rel).resolve()
        if not full.is_relative_to(base):
            return None, _error("INVALID_PATH", "Path media keluar dari folder data/.",
                                file=str(rel), media_id=media_id)
        if full.is_file():
            return full, None

    return None, _error("MEDIA_NOT_FOUND", "File media tidak ditemukan.",
                        file=str(candidates[-1]) if candidates else None, media_id=media_id)


def fit_image_box(
    img_w: float, img_h: float, box_x: float, box_y: float, box_w: float, box_h: float
) -> tuple[float, float, float, float]:
    """Skala gambar agar muat di box tanpa gepeng, terpusat. Return (x, y, width, height)."""
    if min(img_w, img_h, box_w, box_h) <= 0:
        raise ValueError("Dimensi gambar dan box harus > 0")
    scale = min(box_w / img_w, box_h / img_h)
    w, h = img_w * scale, img_h * scale
    return box_x + (box_w - w) / 2, box_y + (box_h - h) / 2, w, h


def _placeholder(c, box: tuple[float, float, float, float], label: str) -> None:
    x, y, w, h = box
    c.saveState()
    c.setStrokeGray(0.7)
    c.setLineWidth(0.5)
    c.rect(x, y, w, h)
    c.setFillGray(0.5)
    c.setFont("Helvetica", 9)
    c.drawCentredString(x + w / 2, y + h / 2, label)
    c.restoreState()


@dataclass
class PreparedMedia:
    """Hasil decode siap-embed (picklable, kecil untuk IPC antar proses)."""
    image_bytes: bytes | None
    width: int
    height: int
    error: dict[str, Any] | None
    media_id: str | None = None


def prepare_media_item(
    item: dict[str, Any], data_dir: Path = DATA_DIR, max_dim: int = 2000
) -> PreparedMedia:
    """Resolve -> decode -> EXIF transpose -> RGB -> downscale (tanpa upscale) -> JPEG q85.
    Top-level (aman untuk multiprocessing spawn). Tidak pernah raise untuk masalah file."""
    src = item.get("data") if isinstance(item.get("data"), dict) else item
    media_id = src.get("id") or item.get("ref_id")
    path, err = resolve_media_path(item, data_dir)
    if err:
        return PreparedMedia(None, 0, 0, err, media_id)
    try:
        with Image.open(path) as img:
            img.load()  # paksa decode penuh supaya file korup ketahuan di sini
            img = ImageOps.exif_transpose(img)  # foto portrait HP tidak miring
            if img.mode != "RGB":
                img = img.convert("RGB")
            if max(img.size) > max_dim:
                scale = max_dim / max(img.size)
                img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                                 Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            return PreparedMedia(buf.getvalue(), img.width, img.height, None, media_id)
    except Exception:  # satu file buruk (decode error, bomb, dll) tidak boleh menggagalkan batch
        return PreparedMedia(None, 0, 0, _error(
            "MEDIA_CORRUPT", "File tidak bisa dibaca sebagai gambar/video",
            file=path.name, media_id=media_id), media_id)


def prepare_media_batch(
    items: list[dict[str, Any]], data_dir: Path = DATA_DIR,
    max_workers: int | None = None, max_dim: int = 2000,
) -> list[PreparedMedia]:
    """Decode banyak item paralel (process pool). Urutan output = urutan input."""
    workers = min(max_workers or os.cpu_count() or 1, len(items))
    fn = partial(prepare_media_item, data_dir=data_dir, max_dim=max_dim)
    if workers <= 1:  # hindari overhead spawn untuk batch kecil
        return [fn(it) for it in items]
    with ProcessPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(fn, items))


def draw_prepared_media(
    c, prepared: PreparedMedia, box: tuple[float, float, float, float]
) -> dict[str, Any] | None:
    """Gambar PreparedMedia ke box (x, y, w, h). Gagal -> placeholder + return error dict."""
    if prepared.error:
        label = "Media rusak" if prepared.error["code"] == "MEDIA_CORRUPT" else "Media tidak tersedia"
        _placeholder(c, box, label)
        return prepared.error
    x, y, w, h = fit_image_box(prepared.width, prepared.height, *box)
    c.drawImage(ImageReader(io.BytesIO(prepared.image_bytes)), x, y, width=w, height=h)
    return None


def draw_media_item(
    c, item: dict[str, Any], box: tuple[float, float, float, float], data_dir: Path = DATA_DIR
) -> dict[str, Any] | None:
    """Gambar 1 foto ke canvas dalam box (x, y, w, h). Tidak pernah raise untuk masalah file:
    gagal -> placeholder + return error dict; sukses -> None."""
    return draw_prepared_media(c, prepare_media_item(item, data_dir), box)


def _benchmark(n: int = 48, size: tuple[int, int] = (2400, 1800)) -> None:
    import statistics
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as tmp:
        items = []
        for i in range(n):
            # noise acak = kerja decode/resize/encode yang nyata (bukan gambar polos)
            Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(
                Path(tmp) / f"{i}.jpg", "JPEG", quality=90)
            items.append({"ref_id": str(i), "data": {"id": str(i), "original_path": f"{i}.jpg"}})
        print(f"Benchmark prepare_media_batch: {n} gambar {size[0]}x{size[1]}, cpu_count={os.cpu_count()}")
        times = {}
        for w in (1, 2, 4):
            runs = []
            for _ in range(3):
                t = time.perf_counter()
                out = prepare_media_batch(items, Path(tmp), max_workers=w)
                runs.append(time.perf_counter() - t)
                assert all(p.error is None for p in out)
            times[w] = statistics.median(runs)
        print(f"{'workers':>8} {'waktu (s)':>10} {'speedup':>8}")
        for w, t in times.items():
            print(f"{w:>8} {t:>10.2f} {times[1] / t:>7.2f}x")


if __name__ == "__main__":
    import sys

    if "--benchmark" in sys.argv:
        _benchmark()
    else:
        print("Pakai: python -m app.export.media_layout --benchmark")
