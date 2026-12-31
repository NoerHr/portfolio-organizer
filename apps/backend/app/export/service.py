import logging
import os
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
from time import monotonic
from uuid import UUID

from starlette.exceptions import HTTPException

from app.db import DATA_DIR
from app.jobs import manager
from app.routers import portfolios

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pdf-export")
_slots = BoundedSemaphore(6)


class ExportError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}

    def __reduce__(self):
        return type(self), (self.status_code, self.code, self.message, self.details)

    def to_body(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


class ExportCancelled(Exception):
    pass


def load_portfolio(portfolio_id: str) -> dict:
    details = {"portfolio_id": portfolio_id}
    try:
        portfolio = portfolios.get_portfolio(portfolio_id)
    except NotImplementedError as exc:
        raise ExportError(501, "PORTFOLIO_NOT_READY", "PDC-5 belum tersedia.", details) from exc
    except HTTPException as exc:
        if exc.status_code == 404:
            raise ExportError(
                404, "PORTFOLIO_NOT_FOUND", "Portofolio tidak ditemukan.", details
            ) from exc
        raise ExportError(
            exc.status_code, "PORTFOLIO_ERROR", "Portofolio tidak bisa dibaca.", details
        ) from exc
    except Exception as exc:
        log.exception("Gagal membaca portofolio %s", portfolio_id)
        raise ExportError(
            503, "PORTFOLIO_UNAVAILABLE", "Gagal memuat portofolio.", details
        ) from exc

    if (
        not isinstance(portfolio, dict)
        or portfolio.get("id") != portfolio_id
        or not isinstance(portfolio.get("title"), str)
        or not isinstance(portfolio.get("items"), list)
        or not all(isinstance(item, dict) for item in portfolio["items"])
    ):
        raise ExportError(502, "INVALID_PORTFOLIO", "Format data portofolio tidak valid.", details)
    return portfolio


class LibraryChanged(Exception):
    pass


class JobProgress:
    def __init__(self, job_id: str, library: os.stat_result):
        self.job_id = job_id
        self._library = library
        self._lock = Lock()
        self._last = -1
        self._closed = False
        self._next_check = 0.0

    def should_cancel(self) -> bool:
        now = monotonic()
        if now < self._next_check:
            return False
        self.check_library()
        if manager.is_cancel_requested(self.job_id):
            return True
        self._next_check = now + 0.05
        return False

    def check_library(self) -> None:
        try:
            current = DATA_DIR.stat()
        except FileNotFoundError as exc:
            raise LibraryChanged from exc
        if not os.path.samestat(self._library, current):
            raise LibraryChanged

    def check_cancelled(self) -> None:
        self.check_library()
        if manager.is_cancel_requested(self.job_id):
            raise ExportCancelled

    def check_active(self) -> None:
        self.check_cancelled()
        try:
            job = manager.get_job(self.job_id)
        except KeyError as exc:
            raise LibraryChanged from exc
        if job["type"] != "pdf_export" or job["status"] != "running":
            raise LibraryChanged
        if job["cancel_requested"]:
            raise ExportCancelled

    def update(self, percent: int) -> None:
        with self._lock:
            value = min(99, int(percent))
            if self._closed or value <= self._last:
                return
            self.check_cancelled()
            manager.update_progress(self.job_id, value)
            self._last = value

    def close(self) -> None:
        with self._lock:
            self._closed = True


def _render_in_process(
    portfolio_id: str, output_path: str, portfolio: dict, channel: Connection, stop
) -> None:
    from app.export.renderer import render_portfolio_to_pdf

    last = 0

    def report(percent: int) -> None:
        nonlocal last
        if percent > last:
            channel.send(percent)
            last = percent

    with channel:
        try:
            result = render_portfolio_to_pdf(
                portfolio_id, output_path, report, stop.is_set, portfolio_data=portfolio
            )
        except (ExportError, ExportCancelled, OSError) as exc:
            result = exc
        except Exception:
            log.exception("Gagal membuat PDF untuk portofolio %s", portfolio_id)
            result = RuntimeError("Gagal membuat PDF")
        if not stop.is_set():
            channel.send(result)


def render_pdf(
    portfolio_id: str,
    output_path: Path,
    on_progress: Callable[[int], None],
    should_cancel: Callable[[], bool],
    portfolio_data: dict,
) -> dict:
    context = get_context("spawn")
    stop = context.Event()
    control, worker = context.Pipe(duplex=False)
    process = context.Process(
        target=_render_in_process,
        args=(portfolio_id, str(output_path), portfolio_data, worker, stop),
    )
    with control, worker:
        process.start()
        worker.close()
        try:
            while True:
                if should_cancel():
                    raise ExportCancelled
                if not control.poll(0.05):
                    continue
                message = control.recv()
                if isinstance(message, Exception):
                    raise message
                if isinstance(message, dict):
                    return message
                on_progress(message)
        finally:
            stop.set()
            control.close()
            process.join()
            process.close()


def _render_and_publish(progress: JobProgress, portfolio: dict) -> None:
    progress.update(0)
    root = DATA_DIR.resolve()
    folder = root / "exports"
    if folder.resolve() != folder:
        raise OSError("Folder ekspor tidak valid")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{UUID(progress.job_id)}.pdf"
    with TemporaryDirectory(prefix=f".pdf-{progress.job_id}-", dir=root.parent) as stage:
        partial = Path(stage) / "output.part"
        try:
            rendered = render_pdf(
                portfolio["id"], partial, progress.update, progress.should_cancel, portfolio
            )
        finally:
            progress.close()
        result = {"path": target.relative_to(root).as_posix(), "errors": rendered["errors"]}
        progress.check_active()
        if folder.resolve() != folder:
            raise OSError("Lokasi folder ekspor berubah")
        partial.replace(target)
    try:
        progress.check_active()
        manager.mark_completed(progress.job_id, result)
    except Exception:
        progress.check_library()
        target.unlink(missing_ok=True)
        raise


def _run_job(job_id: str, portfolio: dict, library: os.stat_result) -> None:
    progress = JobProgress(job_id, library)
    try:
        _render_and_publish(progress, portfolio)
        return
    except LibraryChanged:
        log.warning("Ekspor %s dihentikan karena folder data atau job berubah", job_id)
        return
    except ExportCancelled:
        error = None
    except ExportError as exc:
        error = exc.to_body()
    except Exception as exc:
        log.exception("Gagal membuat PDF untuk job %s", job_id)
        code = "PDF_WRITE_FAILED" if isinstance(exc, OSError) else "PDF_EXPORT_FAILED"
        error = {
            "code": code,
            "message": "PDF gagal dibuat.",
            "details": {"portfolio_id": portfolio["id"]},
        }

    try:
        progress.check_library()
    except LibraryChanged:
        log.warning("Folder data berubah sebelum job %s selesai", job_id)
        return
    if error is None:
        manager.mark_cancelled(job_id)
    else:
        manager.mark_failed(job_id, error)


def _release_slot(future: Future) -> None:
    _slots.release()
    if exc := future.exception():
        log.error("PDC-7 gagal menyimpan status akhir ekspor", exc_info=exc)


def start_export(portfolio_id: str) -> str:
    try:
        library = DATA_DIR.stat()
    except FileNotFoundError:
        library = None
    except OSError as exc:
        raise ExportError(503, "DATA_UNAVAILABLE", "Folder data tidak bisa dibaca.") from exc
    portfolio = load_portfolio(portfolio_id)
    if not portfolio["items"]:
        raise ExportError(
            422,
            "EMPTY_PORTFOLIO",
            "Portofolio masih kosong. Tambahkan item sebelum mengekspor.",
            {"portfolio_id": portfolio_id},
        )
    if not _slots.acquire(blocking=False):
        raise ExportError(503, "EXPORT_BUSY", "Antrean ekspor penuh. Coba lagi nanti.")
    job_id = None
    try:
        if library is None:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            library = DATA_DIR.stat()
        elif not os.path.samestat(library, DATA_DIR.stat()):
            raise RuntimeError("Folder data berubah saat memuat portofolio")
        job_id = manager.create_job("pdf_export")
        future = _executor.submit(_run_job, job_id, portfolio, library)
    except NotImplementedError as exc:
        _slots.release()
        raise ExportError(501, "JOB_NOT_READY", "PDC-7 belum tersedia.") from exc
    except Exception as exc:
        _slots.release()
        log.exception("Gagal memulai job ekspor")
        error = ExportError(503, "JOB_UNAVAILABLE", "Job ekspor tidak dapat dimulai.")
        if job_id is not None:
            manager.mark_failed(job_id, error.to_body())
        raise error from exc
    future.add_done_callback(_release_slot)
    return job_id
