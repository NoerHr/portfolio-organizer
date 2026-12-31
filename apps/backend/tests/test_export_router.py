"""Test PDC-6 lead: endpoint POST /export/pdf (router + service).

Portfolio (PDC-5) dan renderer (orang 2/3) di-mock lewat seam di
app.export.service, jadi test ini jalan sebelum modul mereka selesai.
"""
import threading
import time
from pathlib import Path

from app.export import service


def _wait_completed(job_id, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = service.get_job(job_id)
        if job["status"] in ("completed", "failed", "cancelled"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} tidak selesai: {service.get_job(job_id)}")


def test_export_pdf_202_lalu_completed(client, monkeypatch):
    monkeypatch.setattr(service, "load_portfolio",
                        lambda pid: {"id": pid, "items": [{"ref_type": "story", "ref_id": str(i)} for i in range(10)]})

    def fake_render(portfolio_id, output_path, on_progress, should_cancel, **kwargs):
        for percent in (10, 50, 90):
            on_progress(percent)
        Path(output_path).write_bytes(b"%PDF-1.4 fake")

    monkeypatch.setattr(service, "render_pdf", fake_render)

    res = client.post("/export/pdf", json={"portfolio_id": "p1"})
    assert res.status_code == 202
    job_id = res.json()["job_id"]

    job = _wait_completed(job_id)
    assert job["status"] == "completed"
    assert job["progress"] == 100
    assert job["result"]["path"].endswith(f"exports/{job_id}.pdf")
    assert Path(job["result"]["path"]).exists()


def test_portfolio_kosong_ditolak_sebelum_job_dibuat(client, monkeypatch):
    monkeypatch.setattr(service, "load_portfolio", lambda pid: {"id": pid, "items": []})
    created = []
    monkeypatch.setattr(service, "create_job", lambda job_type="pdf_export": created.append(job_type))

    res = client.post("/export/pdf", json={"portfolio_id": "kosong"})
    assert res.status_code == 422
    assert res.json()["code"] == "EMPTY_PORTFOLIO"
    assert created == []  # job tidak boleh dibuat


def test_portfolio_belum_siap_501_bukan_500(client):
    # PDC-5 masih stub di repo ini: harus 501 format standar, bukan crash.
    res = client.post("/export/pdf", json={"portfolio_id": "x"})
    assert res.status_code == 501
    assert res.json()["code"] == "PORTFOLIO_NOT_READY"


def test_render_tidak_mem_blokir_request_lain(client, monkeypatch):
    monkeypatch.setattr(service, "load_portfolio",
                        lambda pid: {"id": pid, "items": [{"ref_type": "story", "ref_id": "1"}]})
    release = threading.Event()

    def slow_render(portfolio_id, output_path, on_progress, should_cancel, **kwargs):
        on_progress(10)
        release.wait(timeout=5)
        Path(output_path).write_bytes(b"%PDF-1.4 fake")

    monkeypatch.setattr(service, "render_pdf", slow_render)
    try:
        start = time.perf_counter()
        res = client.post("/export/pdf", json={"portfolio_id": "p1"})
        assert res.status_code == 202
        assert time.perf_counter() - start < 1  # balas segera, tidak nunggu render
        assert client.get("/health").status_code == 200  # request lain tetap jalan
    finally:
        release.set()
    assert _wait_completed(res.json()["job_id"])["status"] == "completed"
