"""PDC-6: render Portfolio jadi PDF A4 dengan ReportLab."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image as RLImage,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)

from app.export.service import ExportCancelled, load_portfolio

ProgressCallback = Callable[[int], None]  # on_progress(persen 0..100)
CancelCheck = Callable[[], bool]
MediaBuilder = Callable[[dict[str, Any]], tuple[list[Any], list[dict[str, Any]]]]


def _safe_text(value: Any) -> str:
    """Escape karakter XML agar tidak merusak parser Paragraph ReportLab."""
    return escape(str(value))


def _draw_page_number(canvas, doc) -> None:
    """Tulis nomor halaman di kanan bawah setiap halaman."""
    canvas.saveState()
    canvas.setFont("Helvetica", 9)
    canvas.drawRightString(A4[0] - 2 * cm, 1.2 * cm, f"Halaman {doc.page}")
    canvas.restoreState()


def _check_cancelled(should_cancel: CancelCheck | None, portfolio_id: str) -> None:
    if should_cancel and should_cancel():
        raise ExportCancelled(f"Export portfolio {portfolio_id} dibatalkan.")


def _normalize_item(item: dict[str, Any]) -> dict[str, Any]:
    """Samakan bentuk item kontrak PDC-5 {ref_type, ref_id, item_order, data}
    (DECIDED di docs/api/README.md) dengan bentuk flat lama renderer."""
    data = item.get("data") if isinstance(item.get("data"), dict) else {}
    ref_type = item.get("ref_type") or item.get("type") or "item"
    title = (
        item.get("title") or data.get("title")
        or {"story": "Cerita", "media": "Foto", "activity": "Kegiatan"}.get(ref_type, "Item")
    )
    return {
        "ref_type": ref_type,
        "ref_id": item.get("ref_id") or data.get("id") or item.get("id"),
        "title": title,
        "date": item.get("date") or data.get("date"),
        "text": item.get("text") or item.get("story") or data.get("text")
        or item.get("description") or data.get("description"),
        "raw": item,
    }


def _media_flowable(prepared) -> tuple[list[Any], list[dict[str, Any]]]:
    """PreparedMedia (media_layout) -> flowable Platypus, placeholder kalau gagal."""
    if prepared is None or prepared.error or not prepared.image_bytes:
        err = (prepared.error if prepared else None) or {
            "code": "MEDIA_NOT_FOUND", "message": "Media tidak tersedia.", "details": {}}
        label = "Media rusak" if err.get("code") == "MEDIA_CORRUPT" else "Media tidak tersedia"
        return [Paragraph(f"[{label}]", getSampleStyleSheet()["Italic"])], [err]
    max_w, max_h = A4[0] - 4 * cm, 12 * cm
    scale = min(max_w / prepared.width, max_h / prepared.height, 1.0)
    img = RLImage(ImageReader(io.BytesIO(prepared.image_bytes)),
                  width=prepared.width * scale, height=prepared.height * scale)
    img.hAlign = "CENTER"
    return [img], []


def render_portfolio_to_pdf(
    portfolio_id: str,
    output_path: str,
    on_progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
    *,
    portfolio_data: dict[str, Any] | None = None,
    media_builder: MediaBuilder | None = None,
) -> dict[str, Any]:
    """Render portfolio menjadi file PDF A4.

    - Memanggil on_progress(persen) secara bertahap tiap item selesai.
    - Mengecek should_cancel() di tiap iterasi; jika True, raise ExportCancelled.
    - Mengembalikan dict {"errors": [...]} untuk item/media yang gagal sebagian.
    """
    _check_cancelled(should_cancel, portfolio_id)

    portfolio = portfolio_data if portfolio_data is not None else load_portfolio(portfolio_id)
    items: list[dict[str, Any]] = list(portfolio.get("items") or [])
    if not items:
        raise ValueError("Portfolio kosong; tidak ada item untuk di-export ke PDF.")

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CoverTitle", parent=styles["Title"], fontSize=24, spaceAfter=14
    )
    subtitle_style = ParagraphStyle(
        "CoverSubtitle", parent=styles["Normal"], fontSize=12, spaceAfter=8
    )
    heading_style = ParagraphStyle(
        "ItemHeading", parent=styles["Heading2"], spaceBefore=10, spaceAfter=6, keepWithNext=True
    )
    meta_style = ParagraphStyle(
        "ItemMeta", parent=styles["Italic"], fontSize=9, spaceAfter=6, keepWithNext=True
    )
    body_style = styles["BodyText"]

    story_flow: list[Any] = []
    errors: list[dict[str, Any]] = []
    total = len(items)

    # 1. Cover / Judul
    portfolio_title = portfolio.get("title") or f"Portfolio {portfolio_id}"
    story_flow.append(Spacer(1, 5 * cm))
    story_flow.append(Paragraph(_safe_text(portfolio_title), title_style))
    if portfolio.get("description"):
        story_flow.append(Paragraph(_safe_text(portfolio["description"]), subtitle_style))
    if portfolio.get("date"):
        story_flow.append(Paragraph(f"Tanggal: {_safe_text(portfolio['date'])}", subtitle_style))
    story_flow.append(PageBreak())

    # 2. Decode foto paralel di muka (media_layout, process pool), urutan tetap.
    normalized = [_normalize_item(it) for it in items]
    prepared_by_idx: dict[int, Any] = {}
    if media_builder is None:
        media_idx = [i for i, it in enumerate(normalized) if it["ref_type"] == "media"]
        if media_idx:
            from app.export.media_layout import prepare_media_batch
            prepared = prepare_media_batch([normalized[i]["raw"] for i in media_idx])
            prepared_by_idx = dict(zip(media_idx, prepared))

    # 3. Loop setiap item (activity / story / media)
    for idx, item in enumerate(normalized, start=1):
        _check_cancelled(should_cancel, portfolio_id)

        story_flow.append(Paragraph(
            f"{_safe_text(item['title'])} ({_safe_text(item['ref_type'])})", heading_style))
        if item["date"]:
            story_flow.append(Paragraph(f"Tanggal: {_safe_text(item['date'])}", meta_style))
        if item["text"]:
            # Paragraph ReportLab: newline jadi <br/> supaya paragraf tidak menyatu
            story_flow.append(Paragraph(_safe_text(item["text"]).replace("\n", "<br/>"), body_style))
            story_flow.append(Spacer(1, 0.4 * cm))

        if item["ref_type"] == "media":
            try:
                if media_builder is not None:
                    media_nodes, media_errors = media_builder(item["raw"])
                else:
                    media_nodes, media_errors = _media_flowable(prepared_by_idx.get(idx - 1))
                story_flow.extend(media_nodes)
                errors.extend(media_errors)
            except Exception as exc:
                errors.append({"code": "MEDIA_SKIPPED", "message": str(exc),
                               "details": {"media_id": item["ref_id"]}})

        story_flow.append(Spacer(1, 0.6 * cm))
        if on_progress:
            on_progress(int((idx / total) * 90))

    _check_cancelled(should_cancel, portfolio_id)

    doc = SimpleDocTemplate(
        str(out_file),
        pagesize=A4,
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
        title=str(portfolio_title),
    )
    doc.build(story_flow, onFirstPage=_draw_page_number, onLaterPages=_draw_page_number)

    if on_progress:
        on_progress(99)

    return {"errors": errors}