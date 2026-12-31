"""PDC-6 (lead/integrator): orkestrasi export PDF.

Jembatan antar modul, bukan render-nya sendiri:
- Ambil Portfolio + items dari PDC-5 (app.routers.portfolios.get_portfolio).
- Tolak portfolio kosong SEBELUM job dibuat (DoD Issue #12).
- Buat job lewat PDC-7 (app.jobs.manager), jalankan renderer di thread
  terpisah supaya request lain tidak terblokir, teruskan progress renderer
  ke job, tandai completed/failed/cancelled.
- Hasil PDF di DATA_DIR/exports/<job_id>.pdf, path-nya di result job
  (dibaca client dari GET /jobs/{id} milik PDC-7).

Kontrak anggota lain:
- Renderer (orang 2/3): render_portfolio_to_pdf(portfolio_id, output_path,
  on_progress=None, should_cancel=None) di renderer.py. Panggil
  on_progress(persen) tiap item selesai (bertahap, bukan 0 -> 100), cek
  should_cancel() di loop; kalau True berhenti + raise ExportCancelled.
  Return boleh dict {"errors": [...]} untuk item yang gagal sebagian --
  job tetap completed dengan daftar error itu di result (kontrak PDC-7).
- Job (orang 4): selama PDC-7 masih stub, service jatuh ke job store
  in-memory supaya endpoint bisa didemokan/dites. Begitu manager PDC-7
  jadi, fallback tidak terpakai lagi tanpa mengubah router.
"""
import inspect
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.db import DATA_DIR


class ExportError(Exception):
    """Error format standar SPEC.md §6: {code, message, details}."""

    def __init__(self, status_code, code, message, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}

    def to_body(self):
        return {"code": self.code, "message": self.message, "details": self.details}


class ExportCancelled(Exception):
    """Di-raise renderer saat should_cancel() True di tengah render."""


def load_portfolio(portfolio_id: str) -> dict:
    """Portfolio + items terurut dari PDC-5. Stub -> 501 jelas, bukan 500."""
    from app.routers.portfolios import get_portfolio

    try:
        portfolio = get_portfolio(portfolio_id)
    except NotImplementedError:
        raise ExportError(501, "PORTFOLIO_NOT_READY",
                          "Modul Portfolio (PDC-5) belum selesai, export belum bisa mengambil data portfolio.",
                          {"portfolio_id": portfolio_id})
    except Exception as exc:
        # Kontrak DECIDED (docs/api/README.md): PDC-5 raise HTTPException(404)
        if getattr(exc, "status_code", None) == 404:
            raise ExportError(404, "PORTFOLIO_NOT_FOUND", "Portfolio tidak ditemukan.",
                              {"portfolio_id": portfolio_id})
        raise
    except KeyError:
        raise ExportError(404, "PORTFOLIO_NOT_FOUND", "Portfolio tidak ditemukan.",
                          {"portfolio_id": portfolio_id})
    if not portfolio:
        raise ExportError(404, "PORTFOLIO_NOT_FOUND", "Portfolio tidak ditemukan.",
                          {"portfolio_id": portfolio_id})
    return portfolio


class _InMemoryJobs:
    """Fallback sementara, BUKAN pengganti PDC-7: hilang saat restart dan
    tidak terbaca GET /jobs/{id}. Hanya agar endpoint bisa jalan/dites."""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = {}

    def create(self, job_type):
        job_id = str(uuid.uuid4())
        with self._lock:
            self._jobs[job_id] = {"id": job_id, "type": job_type, "status": "queued",
                                  "progress": 0, "result": None, "error": None,
                                  "cancel_requested": False}
        return job_id

    def update(self, job_id, **fields):
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(fields)

    def get(self, job_id):
        with self._lock:
            if job_id not in self._jobs:
                raise KeyError(job_id)
            return dict(self._jobs[job_id])

    def __contains__(self, job_id):
        with self._lock:
            return job_id in self._jobs


_memory_jobs = _InMemoryJobs()


def _manager():
    from app.jobs import manager
    return manager


def create_job(job_type="pdf_export"):
    try:
        return _manager().create_job(job_type)
    except NotImplementedError:
        return _memory_jobs.create(job_type)


def _is_memory_job(job_id):
    return job_id in _memory_jobs


def update_progress(job_id, percent):
    percent = max(0, min(100, int(percent)))
    if _is_memory_job(job_id):
        _memory_jobs.update(job_id, status="running", progress=percent)
    else:
        _manager().update_progress(job_id, percent)


def mark_completed(job_id, result):
    if _is_memory_job(job_id):
        _memory_jobs.update(job_id, status="completed", progress=100, result=result)
    else:
        _manager().mark_completed(job_id, result)


def mark_failed(job_id, error):
    if _is_memory_job(job_id):
        _memory_jobs.update(job_id, status="failed", error=error)
    else:
        _manager().mark_failed(job_id, error)


def mark_cancelled(job_id):
    if _is_memory_job(job_id):
        _memory_jobs.update(job_id, status="cancelled")
    else:
        _manager().mark_cancelled(job_id)


def is_cancel_requested(job_id):
    if _is_memory_job(job_id):
        return bool(_memory_jobs.get(job_id)["cancel_requested"])
    try:
        return bool(_manager().is_cancel_requested(job_id))
    except NotImplementedError:
        return False


def get_job(job_id):
    """Untuk test/internal. Client membaca lewat GET /jobs/{id} (PDC-7)."""
    if _is_memory_job(job_id):
        return _memory_jobs.get(job_id)
    return _manager().get_job(job_id)


def render_pdf(portfolio_id, output_path, on_progress, should_cancel, portfolio_data=None):
    """Panggil renderer.py; kirim on_progress/should_cancel hanya kalau
    signature-nya menerima (stub awal cuma 2 argumen)."""
    from app.export.renderer import render_portfolio_to_pdf

    params = inspect.signature(render_portfolio_to_pdf).parameters
    kwargs = {}
    if "on_progress" in params:
        kwargs["on_progress"] = on_progress
    if "should_cancel" in params:
        kwargs["should_cancel"] = should_cancel
    if portfolio_data is not None and "portfolio_data" in params:
        kwargs["portfolio_data"] = portfolio_data
    return render_portfolio_to_pdf(portfolio_id, str(output_path), **kwargs)


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pdf-export")


def _run_job(job_id, portfolio_id, output_path: Path, portfolio_data=None):
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        rendered = render_pdf(portfolio_id, output_path,
                   on_progress=lambda p: update_progress(job_id, p),
                   should_cancel=lambda: is_cancel_requested(job_id),
                   portfolio_data=portfolio_data)
    except ExportCancelled:
        output_path.unlink(missing_ok=True)
        mark_cancelled(job_id)
    except NotImplementedError:
        output_path.unlink(missing_ok=True)
        mark_failed(job_id, {"code": "RENDERER_NOT_READY",
                             "message": "Renderer PDF (PDC-6) belum selesai diimplementasikan.",
                             "details": {"portfolio_id": portfolio_id}})
    except Exception as exc:  # job gagal tidak boleh menjatuhkan backend
        output_path.unlink(missing_ok=True)
        mark_failed(job_id, {"code": "PDF_EXPORT_FAILED",
                             "message": f"Export PDF gagal: {exc}",
                             "details": {"portfolio_id": portfolio_id}})
    else:
        result = {"path": str(output_path)}
        if isinstance(rendered, dict) and rendered.get("errors"):
            result["errors"] = rendered["errors"]
        mark_completed(job_id, result)


def start_export(portfolio_id: str) -> str:
    """Validasi -> buat job -> render di thread terpisah -> return job_id.

    Portfolio kosong ditolak SEBELUM job dibuat, dan fungsi ini kembali
    segera (router membalas 202) tanpa menunggu render selesai.
    """
    portfolio = load_portfolio(portfolio_id)
    if len(portfolio.get("items") or []) == 0:
        raise ExportError(422, "EMPTY_PORTFOLIO",
                          "Portfolio kosong (0 item), tidak ada yang bisa di-export ke PDF.",
                          {"portfolio_id": portfolio_id})
    job_id = create_job("pdf_export")
    output_path = DATA_DIR / "exports" / f"{job_id}.pdf"
    _executor.submit(_run_job, job_id, portfolio_id, output_path, portfolio)
    return job_id
