import io
import os
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path, PureWindowsPath
from typing import Any

from PIL import Image, ImageOps
from reportlab.lib.utils import ImageReader

from app.db import DATA_DIR

_TIERS = ("print", "preview")
_MAX_BYTES = 32 * 1024 * 1024
_MAX_SIDE = 4096


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "details": details}


def _media_id(item: dict) -> str:
    data = item["data"] if isinstance(item.get("data"), dict) else item
    return str(item.get("ref_id") or data.get("id") or "")


def resolve_media_path(
    item: dict[str, Any],
    data_dir: Path = DATA_DIR,
    prefer_tiers: tuple[str, ...] = _TIERS,
) -> tuple[Path | None, dict[str, Any] | None]:
    src = item["data"] if isinstance(item.get("data"), dict) else item
    media_id = _media_id(item)
    renditions = src.get("renditions") or {}
    base = Path(data_dir).resolve()
    invalid = _error("INVALID_PATH", "Lokasi file foto tidak valid.", media_id=media_id)
    if not isinstance(renditions, dict) or any(c in media_id for c in ("/", "\\", ":", "\0")):
        return None, invalid

    for tier in prefer_tiers:
        if tier not in _TIERS:
            continue
        folder = base / "media" / "renditions" / tier
        rel = renditions.get(tier)
        if rel is None and media_id:
            rel = f"media/renditions/{tier}/{media_id}.jpg"
        if rel is None:
            continue
        if not isinstance(rel, str) or "\0" in rel or PureWindowsPath(rel).anchor or ":" in rel:
            return None, invalid
        path = base / rel.replace("\\", "/")
        try:
            if (
                not path.is_relative_to(folder)
                or path != path.resolve()
                or path.suffix.lower() not in (".jpg", ".jpeg")
            ):
                return None, invalid
            if path.is_file():
                return path, None
        except (ValueError, OSError, RuntimeError):
            return None, invalid

    return None, _error(
        "MEDIA_NOT_FOUND", "Foto versi print atau preview tidak ditemukan.", media_id=media_id
    )


def fit_image_box(
    img_w: float, img_h: float, box_x: float, box_y: float, box_w: float, box_h: float
) -> tuple[float, float, float, float]:
    if min(img_w, img_h, box_w, box_h) <= 0:
        raise ValueError("Lebar dan tinggi gambar serta area cetak harus lebih dari nol")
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
    image_bytes: bytes | None
    width: int
    height: int
    error: dict[str, Any] | None
    media_id: str | None = None


def _decode(path: Path, media_id: str, max_dim: int) -> PreparedMedia:
    with path.open("rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Ukuran file JPEG terlalu besar")
    with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
        if max(image.size) > _MAX_SIDE:
            raise ValueError("Resolusi foto terlalu tinggi")
        image.load()
        if image.mode != "RGB" or image.getexif().get(274, 1) != 1 or max(image.size) > max_dim:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=90)
            data = buffer.getvalue()
        return PreparedMedia(data, image.width, image.height, None, media_id)


def prepare_media_item(
    item: dict[str, Any], data_dir: Path = DATA_DIR, max_dim: int = 2000
) -> PreparedMedia:
    media_id = _media_id(item)
    failure = None
    for tier in _TIERS:
        path, error = resolve_media_path(item, data_dir, (tier,))
        if error is not None:
            if failure is None or error["code"] == "INVALID_PATH":
                failure = error
            continue
        try:
            return _decode(path, media_id, max_dim)
        except (OSError, SyntaxError, ValueError, TypeError, Image.DecompressionBombError):
            failure = _error(
                "MEDIA_CORRUPT", "Foto tidak dapat dibaca.", file=path.name, media_id=media_id
            )
    return PreparedMedia(None, 0, 0, failure, media_id)


def prepare_media_batch(
    items: list[dict[str, Any]],
    data_dir: Path = DATA_DIR,
    max_workers: int | None = None,
    max_dim: int = 2000,
    *,
    check_cancel: Callable[[], None] | None = None,
) -> list[PreparedMedia]:
    if not items:
        return []
    if check_cancel:
        check_cancel()
    if len(items) == 1:
        return [prepare_media_item(items[0], data_dir, max_dim)]

    workers = min(max_workers or os.cpu_count() or 1, len(items), 4)
    pending = {}
    results = {}
    remaining = iter(enumerate(items))
    pool = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"))
    try:
        while len(results) < len(items):
            if check_cancel:
                check_cancel()
            while len(pending) < 2 * workers:
                entry = next(remaining, None)
                if entry is None:
                    break
                index, item = entry
                pending[pool.submit(prepare_media_item, item, data_dir, max_dim)] = index
            done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            for task in done:
                results[pending.pop(task)] = task.result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return [results[i] for i in range(len(items))]


def draw_prepared_media(
    c, prepared: PreparedMedia, box: tuple[float, float, float, float]
) -> dict[str, Any] | None:
    if prepared.error:
        label = (
            "Media rusak" if prepared.error["code"] == "MEDIA_CORRUPT" else "Media tidak tersedia"
        )
        _placeholder(c, box, label)
        return prepared.error
    x, y, w, h = fit_image_box(prepared.width, prepared.height, *box)
    c.drawImage(ImageReader(io.BytesIO(prepared.image_bytes)), x, y, width=w, height=h)
    return None


def draw_media_item(
    c, item: dict[str, Any], box: tuple[float, float, float, float], data_dir: Path = DATA_DIR
) -> dict[str, Any] | None:
    return draw_prepared_media(c, prepare_media_item(item, data_dir), box)


def _benchmark(n: int = 48, size: tuple[int, int] = (1920, 1200)) -> None:
    import random
    import sqlite3
    import statistics
    import tempfile
    import time
    from contextlib import closing
    from uuid import UUID

    from app.export.renderer import _media_flowable, render_portfolio_to_pdf
    from app.models.migrate import init_schema

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        with closing(sqlite3.connect(base / "library.db")) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            init_schema(conn)
            conn.executemany(
                "INSERT INTO activities(id, type, title, date) VALUES (?, 'training', ?, ?)",
                [
                    (
                        str(UUID(int=i + 1)),
                        f"Aktivitas {i + 1}",
                        f"{2022 + i // 60}-{i % 12 + 1:02}-01",
                    )
                    for i in range(300)
                ],
            )
            conn.commit()
        originals = base / "media" / "originals"
        originals.mkdir(parents=True)
        small = io.BytesIO()
        Image.new("RGB", (32, 24)).save(small, "JPEG")
        rng = random.Random(6)
        items = []
        for i in range(30_000):
            ref = str(UUID(int=i + 301))
            original = originals / f"{ref}.jpg"
            if i >= n:
                original.write_bytes(small.getvalue())
                continue
            tier = _TIERS[i % 2]
            dest = base / "media" / "renditions" / tier / original.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            image = Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))
            image.save(original, "JPEG", quality=90)
            image.save(dest, "JPEG", quality=85)
            items.append(
                {
                    "ref_type": "media",
                    "ref_id": ref,
                    "item_order": i + 1,
                    "data": {
                        "id": ref,
                        "activity_id": str(UUID(int=i % 300 + 1)),
                        "path": original.relative_to(base).as_posix(),
                    },
                }
            )

        portfolio = {"title": "Portfolio CASIO", "id": str(UUID(int=31000)), "items": items}
        available = sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
        configs = [k for k in (1, 2, 4) if not available or k <= len(available)]
        print(
            f"300 aktivitas (2022-2026), 30.000 foto, {n} foto dipilih untuk PDF, "
            f"ukuran {size[0]} x {size[1]} piksel, CPU {available or 'sesuai pengaturan sistem'}"
        )
        times = {k: [] for k in configs}
        try:
            for round_no in range(3):
                for workers in configs[round_no:] + configs[:round_no]:
                    if available:
                        os.sched_setaffinity(0, available[:workers])
                    start = time.perf_counter()
                    batch = prepare_media_batch(items, base, max_workers=workers)
                    ready = time.perf_counter()
                    by_ref = {p.media_id: p for p in batch}
                    result = render_portfolio_to_pdf(
                        portfolio["id"],
                        str(base / "benchmark.pdf"),
                        lambda progress: None,
                        portfolio_data=portfolio,
                        media_builder=lambda item, refs=by_ref: _media_flowable(
                            refs[item["ref_id"]]
                        ),
                    )
                    end = time.perf_counter()
                    if result["errors"] or len(by_ref) != n:
                        raise RuntimeError("Ada foto yang gagal diproses saat benchmark")
                    times[workers].append((ready - start, end - ready, end - start))
                    print(
                        f"run={round_no + 1} workers={workers} prepare={ready - start:.4f} compose={end - ready:.4f} total={end - start:.4f}",
                        flush=True,
                    )
                    del batch, by_ref
        finally:
            if available:
                os.sched_setaffinity(0, available)

        medians = {k: [statistics.median(col) for col in zip(*runs)] for k, runs in times.items()}
        print("Workers   Prepare(s)   Compose(s)   Total(s)   Speedup")
        for k, (prepare, compose, total) in medians.items():
            print(
                f"{k:>7}   {prepare:10.4f}   {compose:10.4f}   {total:8.4f}   {medians[1][2] / total:6.2f}x"
            )


if __name__ == "__main__":
    import sys

    if "--benchmark" in sys.argv:
        _benchmark()
    else:
        print("Jalankan python -m app.export.media_layout --benchmark")
