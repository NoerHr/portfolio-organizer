"""PDC-6 (lead/integrator): endpoint export PDF.

POST /export/pdf -> 202 {job_id} segera, render jalan async di service.py.
Client polling GET /jobs/{job_id} (PDC-7) untuk progress + path hasil.
"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from app.export import service

router = APIRouter(prefix="/export", tags=["export"])


class ExportIn(BaseModel):
    portfolio_id: str

    @field_validator("portfolio_id")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("portfolio_id tidak boleh kosong")
        return value


@router.post("/pdf", status_code=202)
def export_pdf(payload: ExportIn):
    try:
        job_id = service.start_export(payload.portfolio_id)
    except service.ExportError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body())
    return {"job_id": job_id, "status": "queued"}
