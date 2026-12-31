from __future__ import annotations

import io
from collections.abc import Callable
from copy import copy
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
    CondPageBreak,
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
MediaBuilder = Callable[[dict[str, Any]], tuple[list[Any], list[dict[str, Any]]]]

rl_config.useA85 = False

_MARGIN = 2 * cm
_INK = colors.HexColor("#142B48")
_ACCENT = colors.HexColor("#006D67")
_MUTED = colors.HexColor("#4E6378")


def _safe_text(value: Any) -> str:
    return escape(str(value)).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")


def _draw_page_number(canvas, doc) -> None:
    canvas.saveState()
    if doc.page == 1:
        canvas.setFillColor(colors.HexColor("#F0F5F6"))
        canvas.rect(0, 0, *A4, fill=1, stroke=0)
        canvas.setFillColor(_ACCENT)
        canvas.rect(A4[0] / 2 - 18, A4[1] - 9 * cm, 36, 3, fill=1, stroke=0)
        canvas.setLineWidth(0.9)
        for step in range(26):
            y = 118 + step * 4
            canvas.setStrokeColor(colors.Color(0.1, 0.35 + step * 0.012, 0.50 + step * 0.009))
            canvas.bezier(0, y, 185, 265 - step * 5, 380, 65 + step * 7, A4[0], 250 - step * 5)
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


def _check_cancelled(should_cancel: CancelCheck | None, portfolio_id: str) -> None:
    if should_cancel and should_cancel():
        raise ExportCancelled(f"Ekspor portofolio {portfolio_id} dibatalkan.")


def _normalize_item(item: dict[str, Any]) -> dict[str, Any]:
    data = item.get("data") if isinstance(item.get("data"), dict) else item
    ref_type = item.get("ref_type") or item.get("type")
    return {
        "ref_type": ref_type,
        "ref_id": item.get("ref_id") or data.get("id"),
        "title": data.get("title") or item.get("title"),
        "date": data.get("date"),
        "kind": data.get("type"),
        "text": data.get("text") if ref_type == "story" else data.get("description"),
        "raw": item,
    }


def _media_flowable(prepared: PreparedMedia) -> tuple[list[Any], list[dict]]:
    if prepared.error:
        return [], [prepared.error]
    width = A4[0] - 2 * _MARGIN - 12
    _, _, w, h = fit_image_box(
        prepared.width,
        prepared.height,
        0,
        0,
        min(width, prepared.width),
        min(12 * cm, prepared.height),
    )
    image = RLImage(io.BytesIO(prepared.image_bytes), width=w, height=h, hAlign="CENTER")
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


def _page_count(flow: list, check_cancel: Callable[[], None]) -> int:
    layout = [
        Spacer(node.drawWidth, node.drawHeight) if isinstance(node, RLImage) else copy(node)
        for node in flow
    ]
    draft = _document(io.BytesIO(), "")
    draft.setPageCallBack(lambda page: check_cancel())
    draft.build(layout)
    return draft.page


def _styles():
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CoverTitle", parent=styles["Title"], fontSize=28, leading=36, textColor=_INK, spaceAfter=16
    )
    subtitle_style = ParagraphStyle(
        "CoverSubtitle",
        parent=styles["Normal"],
        alignment=1,
        textColor=_ACCENT,
        fontSize=12,
        leading=18,
        spaceAfter=10,
    )
    heading_style = ParagraphStyle(
        "ItemHeading",
        parent=styles["Heading2"],
        fontSize=21,
        leading=26,
        textColor=_INK,
        spaceBefore=15,
        spaceAfter=6,
        keepWithNext=True,
    )
    label_style = ParagraphStyle(
        "Section",
        parent=heading_style,
        textColor=_ACCENT,
        fontSize=12,
        leading=16,
        spaceBefore=20,
        spaceAfter=8,
    )
    meta_style = ParagraphStyle(
        "ItemMeta",
        parent=styles["Normal"],
        textColor=_ACCENT,
        fontSize=10,
        leading=14,
        spaceAfter=6,
        keepWithNext=True,
    )
    body_style = ParagraphStyle(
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
    return title_style, subtitle_style, heading_style, label_style, meta_style, body_style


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
        _check_cancelled(should_cancel, portfolio_id)

    check_cancel()
    portfolio = portfolio_data if portfolio_data is not None else load_portfolio(portfolio_id)
    items = [_normalize_item(it) for it in portfolio["items"]]
    if not items:
        raise ExportError(422, "EMPTY_PORTFOLIO", "Portofolio masih kosong.")

    title_style, subtitle_style, heading_style, label_style, meta_style, body_style = _styles()
    title = portfolio.get("title") or f"Portfolio {portfolio_id}"
    flow = [
        Spacer(1, 7.8 * cm),
        Paragraph("CASIO", subtitle_style),
        Paragraph(_safe_text(title), title_style),
    ]
    for field in ("description", "date"):
        if portfolio.get(field):
            flow.append(Paragraph(_safe_text(portfolio[field]), subtitle_style))
    flow.append(PageBreak())

    prepared = {}
    if media_builder is None:
        media = {i: it["raw"] for i, it in enumerate(items) if it["ref_type"] == "media"}
        batch = prepare_media_batch(
            list(media.values()), max_workers=workers, check_cancel=check_cancel
        )
        prepared = dict(zip(media, batch, strict=True))

    errors = []
    rendered = 0
    kinds = {"training": "Pelatihan", "internship": "Magang", "competition": "Kompetisi"}
    for index, item in enumerate(items):
        check_cancel()
        ref_type = item["ref_type"]
        heading = item["title"]
        nodes = []
        if ref_type == "media":
            heading = heading or "Foto"
            nodes, issues = (
                media_builder(item["raw"])
                if media_builder
                else _media_flowable(prepared.pop(index))
            )
            for issue in issues:
                details = {
                    **issue.get("details", {}),
                    "item_order": item["raw"].get("item_order", index + 1),
                }
                errors.append({**issue, "details": details})
            if not nodes:
                continue
        elif ref_type in ("activity", "story"):
            if ref_type == "activity" and heading:
                kind = kinds.get(item["kind"], item["kind"])
                meta = "   /   ".join(_safe_text(v) for v in (kind, item["date"]) if v)
                if meta:
                    nodes.append(Paragraph(meta, meta_style))
            if item["text"]:
                for line in str(item["text"]).splitlines():
                    nodes.append(Paragraph(_safe_text(line), body_style))
            if ref_type == "story":
                heading = heading or "Cerita"
        if not heading or (not nodes and ref_type != "activity"):
            errors.append(
                {
                    "code": "ITEM_UNAVAILABLE",
                    "message": "Data item tidak tersedia.",
                    "details": {
                        "ref_id": item["ref_id"],
                        "item_order": item["raw"].get("item_order", index + 1),
                    },
                }
            )
            continue
        if (
            ref_type == "activity"
            and rendered
            and index + 1 < len(items)
            and items[index + 1]["ref_type"] == "media"
        ):
            flow.append(CondPageBreak(16 * cm))
        style = heading_style if ref_type == "activity" else label_style
        flow.append(Paragraph(_safe_text(heading), style))
        flow.extend(nodes)
        rendered += 1

    if not rendered:
        raise ExportError(
            422, "NO_RENDERABLE_ITEMS", "Semua item gagal dimuat.", {"errors": errors}
        )
    check_cancel()
    total = _page_count(flow, check_cancel) if on_progress else None

    def page_done(page: int) -> None:
        check_cancel()
        if on_progress:
            on_progress(min(99, page * 100 // total))

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    doc = _document(str(out_file), title)
    doc.setPageCallBack(page_done)
    doc.build(flow, onFirstPage=_draw_page_number, onLaterPages=_draw_page_number)
    check_cancel()
    return {"errors": errors}
