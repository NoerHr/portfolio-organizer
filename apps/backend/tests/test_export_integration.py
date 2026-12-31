import threading
import time
from importlib.util import find_spec
from uuid import UUID, uuid4

import pytest
from PIL import Image

from app.db import DATA_DIR
from app.export import renderer, service

PID = str(uuid4())
HAS_JOB_ROUTER = find_spec("app.jobs.router") is not None


class FakeJobs:
    def __init__(self):
        self.jobs = {}
        self.lock = threading.Lock()

    def create_job(self, job_type):
        job_id = str(uuid4())
        with self.lock:
            self.jobs[job_id] = {
                "id": job_id,
                "type": job_type,
                "status": "queued",
                "progress": 0,
                "result": None,
                "error": None,
                "cancel_requested": False,
            }
        return job_id

    def get_job(self, job_id):
        with self.lock:
            return self.jobs[job_id].copy()

    def update_progress(self, job_id, percent):
        with self.lock:
            self.jobs[job_id].update(status="running", progress=percent)

    def mark_completed(self, job_id, result):
        with self.lock:
            self.jobs[job_id].update(status="completed", progress=100, result=result)

    def mark_failed(self, job_id, error):
        with self.lock:
            self.jobs[job_id].update(status="failed", error=error)

    def request_cancel(self, job_id):
        with self.lock:
            if self.jobs[job_id]["status"] in ("queued", "running"):
                self.jobs[job_id]["cancel_requested"] = True

    def is_cancel_requested(self, job_id):
        return self.get_job(job_id)["cancel_requested"]

    def mark_cancelled(self, job_id):
        with self.lock:
            self.jobs[job_id].update(status="cancelled")


@pytest.fixture(autouse=True)
def jobs(monkeypatch):
    if not HAS_JOB_ROUTER:
        monkeypatch.setattr(service, "manager", FakeJobs())
    return service.manager


def _job(client, job_id):
    if HAS_JOB_ROUTER:
        response = client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        return response.json()
    return service.manager.get_job(job_id)


def _wait(client, job_id):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = _job(client, job_id)
        if job["status"] in ("completed", "failed", "cancelled"):
            return job
        time.sleep(0.5)
    raise AssertionError(_job(client, job_id))


def _start(client):
    response = client.post("/export/pdf", json={"portfolio_id": PID})
    assert response.status_code == 202, response.text
    assert set(response.json()) == {"job_id"}
    job_id = response.json()["job_id"]
    assert str(UUID(job_id)) == job_id
    return job_id


def _portfolio():
    items = []
    images = []

    def add(ref_type, **data):
        ref = str(uuid4())
        items.append(
            {
                "ref_type": ref_type,
                "ref_id": ref,
                "item_order": len(items) + 1,
                "data": {"id": ref, **data},
            }
        )
        return ref

    for i in range(4):
        aid = add(
            "activity",
            type="training",
            title=f"Pelatihan {i + 1}",
            date="2026-12-01",
            description="Pelatihan guru.",
        )
        mid = add("media", activity_id=aid, path="media/originals/ab/original.jpg")
        tier = "preview" if i % 2 else "print"
        photo = DATA_DIR / "media" / "renditions" / tier / f"{mid}.jpg"
        photo.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (960, 600), (40 + i * 40, 90, 160)).save(photo, "JPEG")
        images.append(photo.read_bytes())
        add("story", activity_id=aid, text=f"Cerita {i + 1}.\nRasio < 5 & nilai > 1.")
    return {"id": PID, "title": "Portfolio CASIO 2026", "items": items}, images


@pytest.fixture
def sample(monkeypatch):
    portfolio, images = _portfolio()
    monkeypatch.setattr(service.portfolios, "get_portfolio", lambda pid: portfolio)
    return portfolio, images


def _pdf(job):
    assert job["status"] == "completed", job
    assert job["progress"] == 100
    assert job["type"] == "pdf_export"
    path = job["result"]["path"]
    assert path == f"exports/{job['id']}.pdf"
    data = (DATA_DIR / path).read_bytes()
    assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    return data


def test_export_12_item_jadi_pdf_valid(client, monkeypatch, jobs, sample):
    portfolio, photos = sample
    updates = []
    original = jobs.update_progress

    def record(job_id, percent):
        updates.append(percent)
        original(job_id, percent)

    monkeypatch.setattr(jobs, "update_progress", record)
    job = _wait(client, _start(client))
    pdf = _pdf(job)
    assert len(portfolio["items"]) == 12
    assert job["result"]["errors"] == []
    assert all(image in pdf for image in photos)
    pages = pdf.count(b"/Type /Page\n")
    assert pages >= 2
    assert updates == [0] + [min(99, i * 100 // pages) for i in range(1, pages + 1)]


def test_kegagalan_sebagian_tetap_menghasilkan_pdf(client, sample):
    portfolio, photos = sample
    for i in (13, 14):
        mid = str(uuid4())
        portfolio["items"].append(
            {"ref_type": "media", "ref_id": mid, "item_order": i, "data": {"id": mid}}
        )
        if i == 13:
            (DATA_DIR / "media" / "renditions" / "print" / f"{mid}.jpg").write_bytes(b"rusak")
    job = _wait(client, _start(client))
    pdf = _pdf(job)
    assert all(image in pdf for image in photos)
    errors = job["result"]["errors"]
    assert [e["code"] for e in errors] == ["MEDIA_CORRUPT", "MEDIA_NOT_FOUND"]
    assert [e["details"]["item_order"] for e in errors] == [13, 14]
    assert all(set(e) == {"code", "message", "details"} for e in errors)


def test_pdf_tidak_dibuat_jika_semua_foto_gagal(client, sample):
    portfolio, _ = sample
    mid = str(uuid4())
    portfolio["items"] = [{"ref_type": "media", "ref_id": mid, "data": {"id": mid}}]
    job = _wait(client, _start(client))
    assert job["status"] == "failed"
    assert job["error"]["code"] == "NO_RENDERABLE_ITEMS"
    assert job["error"]["details"]["errors"][0]["code"] == "MEDIA_NOT_FOUND"
    assert not (DATA_DIR / "exports" / f"{job['id']}.pdf").exists()


def test_render_tidak_memblokir_request_lain(client, monkeypatch, sample):
    entered = threading.Event()
    release = threading.Event()
    render = service.render_pdf

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return render(*args, **kwargs)

    monkeypatch.setattr(service, "render_pdf", hold)
    try:
        start = time.monotonic()
        job_id = _start(client)
        assert time.monotonic() - start < 2
        assert entered.wait(3)
        response = client.get("/activities")
        assert response.status_code == 200 and "items" in response.json()
        assert _job(client, job_id)["status"] == "running"
        assert not (DATA_DIR / "exports" / f"{job_id}.pdf").exists()
    finally:
        release.set()
    _pdf(_wait(client, job_id))


def test_dua_ekspor_bersamaan_dan_callback_terlambat(client, monkeypatch, sample):
    gate = threading.Barrier(2, timeout=8)
    callbacks = []
    render = service.render_pdf

    def synchronize(pid, partial, progress, *args):
        callbacks.append(progress)
        gate.wait()
        return render(pid, partial, progress, *args)

    monkeypatch.setattr(service, "render_pdf", synchronize)
    ids = [_start(client), _start(client)]
    assert ids[0] != ids[1]
    for job_id in ids:
        _pdf(_wait(client, job_id))
    for callback in callbacks:
        callback(50)
    for job_id in ids:
        assert _job(client, job_id)["status"] == "completed"


@pytest.mark.parametrize(
    "failure,expected",
    [
        (OSError("internal/path"), "PDF_WRITE_FAILED"),
        (RuntimeError("internal/path"), "PDF_EXPORT_FAILED"),
    ],
)
def test_file_sementara_dihapus_jika_penulisan_gagal(
    client, monkeypatch, sample, failure, expected
):
    stages = []

    def fail(pid, partial, *args):
        stages.append(partial)
        partial.write_bytes(b"partial")
        raise failure

    monkeypatch.setattr(service, "render_pdf", fail)
    job = _wait(client, _start(client))
    assert job["status"] == "failed" and job["result"] is None
    assert job["error"]["code"] == expected
    assert "internal/path" not in str(job["error"])
    assert not stages[0].parent.exists()
    assert not (DATA_DIR / "exports" / f"{job['id']}.pdf").exists()


@pytest.mark.parametrize("during_render", [True, False])
def test_cancel_hapus_file_dan_abaikan_callback(client, monkeypatch, jobs, sample, during_render):
    entered = threading.Event()
    release = threading.Event()
    callbacks = []
    stages = []

    def hold(pid, partial, progress, should_cancel, portfolio):
        stages.append(partial)
        callbacks.append(progress)
        partial.write_bytes(b"partial")
        progress(50)
        entered.set()
        assert release.wait(5)
        if during_render:
            progress(70)
        return {"errors": []}

    monkeypatch.setattr(service, "render_pdf", hold)
    job_id = _start(client)
    try:
        assert entered.wait(3)
        assert _job(client, job_id)["progress"] == 50
        for _ in range(2):
            if HAS_JOB_ROUTER:
                response = client.post(f"/jobs/{job_id}/cancel")
                assert response.json()["status"] == "cancel_requested"
            else:
                jobs.request_cancel(job_id)
    finally:
        release.set()
    job = _wait(client, job_id)
    assert job["status"] == "cancelled" and job["progress"] < 100
    assert not stages[0].parent.exists()
    assert not (DATA_DIR / "exports" / f"{job_id}.pdf").exists()
    callbacks[0](98)
    assert _job(client, job_id) == job


def test_cerita_panjang_dan_pembatalan_saat_render_halaman(tmp_path, sample):
    portfolio, _ = sample
    portfolio["items"] = [portfolio["items"][2]]
    portfolio["items"][0]["data"]["text"] = "Cerita panjang & aman <b>.\n" * 420
    out = tmp_path / "story.pdf"
    updates = []
    renderer.render_portfolio_to_pdf(PID, str(out), updates.append, portfolio_data=portfolio)
    assert len(updates) > 5
    assert updates == sorted(set(updates))
    assert 0 < updates[0] < updates[-1] == 99
    updates.clear()
    with pytest.raises(service.ExportCancelled):
        renderer.render_portfolio_to_pdf(
            PID,
            str(tmp_path / "cancelled.pdf"),
            updates.append,
            lambda: bool(updates),
            portfolio_data=portfolio,
        )
    assert len(updates) == 1
