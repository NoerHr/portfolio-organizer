import io
from functools import partial

import pytest
from PIL import Image

from app.export import renderer
from app.export.media_layout import (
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


def _item(media_id="m1", **data):
    return {"ref_type": "media", "ref_id": media_id, "data": {"id": media_id, **data}}


def test_prioritas_print_lalu_preview_tanpa_original(tmp_path):
    for rel in (
        "media/renditions/print/m1.jpg",
        "media/renditions/preview/m1.jpg",
        "media/originals/ab/m1.jpg",
    ):
        _img(tmp_path / rel)
    item = _item(path="media/originals/ab/m1.jpg")

    assert resolve_media_path(item, tmp_path)[0].parent.name == "print"
    (tmp_path / "media/renditions/print/m1.jpg").unlink()
    assert resolve_media_path(item, tmp_path)[0].parent.name == "preview"
    (tmp_path / "media/renditions/preview/m1.jpg").unlink()
    path, error = resolve_media_path(item, tmp_path)
    assert path is None and error["code"] == "MEDIA_NOT_FOUND"


@pytest.mark.parametrize("tier", ["thumbnail", "thumb"])
def test_thumbnail_tidak_pernah_dipilih(tmp_path, tier):
    _img(tmp_path / f"media/renditions/{tier}/m1.jpg")
    item = _item(renditions={tier: f"media/renditions/{tier}/m1.jpg"})

    path, err = resolve_media_path(item, tmp_path)
    assert path is None and err["code"] == "MEDIA_NOT_FOUND"

    path, err = resolve_media_path(item, tmp_path, prefer_tiers=(tier,))
    assert path is None and err["code"] == "MEDIA_NOT_FOUND"


def test_rendition_lain_tidak_menggantikan_foto_pilihan(tmp_path):
    _img(tmp_path / "media/renditions/preview/m1.jpg")
    _img(tmp_path / "media/renditions/preview/x.jpg")
    item = _item(renditions={"preview": "media/renditions/preview/x.jpg"})
    assert resolve_media_path(item, tmp_path)[0].name == "m1.jpg"


@pytest.mark.parametrize("bad", ["../../etc/passwd", "/etc/passwd", "media/../../outside.jpg"])
def test_path_traversal_ditolak(tmp_path, bad):
    path, err = resolve_media_path(_item(bad), tmp_path)
    assert path is None
    assert err["code"] == "INVALID_PATH"
    assert set(err) == {"code", "message", "details"}


def test_file_hilang_media_not_found(tmp_path):
    path, err = resolve_media_path(_item(path="media/originals/zz/hilang.jpg"), tmp_path)
    assert path is None
    assert err["code"] == "MEDIA_NOT_FOUND"
    assert err["details"]["media_id"] == "m1"


def test_fit_landscape_terpusat_proporsi_terjaga():
    x, y, w, h = fit_image_box(400, 200, 50, 100, 300, 300)
    assert (w, h) == (300, 150)
    assert (x, y) == (50, 175)


def test_fit_portrait_terpusat_proporsi_terjaga():
    x, y, w, h = fit_image_box(200, 400, 50, 100, 300, 300)
    assert (w, h) == (150, 300)
    assert (x, y) == (125, 100)


@pytest.mark.parametrize(
    "args",
    [(0, 10, 0, 0, 10, 10), (10, -1, 0, 0, 10, 10), (10, 10, 0, 0, 0, 10), (10, 10, 0, 0, 10, -5)],
)
def test_fit_dimensi_nol_atau_negatif_ditolak(args):
    with pytest.raises(ValueError):
        fit_image_box(*args)


@pytest.mark.parametrize(
    "size,orientation,ratio",
    [((900, 450), None, 2.0), ((450, 900), None, 0.5), ((40, 20), 6, 0.5)],
)
def test_rasio_foto_dan_rotasi_exif(tmp_path, size, orientation, ratio):
    _img(tmp_path / "media/renditions/print/m1.jpg", size=size, exif_orientation=orientation)
    photo = prepare_media_item(_item(), tmp_path)
    images, errors = renderer._media_flowable(photo)
    assert errors == []
    assert images[0].drawWidth / images[0].drawHeight == pytest.approx(ratio)


def _render(tmp_path, monkeypatch, items):
    monkeypatch.setattr(
        renderer, "prepare_media_batch", partial(prepare_media_batch, data_dir=tmp_path)
    )
    out = tmp_path / "portfolio.pdf"
    portfolio = {"id": "p1", "title": "Foto", "items": items}
    result = renderer.render_portfolio_to_pdf("p1", str(out), portfolio_data=portfolio)
    pdf = out.read_bytes()
    assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
    return pdf, result["errors"]


def test_partial_failure_pdf_tetap_valid_dan_error_per_item(tmp_path, monkeypatch):
    folder = tmp_path / "media/renditions/print"
    _img(folder / "ok.jpg")
    (folder / "kosong.jpg").write_bytes(b"")
    (folder / "teks.jpg").write_text("bukan gambar")
    items = [_item(name) for name in ("ok", "hilang", "kosong", "teks")]

    pdf, errors = _render(tmp_path, monkeypatch, items)
    assert (folder / "ok.jpg").read_bytes() in pdf
    assert [e["code"] for e in errors] == ["MEDIA_NOT_FOUND", "MEDIA_CORRUPT", "MEDIA_CORRUPT"]
    assert all(set(e) == {"code", "message", "details"} for e in errors)
    assert errors[1]["details"]["file"] == "kosong.jpg"


def test_batch_urutan_identik_dan_partial_failure_1_vs_2_worker(tmp_path):
    _img(tmp_path / "media/renditions/print/s.jpg", size=(40, 20))
    _img(tmp_path / "media/renditions/print/t.jpg", size=(20, 60))
    (tmp_path / "media/renditions/print/rusak.jpg").write_text("bukan gambar")
    items = [_item(n) for n in ("s", "hilang", "rusak", "t")]

    seq = prepare_media_batch(items, tmp_path, max_workers=1)
    par = prepare_media_batch(items, tmp_path, max_workers=2)

    assert seq == par
    assert [(p.width, p.height) for p in par] == [(40, 20), (0, 0), (0, 0), (20, 60)]
    assert [p.error and p.error["code"] for p in par] == [
        None,
        "MEDIA_NOT_FOUND",
        "MEDIA_CORRUPT",
        None,
    ]
    assert prepare_media_batch([], tmp_path) == []


@pytest.mark.parametrize("missing_data", [None, {}, {"id": "m1"}])
def test_pdf_hanya_memuat_foto_dengan_referensi_valid(tmp_path, monkeypatch, missing_data):
    folder = tmp_path / "media/renditions/print"
    _img(folder / "m1.jpg", color="blue")
    _img(folder / "m2.jpg", color="red")
    selected = _item("m1", renditions={"print": "media/renditions/print/m2.jpg"})
    missing = {"ref_type": "media", "ref_id": "m2", "item_order": 2, "data": missing_data}

    pdf, errors = _render(tmp_path, monkeypatch, [selected, missing])
    assert (folder / "m1.jpg").read_bytes() in pdf
    assert (folder / "m2.jpg").read_bytes() not in pdf
    assert len(errors) == 1
    assert errors[0]["code"] == "ITEM_UNAVAILABLE"
    assert errors[0]["details"] == {"ref_id": "m2", "item_order": 2}


def test_downscale_proporsional_dan_tanpa_upscale(tmp_path):
    _img(tmp_path / "media/renditions/print/besar.jpg", size=(3000, 1500))
    _img(tmp_path / "media/renditions/print/kecil.jpg", size=(40, 20))
    besar = prepare_media_item(_item("besar"), tmp_path, max_dim=1000)
    kecil = prepare_media_item(_item("kecil"), tmp_path, max_dim=1000)
    assert (besar.width, besar.height) == (1000, 500)
    assert (kecil.width, kecil.height) == (40, 20)
    assert Image.open(io.BytesIO(besar.image_bytes)).size == (1000, 500)


def test_print_korup_turun_ke_preview(tmp_path):
    folder = tmp_path / "media" / "renditions"
    (folder / "print").mkdir(parents=True)
    (folder / "print" / "m1.jpg").write_bytes(b"rusak")
    preview = folder / "preview" / "m1.jpg"
    _img(preview, size=(200, 400))
    photo = prepare_media_item(_item(), tmp_path)
    assert photo.error is None
    assert photo.image_bytes == preview.read_bytes()


@pytest.mark.parametrize(
    "rel",
    [
        "media/originals/ab/m1.jpg",
        "media/renditions/thumbnail/m1.jpg",
        "media/renditions/print/../preview/m1.jpg",
        "C:/outside.jpg",
        r"..\..\outside.jpg",
    ],
)
def test_tolak_path_yang_menyamar_sebagai_print(tmp_path, rel):
    _img(tmp_path / "media/renditions/thumbnail/m1.jpg")
    _img(tmp_path / "media/originals/ab/m1.jpg")
    item = _item(renditions={"print": rel})
    path, error = resolve_media_path(item, tmp_path)
    assert path is None and error["code"] == "MEDIA_NOT_FOUND"


def test_media_id_mengikuti_ref_id(tmp_path):
    _img(tmp_path / "media/renditions/preview/m2.jpg")
    item = _item()
    item["ref_id"] = "m2"
    assert resolve_media_path(item, tmp_path)[0].name == "m2.jpg"


def test_batch_bisa_dibatalkan_tanpa_menunggu_semua_item(tmp_path):
    from app.export.service import ExportCancelled

    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ExportCancelled

    with pytest.raises(ExportCancelled):
        prepare_media_batch([_item()] * 100, tmp_path, max_workers=2, check_cancel=check)
    assert calls == 3
