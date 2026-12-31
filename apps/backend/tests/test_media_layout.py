"""Test PDC-6 Bagian 3: app.export.media_layout (resolusi path + layout foto)."""
import io
from unittest.mock import MagicMock

import pytest
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.export.media_layout import (
    draw_media_item,
    draw_prepared_media,
    fit_image_box,
    prepare_media_batch,
    prepare_media_item,
    resolve_media_path,
)


def _img(path, size=(40, 20), color="red", exif_orientation=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    if exif_orientation:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        im.save(path, "JPEG", exif=exif)
    else:
        im.save(path, "JPEG")


def _item(**kw):
    return {"ref_type": "media", "ref_id": "m1", "data": {"id": "m1", **kw}}


# --- resolve_media_path ---

def test_prioritas_print_lalu_preview_lalu_original(tmp_path):
    for rel in ("media/renditions/print/m1.jpg", "media/renditions/preview/m1.jpg",
                "media/originals/ab/m1.jpg"):
        _img(tmp_path / rel)
    item = _item(original_path="media/originals/ab/m1.jpg")

    assert resolve_media_path(item, tmp_path)[0].parent.name == "print"
    (tmp_path / "media/renditions/print/m1.jpg").unlink()
    assert resolve_media_path(item, tmp_path)[0].parent.name == "preview"
    (tmp_path / "media/renditions/preview/m1.jpg").unlink()
    assert resolve_media_path(item, tmp_path)[0].parent.name == "ab"


@pytest.mark.parametrize("tier", ["thumbnail", "thumb"])
def test_thumbnail_tidak_pernah_dipilih(tmp_path, tier):
    _img(tmp_path / f"media/renditions/{tier}/m1.jpg")
    item = _item(renditions={tier: f"media/renditions/{tier}/m1.jpg"})

    path, err = resolve_media_path(item, tmp_path)
    assert path is None and err["code"] == "MEDIA_NOT_FOUND"
    # juga kalau dipaksa lewat prefer_tiers
    path, err = resolve_media_path(item, tmp_path, prefer_tiers=(tier,))
    assert path is None and err["code"] == "MEDIA_NOT_FOUND"


def test_rendition_dari_field_renditions(tmp_path):
    _img(tmp_path / "media/renditions/preview/x.jpg")
    item = _item(renditions={"preview": "media/renditions/preview/x.jpg"})
    assert resolve_media_path(item, tmp_path)[0].name == "x.jpg"


@pytest.mark.parametrize("bad", ["../../etc/passwd", "/etc/passwd", "media/../../outside.jpg"])
def test_path_traversal_ditolak(tmp_path, bad):
    path, err = resolve_media_path(_item(original_path=bad), tmp_path)
    assert path is None
    assert err["code"] == "INVALID_PATH"
    assert set(err) == {"code", "message", "details"}


def test_file_hilang_media_not_found(tmp_path):
    path, err = resolve_media_path(_item(original_path="media/originals/zz/hilang.jpg"), tmp_path)
    assert path is None
    assert err["code"] == "MEDIA_NOT_FOUND"
    assert err["details"]["file"] == "media/originals/zz/hilang.jpg"


# --- fit_image_box ---

def test_fit_landscape_terpusat_proporsi_terjaga():
    x, y, w, h = fit_image_box(400, 200, 50, 100, 300, 300)
    assert (w, h) == (300, 150)
    assert (x, y) == (50, 175)  # terpusat vertikal


def test_fit_portrait_terpusat_proporsi_terjaga():
    x, y, w, h = fit_image_box(200, 400, 50, 100, 300, 300)
    assert (w, h) == (150, 300)
    assert (x, y) == (125, 100)  # terpusat horizontal


@pytest.mark.parametrize("args", [(0, 10, 0, 0, 10, 10), (10, -1, 0, 0, 10, 10),
                                  (10, 10, 0, 0, 0, 10), (10, 10, 0, 0, 10, -5)])
def test_fit_dimensi_nol_atau_negatif_ditolak(args):
    with pytest.raises(ValueError):
        fit_image_box(*args)


# --- draw_media_item ---

def test_draw_landscape_dan_portrait_aspect_terjaga(tmp_path):
    _img(tmp_path / "media/originals/a/l.jpg", size=(400, 200))
    _img(tmp_path / "media/originals/a/p.jpg", size=(200, 400))
    for name, ratio in (("l", 2.0), ("p", 0.5)):
        c = MagicMock()
        assert draw_media_item(c, _item(original_path=f"media/originals/a/{name}.jpg"),
                               (0, 0, 300, 300), tmp_path) is None
        w, h = c.drawImage.call_args.kwargs["width"], c.drawImage.call_args.kwargs["height"]
        assert w / h == pytest.approx(ratio)


def test_draw_exif_rotated_ditranspose(tmp_path):
    # Piksel 40x20 + EXIF orientation 6 (rotate 90) => tampil portrait 20x40 (rasio 0.5)
    _img(tmp_path / "media/originals/a/hp.jpg", size=(40, 20), exif_orientation=6)
    c = MagicMock()
    assert draw_media_item(c, _item(original_path="media/originals/a/hp.jpg"),
                           (0, 0, 300, 300), tmp_path) is None
    kw = c.drawImage.call_args.kwargs
    assert kw["width"] / kw["height"] == pytest.approx(0.5)


def test_partial_failure_pdf_tetap_valid_dan_error_per_item(tmp_path):
    _img(tmp_path / "media/originals/a/ok.jpg")
    (tmp_path / "media/originals/a").mkdir(parents=True, exist_ok=True)
    (tmp_path / "media/originals/a/kosong.jpg").write_bytes(b"")
    (tmp_path / "media/originals/a/teks.jpg").write_text("bukan gambar sama sekali")
    items = [
        _item(original_path="media/originals/a/ok.jpg"),
        _item(original_path="media/originals/a/hilang.jpg"),
        _item(original_path="media/originals/a/kosong.jpg"),
        _item(original_path="media/originals/a/teks.jpg"),
    ]

    out = tmp_path / "out.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    errors = []
    for it in items:
        err = draw_media_item(c, it, (50, 300, 495, 450), tmp_path)
        if err:
            errors.append(err)
        c.showPage()
    c.save()

    assert out.read_bytes().startswith(b"%PDF-")
    assert [e["code"] for e in errors] == ["MEDIA_NOT_FOUND", "MEDIA_CORRUPT", "MEDIA_CORRUPT"]
    assert all(set(e) == {"code", "message", "details"} for e in errors)
    assert errors[1]["details"]["file"] == "kosong.jpg"


# --- prepare_media_* (paralel) ---

def test_batch_urutan_identik_dan_partial_failure_1_vs_2_worker(tmp_path):
    _img(tmp_path / "media/originals/a/s.jpg", size=(40, 20))
    _img(tmp_path / "media/originals/a/t.jpg", size=(20, 60))
    (tmp_path / "media/originals/a/rusak.jpg").write_text("bukan gambar")
    items = [_item(original_path=f"media/originals/a/{n}.jpg") for n in ("s", "hilang", "rusak", "t")]

    seq = prepare_media_batch(items, tmp_path, max_workers=1)
    par = prepare_media_batch(items, tmp_path, max_workers=2)

    assert seq == par  # dataclass eq: bytes, ukuran, error, media_id identik & berurutan
    assert [(p.width, p.height) for p in par] == [(40, 20), (0, 0), (0, 0), (20, 60)]
    assert [p.error and p.error["code"] for p in par] == [None, "MEDIA_NOT_FOUND", "MEDIA_CORRUPT", None]
    assert prepare_media_batch([], tmp_path) == []


def test_draw_prepared_media_pdf_valid_dan_aspect_terjaga(tmp_path):
    _img(tmp_path / "media/originals/a/p.jpg", size=(200, 400))
    prepared = prepare_media_item(_item(original_path="media/originals/a/p.jpg"), tmp_path)
    c = MagicMock()
    assert draw_prepared_media(c, prepared, (0, 0, 300, 300)) is None
    kw = c.drawImage.call_args.kwargs
    assert kw["width"] / kw["height"] == pytest.approx(0.5)

    out = tmp_path / "p.pdf"
    pdf = canvas.Canvas(str(out), pagesize=A4)
    assert draw_prepared_media(pdf, prepared, (50, 300, 495, 450)) is None
    err = draw_prepared_media(pdf, prepare_media_item(_item(original_path="x/hilang.jpg"), tmp_path),
                              (50, 300, 495, 450))
    pdf.save()
    assert err["code"] == "MEDIA_NOT_FOUND"
    assert out.read_bytes().startswith(b"%PDF-")


def test_downscale_proporsional_dan_tanpa_upscale(tmp_path):
    _img(tmp_path / "media/originals/a/besar.jpg", size=(3000, 1500))
    _img(tmp_path / "media/originals/a/kecil.jpg", size=(40, 20))
    besar = prepare_media_item(_item(original_path="media/originals/a/besar.jpg"), tmp_path, max_dim=1000)
    kecil = prepare_media_item(_item(original_path="media/originals/a/kecil.jpg"), tmp_path, max_dim=1000)
    assert (besar.width, besar.height) == (1000, 500)
    assert (kecil.width, kecil.height) == (40, 20)
    assert Image.open(io.BytesIO(besar.image_bytes)).size == (1000, 500)
