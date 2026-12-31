from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.export import service

PID = str(uuid4())


@pytest.fixture
def no_job(monkeypatch):
    create = Mock(side_effect=AssertionError("Job tidak boleh dibuat"))
    monkeypatch.setattr(service.manager, "create_job", create)
    yield
    create.assert_not_called()


def _post(client):
    return client.post("/export/pdf", json={"portfolio_id": PID})


def _check_error(response, status, code):
    assert response.status_code == status
    payload = response.json()
    assert set(payload) == {"code", "message", "details"}
    assert payload["code"] == code
    assert payload["message"] and isinstance(payload["details"], dict)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"portfolio_id": None},
        {"portfolio_id": ""},
        {"portfolio_id": "  "},
        {"portfolio_id": "p1"},
    ],
)
def test_uuid_tidak_valid_ditolak(client, monkeypatch, no_job, payload):
    load = Mock()
    monkeypatch.setattr(service.portfolios, "get_portfolio", load)
    response = client.post("/export/pdf", json=payload)
    _check_error(response, 422, "INVALID_REQUEST")
    load.assert_not_called()


def test_portfolio_kosong_ditolak_sebelum_job_dibuat(client, monkeypatch, no_job):
    monkeypatch.setattr(
        service.portfolios, "get_portfolio", lambda pid: {"id": pid, "title": "Kosong", "items": []}
    )
    _check_error(_post(client), 422, "EMPTY_PORTFOLIO")


@pytest.mark.parametrize(
    "error,status,code",
    [
        (HTTPException(404), 404, "PORTFOLIO_NOT_FOUND"),
        (HTTPException(409), 409, "PORTFOLIO_ERROR"),
        (NotImplementedError(), 501, "PORTFOLIO_NOT_READY"),
        (RuntimeError("internal"), 503, "PORTFOLIO_UNAVAILABLE"),
    ],
)
def test_error_portfolio_sebelum_pembuatan_job(client, monkeypatch, no_job, error, status, code):
    monkeypatch.setattr(service.portfolios, "get_portfolio", Mock(side_effect=error))
    response = _post(client)
    _check_error(response, status, code)
    assert "internal" not in response.text


@pytest.mark.parametrize(
    "response",
    [
        None,
        {"id": PID, "title": "Uji"},
        {"id": str(uuid4()), "title": "Salah", "items": []},
        {"id": PID, "title": "Uji", "items": "rusak"},
    ],
)
def test_data_portfolio_tidak_valid(client, monkeypatch, no_job, response):
    monkeypatch.setattr(service.portfolios, "get_portfolio", lambda pid: response)
    _check_error(_post(client), 502, "INVALID_PORTFOLIO")


def test_ekspor_gagal_jika_pdc7_belum_siap(client, monkeypatch):
    monkeypatch.setattr(
        service.portfolios,
        "get_portfolio",
        lambda pid: {"id": pid, "title": "Uji", "items": [{"ref_type": "story"}]},
    )
    monkeypatch.setattr(service.manager, "create_job", Mock(side_effect=NotImplementedError))
    _check_error(_post(client), 501, "JOB_NOT_READY")


def test_job_gagal_jika_worker_tidak_bisa_dijalankan(client, monkeypatch):
    manager = Mock()
    manager.create_job.return_value = str(uuid4())
    monkeypatch.setattr(service, "manager", manager)
    monkeypatch.setattr(
        service.portfolios,
        "get_portfolio",
        lambda pid: {"id": pid, "title": "Uji", "items": [{"ref_type": "story"}]},
    )
    monkeypatch.setattr(service._executor, "submit", Mock(side_effect=RuntimeError))
    _check_error(_post(client), 503, "JOB_UNAVAILABLE")
    manager.mark_failed.assert_called_once()
    assert manager.mark_failed.call_args.args[0] == manager.create_job.return_value


def test_progres_terlambat_tidak_mengubah_status_akhir(tmp_path, monkeypatch):
    manager = Mock()
    manager.is_cancel_requested.return_value = False
    monkeypatch.setattr(service, "manager", manager)
    monkeypatch.setattr(service, "DATA_DIR", tmp_path)
    ref = str(uuid4())
    progress = service.JobProgress(ref, tmp_path.stat())
    for value in (0, 30, 10, 30, 100):
        progress.update(value)
    progress.close()
    progress.update(45)
    assert [call.args for call in manager.update_progress.call_args_list] == [
        (ref, 0),
        (ref, 30),
        (ref, 99),
    ]


def test_pdf_tidak_disimpan_jika_folder_data_berubah(tmp_path, monkeypatch):
    manager = Mock()
    manager.is_cancel_requested.return_value = False
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(service, "DATA_DIR", root)
    monkeypatch.setattr(service, "manager", manager)

    def swap(pid, partial, *args):
        partial.write_bytes(b"partial")
        root.rename(tmp_path / "backup")
        (root / "exports").mkdir(parents=True)
        (root / "exports" / "keep.pdf").write_bytes(b"existing")
        return {"errors": []}

    monkeypatch.setattr(service, "render_pdf", swap)
    service._run_job(str(uuid4()), {"id": PID}, root.stat())
    assert [p.name for p in (root / "exports").iterdir()] == ["keep.pdf"]
    assert not list(tmp_path.glob(".pdf-*"))
    assert not list((tmp_path / "backup" / "exports").iterdir())
    manager.mark_completed.assert_not_called()
    manager.mark_cancelled.assert_not_called()
    manager.mark_failed.assert_not_called()
    manager.update_progress.assert_called_once()


def test_job_tidak_ditemukan_setelah_database_diganti(tmp_path, monkeypatch):
    manager = Mock()
    manager.is_cancel_requested.return_value = False
    manager.get_job.side_effect = KeyError("job")
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(service, "DATA_DIR", root)
    monkeypatch.setattr(service, "manager", manager)

    def render(pid, partial, *args):
        partial.write_bytes(b"partial")
        return {"errors": []}

    monkeypatch.setattr(service, "render_pdf", render)
    service._run_job(str(uuid4()), {"id": PID}, root.stat())
    assert not list((root / "exports").iterdir())
    assert not list(tmp_path.glob(".pdf-*"))
    manager.mark_completed.assert_not_called()
    manager.mark_failed.assert_not_called()
    manager.restore_job.assert_not_called()


def test_ekspor_mendapat_job_id_tanpa_menunggu_worker_selesai(client, monkeypatch):
    job_ids = [str(uuid4()) for _ in range(7)]
    submit = Mock()
    monkeypatch.setattr(service._executor, "submit", submit)
    monkeypatch.setattr(service.manager, "create_job", Mock(side_effect=job_ids))
    monkeypatch.setattr(
        service.portfolios,
        "get_portfolio",
        lambda pid: {"id": pid, "title": "Uji", "items": [{"ref_type": "story"}]},
    )
    for job_id in job_ids:
        response = _post(client)
        assert response.status_code == 202, response.text
        assert response.json() == {"job_id": job_id}
    assert submit.call_count == len(job_ids)


def test_swagger_export(client):
    api = client.get("/openapi.json").json()
    responses = api["paths"]["/export/pdf"]["post"]["responses"]
    for status in ("404", "422", "501", "502", "503"):
        assert responses[status]["content"]["application/json"]["schema"]["$ref"].endswith(
            "/ExportFailure"
        )
    assert responses["202"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/ExportAccepted"
    )
