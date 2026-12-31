from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from app.export import service


class ExportIn(BaseModel):
    portfolio_id: UUID


class ExportAccepted(BaseModel):
    job_id: UUID


class ExportFailure(BaseModel):
    code: str
    message: str
    details: dict


class ExportRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse(
                    status_code=422,
                    content={
                        "code": "INVALID_REQUEST",
                        "message": "portfolio_id harus berupa UUID.",
                        "details": {"field": "portfolio_id"},
                    },
                )
            except service.ExportError as exc:
                return JSONResponse(status_code=exc.status_code, content=exc.to_body())

        return handle


router = APIRouter(prefix="/export", tags=["export"], route_class=ExportRoute)


@router.post(
    "/pdf",
    status_code=202,
    response_model=ExportAccepted,
    responses={code: {"model": ExportFailure} for code in (404, 422, 501, 502, 503)},
)
def export_pdf(payload: ExportIn):
    return {"job_id": service.start_export(str(payload.portfolio_id))}
