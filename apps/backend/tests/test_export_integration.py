"""Integrasi PDC-6: endpoint + service + renderer + media_layout.

Portfolio mock memakai format kontrak DECIDED PDC-5 (docs/api/README.md):
items ter-resolve {ref_type, ref_id, item_order, data}. Job masih fallback
in-memory selama PR PDC-7 belum merge ke upstream.
"""
import time
from pathlib import Path

from fastapi import HTTPException
from PIL import Image

from app.db import DATA_DIR
from app.export import service


def _wait(job_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = service.get_job(job_id)
        if job["status"] in ("completed", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError(service.get_job(job_id))


def _portfolio():
    items = []
    for i in range(6):
        items.append({"ref_type": "story", "ref_id": f"s{i}", "item_order": len(items) + 1,
                      "data": {"id": f"s{i}", "activity_id": "a1", "text": f"Cerita kegiatan {i}.\nBaris kedua."}})
    for i in range(4):
        mid = f"m{i}"
        dest = DATA_DIR / "media" / "renditions" / "print" / f"{mid}.jpg"
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 600), (40 + i * 40, 90, 160)).save(dest, "JPEG")
        items.append({"ref_type": "media", "ref_id": mid, "item_order": len(items) + 1,
                      "data": {"id": mid, "activity_id": "a1", "path": f"media/originals/{mid}.jpg"}})
    # 1 foto korup: job tetap completed + errors (kontrak PDC-7)
    bad = DATA_DIR / "media" / "renditions" / "print" / "mbad.jpg"
    bad.write_bytes(b"bukan gambar")
    items.append({"ref_type": "media", "ref_id": "mbad", "item_order": len(items) + 1,
                  "data": {"id": "mbad", "activity_id": "a1", "path": "media/originals/mbad.jpg"}})
    items.append({"ref_type": "activity", "ref_id": "a1", "item_order": len(items) + 1,
                  "data": {"id": "a1", "type": "training", "title": "Training Kalkulator",
                           "date": "2026-12-01", "description": "Pelatihan guru."}})
    return {"id": "p1", "title": "Portfolio CASIO 2026", "items": items}


def test_export_12_item_jadi_pdf_valid(client, monkeypatch):
    monkeypatch.setattr(service, "load_portfolio", lambda pid: _portfolio())
    res = client.post("/export/pdf", json={"portfolio_id": "p1"})
    assert res.status_code == 202
    job = _wait(res.json()["job_id"])
    assert job["status"] == "completed", job
    assert job["progress"] == 100
    pdf = Path(job["result"]["path"])
    assert pdf.parent.name == "exports" and pdf.exists()
    assert pdf.read_bytes()[:4] == b"%PDF"
    assert any(e["code"] == "MEDIA_CORRUPT" for e in job["result"]["errors"])


def test_portfolio_tidak_ditemukan_http_exception(client, monkeypatch):
    def _raise(pid):
        raise HTTPException(status_code=404, detail="tidak ada")
    # load_portfolio asli meneruskan HTTPException PDC-5 jadi format standar;
    # di sini seam-nya diuji lewat fungsi aslinya dengan get_portfolio dimock.
    import app.routers.portfolios as portfolios
    monkeypatch.setattr(portfolios, "get_portfolio", _raise)
    res = client.post("/export/pdf", json={"portfolio_id": "tidak-ada"})
    assert res.status_code == 404
    assert res.json()["code"] == "PORTFOLIO_NOT_FOUND"
