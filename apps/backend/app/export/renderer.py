from __future__ import annotations

import io
from collections.abc import Callable
from copy import copy
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)
from reportlab.platypus import Image as RLImage

from app.export.media_layout import PreparedMedia, fit_image_box, prepare_media_batch
from app.export.service import ExportCancelled, ExportError, load_portfolio

ProgressCallback = Callable[[int], None]
CancelCheck = Callable[[], bool]
MediaBuilder = Callable[[dict], tuple[list[Flowable], list[dict]]]

rl_config.useA85 = False

_MARGIN = 2 * cm
_INK = colors.HexColor("#142B48")
_ACCENT = colors.HexColor("#006D67")
_MUTED = colors.HexColor("#4E6378")
_ACTIVITY_TYPES = {"training": "Pelatihan", "internship": "Magang", "competition": "Kompetisi"}


def _safe_text(value: Any) -> str:
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return escape(text).replace("\n", "<br/>")


def _draw_cover_background(canvas) -> None:
    width, height = A4
    canvas.setFillColor(colors.HexColor("#F0F5F6"))
    canvas.rect(0, 0, width, height, fill=1, stroke=0)
    canvas.setFillColor(_ACCENT)
    canvas.rect(width / 2 - 18, height - 9 * cm, 36, 3, fill=1, stroke=0)
    canvas.setLineWidth(0.9)
    for step in range(26):
        y = 118 + step * 4
        canvas.setStrokeColor(colors.Color(0.1, 0.35 + step * 0.012, 0.50 + step * 0.009))
        canvas.bezier(0, y, 185, 265 - step * 5, 380, 65 + step * 7, width, 250 - step * 5)


def _draw_page(canvas, doc) -> None:
    canvas.saveState()
    if doc.page == 1:
        _draw_cover_background(canvas)
    else:
        canvas.setFillColor(_ACCENT)
        canvas.rect(_MARGIN + 6, A4[1] - 1.65 * cm, 28, 2.5, fill=1, stroke=0)

    canvas.setStrokeColor(colors.HexColor("#C6D3DF"))
    canvas.line(_MARGIN, 1.7 * cm, A4[0] - _MARGIN, 1.7 * cm)
    canvas.setFillColor(_MUTED)
    canvas.setFont("Helvetica", 9)
    canvas.drawString(_MARGIN, 1.1 * cm, "CASIO  /  Portfolio")
    canvas.drawRightString(A4[0] - _MARGIN, 1.1 * cm, f"Halaman {doc.page}")
    canvas.restoreState()


def _normalize_item(item: dict, position: int) -> dict:
    ref_id = item.get("ref_id")
    ref_type = item.get("ref_type")
    data = item.get("data")
    if not ref_id or not isinstance(data, dict) or not data or data.get("id", ref_id) != ref_id:
        ref_type = None
        data = {}
    return {
        "ref_type": ref_type,
        "ref_id": ref_id,
        "item_order": item.get("item_order", position),
        "title": data.get("title"),
        "date": data.get("date"),
        "kind": data.get("type"),
        "text": data.get("text") if ref_type == "story" else data.get("description"),
        "raw": item,
    }


def _media_flowable(prepared: PreparedMedia) -> tuple[list[Flowable], list[dict]]:
    if prepared.error:
        return [], [prepared.error]
    available_width = A4[0] - 2 * _MARGIN - 12
    _, _, width, height = fit_image_box(
        prepared.width,
        prepared.height,
        0,
        0,
        min(available_width, prepared.width),
        min(12 * cm, prepared.height),
    )
    image = RLImage(io.BytesIO(prepared.image_bytes), width=width, height=height, hAlign="CENTER")
    return [image], []


def _document(output, title: str) -> SimpleDocTemplate:
    return SimpleDocTemplate(
        output,
        pagesize=A4,
        title=title,
        leftMargin=_MARGIN,
        rightMargin=_MARGIN,
        topMargin=_MARGIN,
        bottomMargin=2.1 * cm,
    )


def _page_count(flow: list[Flowable], check_cancel: Callable[[], None]) -> int:
    layout = [
        Spacer(node.drawWidth, node.drawHeight) if isinstance(node, RLImage) else copy(node)
        for node in flow
    ]
    draft = _document(io.BytesIO(), "")
    draft.setPageCallBack(lambda page: check_cancel())
    draft.build(layout)
    return draft.page


class _Styles:
    def __init__(self) -> None:
        styles = getSampleStyleSheet()
        self.title = ParagraphStyle(
            "CoverTitle",
            parent=styles["Title"],
            fontSize=28,
            leading=36,
            textColor=_INK,
            spaceAfter=16,
        )
        self.subtitle = ParagraphStyle(
            "CoverSubtitle",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            textColor=_ACCENT,
            fontSize=12,
            leading=18,
            spaceAfter=10,
        )
        self.heading = ParagraphStyle(
            "ItemHeading",
            parent=styles["Heading2"],
            fontSize=21,
            leading=26,
            textColor=_INK,
            spaceBefore=15,
            spaceAfter=6,
            keepWithNext=True,
        )
        self.label = ParagraphStyle(
            "Section",
            parent=self.heading,
            textColor=_ACCENT,
            fontSize=12,
            leading=16,
            spaceBefore=20,
            spaceAfter=8,
        )
        self.meta = ParagraphStyle(
            "ItemMeta",
            parent=styles["Normal"],
            textColor=_ACCENT,
            fontSize=10,
            leading=14,
            spaceAfter=6,
            keepWithNext=True,
        )
        self.body = ParagraphStyle(
            "ItemBody",
            parent=styles["BodyText"],
            textColor=_INK,
            fontSize=12,
            leading=18,
            spaceBefore=0,
            spaceAfter=6,
            allowOrphans=0,
            allowWidows=0,
        )


def _cover(portfolio: dict, title: str, styles: _Styles) -> list[Flowable]:
    cover = [
        Spacer(1, 7.8 * cm),
        Paragraph("CASIO", styles.subtitle),
        Paragraph(_safe_text(title), styles.title),
    ]
    for field in ("description", "date"):
        if portfolio.get(field):
            cover.append(Paragraph(_safe_text(portfolio[field]), styles.subtitle))
    cover.append(PageBreak())
    return cover


def _text_blocks(item: dict, styles: _Styles) -> list[Flowable]:
    title = item["title"]
    if item["ref_type"] == "activity" and title:
        blocks = [Paragraph(_safe_text(title), styles.heading)]
        kind = _ACTIVITY_TYPES.get(item["kind"], item["kind"])
        meta = "   /   ".join(_safe_text(value) for value in (kind, item["date"]) if value)
        if meta:
            blocks.append(Paragraph(meta, styles.meta))
    elif item["ref_type"] == "story" and item["text"]:
        blocks = [Paragraph(_safe_text(title or "Cerita"), styles.label)]
    else:
        return []

    if item["text"]:
        for line in str(item["text"]).splitlines():
            blocks.append(Paragraph(_safe_text(line), styles.body))
    return blocks


def _prepare_photos(
    items: list[dict], workers: int | None, check_cancel: Callable[[], None]
) -> dict[int, PreparedMedia]:
    photos = {index: item["raw"] for index, item in enumerate(items) if item["ref_type"] == "media"}
    batch = prepare_media_batch(
        list(photos.values()), max_workers=workers, check_cancel=check_cancel
    )
    return dict(zip(photos, batch, strict=True))


def _build_flow(
    portfolio: dict,
    title: str,
    check_cancel: Callable[[], None],
    media_builder: MediaBuilder | None,
    workers: int | None,
) -> tuple[list[Flowable], list[dict]]:
    items = [_normalize_item(item, position) for position, item in enumerate(portfolio["items"], 1)]
    if not items:
        raise ExportError(422, "EMPTY_PORTFOLIO", "Portofolio masih kosong.")

    styles = _Styles()
    cover = _cover(portfolio, title, styles)
    photos = _prepare_photos(items, workers, check_cancel) if media_builder is None else {}
    body = []
    errors = []
    for index, item in enumerate(items):
        check_cancel()
        if item["ref_type"] == "media":
            if media_builder is None:
                images, issues = _media_flowable(photos.pop(index))
            else:
                images, issues = media_builder(item["raw"])
            for issue in issues:
                details = {**issue.get("details", {}), "item_order": item["item_order"]}
                errors.append({**issue, "details": details})
            if images:
                body.append(Paragraph(_safe_text(item["title"] or "Foto"), styles.label))
                body.extend(images)
            continue

        blocks = _text_blocks(item, styles)
        if not blocks:
            errors.append(
                {
                    "code": "ITEM_UNAVAILABLE",
                    "message": "Data item tidak tersedia.",
                    "details": {"ref_id": item["ref_id"], "item_order": item["item_order"]},
                }
            )
            continue
        next_is_photo = index + 1 < len(items) and items[index + 1]["ref_type"] == "media"
        if body and item["ref_type"] == "activity" and next_is_photo:
            body.append(CondPageBreak(16 * cm))
        body.extend(blocks)

    if not body:
        raise ExportError(
            422, "NO_RENDERABLE_ITEMS", "Semua item gagal dimuat.", {"errors": errors}
        )
    return cover + body, errors


def render_portfolio_to_pdf(
    portfolio_id: str,
    output_path: str,
    on_progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
    *,
    portfolio_data: dict[str, Any] | None = None,
    media_builder: MediaBuilder | None = None,
    workers: int | None = None,
) -> dict[str, Any]:
    def check_cancel() -> None:
        if should_cancel and should_cancel():
            raise ExportCancelled(f"Ekspor portofolio {portfolio_id} dibatalkan.")

    check_cancel()
    portfolio = portfolio_data if portfolio_data is not None else load_portfolio(portfolio_id)
    title = portfolio.get("title") or f"Portfolio {portfolio_id}"
    flow, errors = _build_flow(portfolio, title, check_cancel, media_builder, workers)

    check_cancel()
    total_pages = _page_count(flow, check_cancel) if on_progress else 0

    def page_done(page: int) -> None:
        check_cancel()
        if on_progress and total_pages:
            on_progress(min(99, page * 100 // total_pages))

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    doc = _document(str(out_file), title)
    doc.setPageCallBack(page_done)
    doc.build(flow, onFirstPage=_draw_page, onLaterPages=_draw_page)
    check_cancel()
    return {"errors": errors}
