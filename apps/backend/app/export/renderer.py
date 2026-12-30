"""PDC-6: render Portfolio jadi PDF A4 dengan ReportLab."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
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

    # 2. Loop setiap item (activity / story / media)
    for idx, item in enumerate(items, start=1):
        _check_cancelled(should_cancel, portfolio_id)

        item_type = item.get("type", "item")
        item_title = item.get("title") or f"Item {idx}"
        story_flow.append(Paragraph(f"{_safe_text(item_title)} ({_safe_text(item_type)})", heading_style))

        if item.get("date"):
            story_flow.append(Paragraph(f"Tanggal: {_safe_text(item['date'])}", meta_style))

        # Teks deskripsi activity atau narasi story
        text = item.get("text") or item.get("story") or item.get("description")
        if text:
            story_flow.append(Paragraph(_safe_text(text), body_style))
            story_flow.append(Spacer(1, 0.4 * cm))

        # Hook untuk tugas Haikal (#3: Media & layout foto)
        if media_builder is not None and item.get("media"):
            try:
                media_nodes, media_errors = media_builder(item)
                story_flow.extend(media_nodes)
                errors.extend(media_errors)
            except Exception as exc:
                errors.append({
                    "item_id": item.get("id"),
                    "code": "MEDIA_SKIPPED",
                    "message": str(exc),
                })

        story_flow.append(Spacer(1, 0.6 * cm))

        # Sisakan 10% terakhir (90 -> 100) untuk tahap build file PDF
        if on_progress:
            percent = int((idx / total) * 90)
            on_progress(percent)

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