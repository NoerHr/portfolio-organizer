import io
import os
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from PIL import Image, ImageOps

from app.db import DATA_DIR

_TIERS = ("print", "preview")
_MAX_BYTES = 32 * 1024 * 1024
_MAX_SIDE = 4096
_EXIF_ORIENTATION = 274
_MAX_PHOTO_WORKERS = 4


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "details": details}


def resolve_media_path(
    item: dict[str, Any],
    data_dir: Path = DATA_DIR,
    prefer_tiers: tuple[str, ...] = _TIERS,
) -> tuple[Path | None, dict[str, Any] | None]:
    media_id = item.get("ref_id")
    invalid = _error("INVALID_PATH", "Lokasi file foto tidak valid.", media_id=media_id)
    if (
        not isinstance(media_id, str)
        or not media_id
        or any(c in media_id for c in ("/", "\\", ":", "\0"))
    ):
        return None, invalid

    root = Path(data_dir).resolve() / "media" / "renditions"
    for tier in prefer_tiers:
        if tier not in _TIERS:
            continue
        path = root / tier / f"{media_id}.jpg"
        try:
            if path != path.resolve():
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
        orientation = image.getexif().get(_EXIF_ORIENTATION, 1)
        if image.mode != "RGB" or orientation != 1 or max(image.size) > max_dim:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=90)
            data = buffer.getvalue()
        return PreparedMedia(data, image.width, image.height, None, media_id)


def prepare_media_item(
    item: dict[str, Any], data_dir: Path = DATA_DIR, max_dim: int = 2000
) -> PreparedMedia:
    media_id = item.get("ref_id")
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

    workers = min(max_workers or os.cpu_count() or 1, len(items), _MAX_PHOTO_WORKERS)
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
                task = pool.submit(prepare_media_item, item, data_dir, max_dim)
                pending[task] = index
            done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            for task in done:
                index = pending.pop(task)
                results[index] = task.result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return [results[i] for i in range(len(items))]


def _benchmark_portfolio(base: Path, photo_count: int, size: tuple[int, int]) -> dict:
    import random
    import sqlite3
    from contextlib import closing
    from uuid import UUID

    from app.models.migrate import init_schema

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
        if i >= photo_count:
            original.write_bytes(small.getvalue())
            continue
        tier = _TIERS[i % len(_TIERS)]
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
    return {"title": "Portfolio CASIO", "id": str(UUID(int=31000)), "items": items}


def _time_export(base: Path, portfolio: dict, workers: int) -> tuple[float, float, float]:
    from time import perf_counter

    from app.export.renderer import _media_flowable, render_portfolio_to_pdf

    items = portfolio["items"]
    start = perf_counter()
    batch = prepare_media_batch(items, base, max_workers=workers)
    ready = perf_counter()
    by_id = {photo.media_id: photo for photo in batch}
    result = render_portfolio_to_pdf(
        portfolio["id"],
        str(base / "benchmark.pdf"),
        on_progress=lambda percent: None,
        portfolio_data=portfolio,
        media_builder=lambda item: _media_flowable(by_id[item["ref_id"]]),
    )
    end = perf_counter()
    if result["errors"] or len(by_id) != len(items):
        raise RuntimeError("Ada foto yang gagal diproses saat benchmark")
    return ready - start, end - ready, end - start


def _benchmark(n: int = 48, size: tuple[int, int] = (1920, 1200)) -> None:
    import statistics

    available = sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
    configs = [workers for workers in (1, 2, 4) if not available or workers <= len(available)]
    times = {workers: [] for workers in configs}
    with TemporaryDirectory() as tmp:
        base = Path(tmp)
        portfolio = _benchmark_portfolio(base, n, size)
        if len(portfolio["items"]) != n:
            raise RuntimeError("Ada foto yang gagal diproses saat benchmark")
        print(
            f"300 aktivitas (2022-2026), 30.000 foto, {n} foto dipilih untuk PDF, "
            f"ukuran {size[0]} x {size[1]} piksel, CPU {available or 'sesuai pengaturan sistem'}"
        )
        try:
            for round_no in range(3):
                for workers in configs[round_no:] + configs[:round_no]:
                    if available:
                        os.sched_setaffinity(0, available[:workers])
                    timing = _time_export(base, portfolio, workers)
                    times[workers].append(timing)
                    prepare, compose, total = timing
                    print(
                        f"run={round_no + 1} workers={workers} prepare={prepare:.4f} "
                        f"compose={compose:.4f} total={total:.4f}",
                        flush=True,
                    )
        finally:
            if available:
                os.sched_setaffinity(0, available)

    medians = {
        workers: [statistics.median(column) for column in zip(*runs)]
        for workers, runs in times.items()
    }
    baseline = medians[1][2]
    print("Workers   Prepare(s)   Compose(s)   Total(s)   Speedup")
    for workers, (prepare, compose, total) in medians.items():
        print(
            f"{workers:>7}   {prepare:10.4f}   {compose:10.4f}   {total:8.4f}   "
            f"{baseline / total:6.2f}x"
        )


if __name__ == "__main__":
    import sys

    if "--benchmark" in sys.argv:
        _benchmark()
    else:
        print("Jalankan python -m app.export.media_layout --benchmark")
