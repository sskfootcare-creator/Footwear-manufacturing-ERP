"""Tests for Portal Catalogue Auto-Filler (template inspection, byte-preserving writer, mapper, and routes)."""

import io
import os
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import openpyxl
from openpyxl.styles import PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from fastapi import FastAPI
from fastapi.testclient import TestClient
from bson import ObjectId
import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.catalogue_template_service import inspect_catalogue_file, fill_catalogue_file
from services.catalogue_mapper_service import generate_catalogue_rows, match_allowed_value
from routes.catalogue import catalogue_router

REAL_NYKAA_XLSM = Path(
    r"C:\Users\Dell\.gemini\antigravity\brain\85a5c3c7-e426-4efd-8a8b-e6550e7e853e\.user_uploaded\media_1796827818194_793598c4.xlsm"
)


def _sample_style_and_specs():
    mat_upper_id = ObjectId()
    mat_sole_id = ObjectId()
    mat_insole_id = ObjectId()
    sample_id = ObjectId()
    style_id = ObjectId()

    materials_by_id = {
        str(mat_upper_id): {"_id": mat_upper_id, "name": "NewJut Cotton Canvas", "category": "Canvas"},
        str(mat_sole_id): {"_id": mat_sole_id, "name": "Honey TPR Sole", "category": "TPR"},
        str(mat_insole_id): {"_id": mat_insole_id, "name": "Memory Foam 4mm", "category": "Memory Foam"},
    }
    sample = {
        "_id": sample_id,
        "style_id": str(style_id),
        "upper_spec": {"material_id": str(mat_upper_id), "material_name": "Canvas"},
        "sole_spec": {"sole_material_id": str(mat_sole_id), "sole_material_name": "TPR"},
        "insole_spec": {"cushion_material_id": str(mat_insole_id)},
        "actual_sample_photo_url": "https://cdn.example.com/ssk/actual-sample.jpg",
    }
    style = {
        "_id": style_id,
        "code": "SSK-201",
        "name": "Breezy Braided",
        "category": "Sandals",
        "footwear_type": "flat",
        "mrp": 1499,
        "image_url": "https://cdn.example.com/ssk/ssk201-front.jpg",
        "image_display_url": "https://cdn.example.com/ssk/ssk201-front.jpg",
        "color_material_overrides": [{"color": "Black"}, {"color": "Beige"}],
        "bom": [
            {"component": "Upper", "material_id": str(mat_upper_id), "material_name": "Canvas"},
            {"component": "Sole", "material_id": str(mat_sole_id), "material_name": "TPR"},
        ],
    }
    sku_docs = [
        {"style_code": "SSK-201", "color": "Black", "size": "4", "sku": "SSK201-BLK-4", "ean": "8901234560011"},
        {"style_code": "SSK-201", "color": "Black", "size": "5", "sku": "SSK201-BLK-5", "ean": "8901234560012"},
    ]
    return style, sample, materials_by_id, sku_docs


def _make_synthetic_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Catalogue"
    yellow = PatternFill(start_color="FFFFFF66", end_color="FFFFFF66", fill_type="solid")
    headers = ["Vendor SKU Code", "Style Code", "Product Name", "Color", "UK Size", "Price", "Material", "Sole Material"]
    for idx, h in enumerate(headers, start=1):
        cell = ws.cell(1, idx, h)
        if idx <= 6:
            cell.fill = yellow

    dv_color = DataValidation(type="list", formula1='"Black,Beige,Brown"', allow_blank=True)
    ws.add_data_validation(dv_color)
    dv_color.add("D2:D50")

    dv_mat = DataValidation(type="list", formula1='"PU,Canvas,Faux Leather,Synthetic"', allow_blank=True)
    ws.add_data_validation(dv_mat)
    dv_mat.add("G2:G50")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.skipif(not REAL_NYKAA_XLSM.exists(), reason="Uploaded Nykaa sample xlsm not present")
def test_real_nykaa_xlsm_inspect_fill_and_preserve_structure():
    raw_bytes = REAL_NYKAA_XLSM.read_bytes()
    meta = inspect_catalogue_file(raw_bytes, "sandals__generated.xlsm")

    assert meta["file_ext"] == "xlsm"
    assert meta["portal"] == "nykaa"
    assert meta["sheet_name"] == "Sandals"
    assert meta["header_row"] == 3
    assert meta["data_start_row"] == 4
    assert len(meta["columns"]) == 56
    assert meta["mandatory_count"] >= 10
    assert meta["dropdown_count"] >= 20

    by_header = {c["header"]: c for c in meta["columns"]}
    assert by_header["Vendor SKU Code"]["is_mandatory"] is True
    assert "Women" in by_header["Gender"]["allowed_values"]
    assert "Black" in by_header["Color"]["allowed_values"]

    style, sample, mats, sku_docs = _sample_style_and_specs()
    gen = generate_catalogue_rows(
        meta,
        [{
            "style": style,
            "sample": sample,
            "materials_by_id": mats,
            "sku_docs": sku_docs,
            "colors": ["Black", "Beige"],
            "sizes": ["4", "5", "6"],
        }],
        {"brand_name": "SSK", "manufacturer_name": "SSK Footcare"},
    )
    assert gen["total_rows"] == 6
    first = gen["rows"][0]
    assert first["Vendor SKU Code"] == "SSK201-BLK-4"
    assert first["Ean Codes"] == "8901234560011"
    assert first["Style Code"] == "SSK-201"
    assert first["Gender"] == "Women"
    assert first["Color"] == "Black"
    assert first["Material"] == "Canvas"
    assert first["Sole Material"] in by_header["Sole Material"]["allowed_values"]
    assert first["EU Size"] == "37"
    assert first["Front Image"] == "https://cdn.example.com/ssk/ssk201-front.jpg"

    out_bytes = fill_catalogue_file(
        raw_bytes,
        "sandals__generated.xlsm",
        meta["sheet_name"],
        meta["data_start_row"],
        meta["columns"],
        gen["rows"],
    )

    # STRICT STRUCTURE & ENCODING ASSERTIONS
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin, zipfile.ZipFile(io.BytesIO(out_bytes), "r") as zout:
        assert zin.namelist() == zout.namelist(), "ZIP entry order or filenames changed!"
        assert "xl/vbaProject.bin" in zout.namelist()
        assert "xl/comments1.xml" in zout.namelist()
        for entry in zin.namelist():
            if entry != "xl/worksheets/sheet2.xml":
                assert zin.read(entry) == zout.read(entry), f"Untouched ZIP entry mutated: {entry}"
        sheet2_xml = zout.read("xl/worksheets/sheet2.xml")
        orig_xml = zin.read("xl/worksheets/sheet2.xml")
        # Original XML declaration & root tag preserved verbatim
        assert sheet2_xml.splitlines()[0] == orig_xml.splitlines()[0]
        assert b"<dataValidations" in sheet2_xml

    # Confirm openpyxl can load the filled xlsm and see the written rows & validations
    wb_out = openpyxl.load_workbook(io.BytesIO(out_bytes), keep_vba=True)
    ws_out = wb_out["Sandals"]
    assert ws_out["A1"].value == "Version"
    assert ws_out["B1"].value == 42
    assert ws_out["A3"].value == "Vendor SKU Code"
    assert ws_out["A4"].value == "SSK201-BLK-4"
    assert ws_out["H4"].value == "Black"
    assert ws_out["G4"].value == 1499
    assert ws_out["A9"].value == "SSK-201-BEIG-39"
    assert len(ws_out.data_validations.dataValidation) == 24


def test_csv_encoding_bom_delimiter_and_crlf_preserved():
    csv_orig = "\ufeffVendor SKU;Style Code;Color;UK Size;Price\r\n".encode("utf-8")
    assert csv_orig.startswith(b"\xef\xbb\xbf")

    meta = inspect_catalogue_file(csv_orig, "nykaa_export.csv")
    assert meta["file_ext"] == "csv"
    assert meta["csv_meta"] == {"encoding": "utf-8-sig", "delimiter": ";", "newline": "\r\n"}
    assert [c["header"] for c in meta["columns"]] == ["Vendor SKU", "Style Code", "Color", "UK Size", "Price"]

    out = fill_catalogue_file(
        csv_orig,
        "nykaa_export.csv",
        meta["sheet_name"],
        meta["data_start_row"],
        meta["columns"],
        [{"Vendor SKU": "SKU-1", "Style Code": "SSK-1", "Color": "Black", "UK Size": "UK 5", "Price": "1299"}],
        csv_meta=meta["csv_meta"],
    )
    assert out.startswith(b"\xef\xbb\xbf")
    text = out.decode("utf-8-sig")
    assert "\r\n" in text
    assert "SKU-1;SSK-1;Black;UK 5;1299\r\n" in text


def test_synthetic_xlsx_preserves_zip_and_dropdown_matching():
    raw = _make_synthetic_xlsx_bytes()
    meta = inspect_catalogue_file(raw, "myntra_sandals.xlsx")
    assert len(meta["columns"]) == 8
    assert meta["mandatory_count"] == 6
    assert match_allowed_value("TPR", ["Rubber", "PU", "EVA"]) == "Rubber"

    style, sample, mats, sku_docs = _sample_style_and_specs()
    gen = generate_catalogue_rows(
        meta,
        [{"style": style, "sample": sample, "materials_by_id": mats, "sku_docs": sku_docs, "colors": ["Black"], "sizes": ["4"]}],
    )
    out = fill_catalogue_file(raw, "myntra_sandals.xlsx", meta["sheet_name"], meta["data_start_row"], meta["columns"], gen["rows"])
    wb = openpyxl.load_workbook(io.BytesIO(out))
    ws = wb[meta["sheet_name"]]
    assert ws["A2"].value == "SSK201-BLK-4"
    assert ws["D2"].value == "Black"
    assert ws["G2"].value == "Canvas"

    # Out-of-order sizes (e.g. toggling UK 3 after 4..8) must still output sorted ascending (36, 37, 41)
    sorted_gen = generate_catalogue_rows(
        meta,
        [{"style": style, "sample": sample, "materials_by_id": mats, "sku_docs": sku_docs, "colors": ["Beige"], "sizes": ["8", "3", "4"]}],
    )
    assert [r["UK Size"] for r in sorted_gen["rows"]] == ["3", "4", "8"]
    assert [r["Vendor SKU Code"] for r in sorted_gen["rows"]] == [
        "SSK-201-BEIG-36",
        "SSK-201-BEIG-37",
        "SSK-201-BEIG-41",
    ]


def test_myntra_csv_multi_section_with_instructions_and_bottom_mastersheet():
    blank_row = "," * 69
    myntra_csv_text = "\r\n".join([
        "Instructions,,,,,,,",
        "1. Mandatory Attributes are highlighted in Yellow.,,,,,,,",
        "Sellable Unit Information,Requirement Level,Attribute Field Name,Definition,,,,",
        "Business Attributes,Mandatory,styleGroupId,Group id,,,,",
        ",Mandatory,vendorArticleNumber,Article no,,,,",
        ",Mandatory,vendorArticleName,Name,,,,",
        ",Mandatory,Prominent Colour,Colour,,,,",
        ",Optional,FashionType,Fashion type,,,,",
        "Version : 13" + "," * 69,
        "Business (Info)" + "," * 33 + "Discoverability" + "," * 36,
        "styleId,styleGroupId,vendorSkuCode,vendorArticleNumber,vendorArticleName,"
        "Manufacturer Name and Address with Pincode,Packer Name and Address with Pincode,"
        "Importer Name and Address with Pincode,Country Of Origin,Country Of Origin2,"
        "Country Of Origin3,Country Of Origin4,Country Of Origin5,Brand Size,EURO Size,"
        "Kids Age-Group,UK Size,US Size,Brand Colour (Remarks),GTIN,HSN,SKUCode,MRP,ISP,"
        "AgeGroup,Prominent Colour,Second Prominent Colour,Third Prominent Colour,FashionType,"
        "Usage,Year,season,AI Label,List View Name,Product Details,styleNote,"
        "materialCareDescription,sizeAndFitDescription,productDisplayName,tags,addedDate,"
        "Color Variant GroupId,Occasion,Type,Material,Fastening and Back Detail,Toe Shape,"
        "Ankle Height,Sole Material,Pattern,Ornamentation,Warranty,Sustainable,Character,"
        "Net Quantity Unit,Main Trend,Personalization,BIS Expiry Date,BIS Certificate Image URL,"
        "BIS Certificate Number,Net Quantity,To Fit Foot Length ( cm ),To Fit Foot Width ( cm ),"
        "Front Image,Side Image,Back Image,Detail Angle,Look Shot Image,Additional Image 1,Additional Image 2",
        blank_row,
        blank_row,
        blank_row,
        blank_row,
        blank_row,
        ",CountryOfOrigin,,sizeeuro_sizeflats,,sizeuk_sizeflats,,AgeGroup,,Colour,,FashionType,,AttributesValueId479,,AttributesValueId480,,AttributesValueId810",
        ",India,,37,,4,,Adults-Women,,Black,,Fashion,,Open Toe Flats,,Canvas,,TPR",
        ",China,,38,,5,,Adults-Men,,Beige,,Core,,Mules,,Leather,,Rubber",
    ]) + "\r\n"

    raw_bytes = myntra_csv_text.encode("utf-8")
    meta = inspect_catalogue_file(raw_bytes, "flats_myntra_template.csv")

    assert meta["portal"] == "myntra"
    assert meta["header_row"] == 11
    assert meta["data_start_row"] == 12
    assert len(meta["columns"]) == 70
    by_hdr = {c["header"]: c for c in meta["columns"]}
    assert by_hdr["styleGroupId"]["is_mandatory"] is True
    assert by_hdr["FashionType"]["is_mandatory"] is False
    assert "India" in by_hdr["Country Of Origin"]["allowed_values"]
    assert "Adults-Women" in by_hdr["AgeGroup"]["allowed_values"]
    assert "Open Toe Flats" in by_hdr["Type"]["allowed_values"]
    assert "TPR" in by_hdr["Sole Material"]["allowed_values"]

    style, sample, mats, sku_docs = _sample_style_and_specs()
    gen = generate_catalogue_rows(
        meta,
        [{
            "style": style,
            "sample": sample,
            "materials_by_id": mats,
            "sku_docs": sku_docs,
            "colors": ["Black", "Beige"],
            "sizes": ["4", "5"],
        }],
        {"brand_name": "SSK", "manufacturer_name": "SSK Footcare", "manufacturer_address": "Delhi 110001"},
    )
    assert gen["total_rows"] == 4
    r0 = gen["rows"][0]
    assert r0["styleId"] == ""
    assert r0["styleGroupId"] == "1"
    assert r0["vendorSkuCode"] == "SSK201-BLK-4"
    assert gen["rows"][2]["vendorSkuCode"] == "SSK-201-BEIG-37"
    assert r0["vendorArticleNumber"] == "SSK-201-BLAC"
    assert r0["GTIN"] == "8901234560011"
    assert r0["MRP"] == "1499"
    assert r0["ISP"] == "1499"
    assert r0["AgeGroup"] == "Adults-Women"
    assert r0["Prominent Colour"] == "Black"
    assert r0["EURO Size"] == "37"
    assert r0["UK Size"] == "4"
    assert r0["Material"] == "Canvas"
    assert r0["Sole Material"] == "TPR"

    out_bytes = fill_catalogue_file(
        raw_bytes,
        "flats_myntra_template.csv",
        meta["sheet_name"],
        meta["data_start_row"],
        meta["columns"],
        gen["rows"],
        csv_meta=meta["csv_meta"],
    )
    out_lines = out_bytes.decode("utf-8").splitlines()
    # Original instructions & Version & header lines untouched verbatim
    assert out_lines[:11] == myntra_csv_text.splitlines()[:11]
    # 4 filled rows inserted in slots 11..14, blank slot 15 remains blank, bottom mastersheet preserved verbatim!
    assert "SSK201-BLK-4" in out_lines[11]
    assert out_lines[15] == blank_row
    assert out_lines[16:] == myntra_csv_text.splitlines()[16:]


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *_args, **_kwargs):
        return self

    async def to_list(self, _limit=None):
        return list(self._docs)


class _FakeCol:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def _matches(self, doc, filt):
        if not filt:
            return True
        for k, v in filt.items():
            if k == "$or":
                if not any(self._matches(doc, sub) for sub in v):
                    return False
                continue
            dv = doc.get(k)
            if isinstance(v, dict) and "$in" in v:
                if dv not in v["$in"]:
                    return False
            elif dv != v:
                return False
        return True

    def find(self, filt=None):
        return _FakeCursor([d for d in self.docs if self._matches(d, filt)])

    async def find_one(self, filt=None):
        for d in self.docs:
            if self._matches(d, filt):
                return dict(d)
        return None

    async def insert_one(self, doc):
        d = dict(doc)
        if "_id" not in d:
            d["_id"] = ObjectId()
        self.docs.append(d)
        res = MagicMock()
        res.inserted_id = d["_id"]
        return res

    async def update_one(self, filt, upd, upsert=False):
        target = None
        for d in self.docs:
            if self._matches(d, filt):
                target = d
                break
        if target is None and upsert:
            target = dict(filt)
            self.docs.append(target)
        if target is not None and "$set" in upd:
            target.update(upd["$set"])

    async def delete_one(self, filt):
        self.docs = [d for d in self.docs if not self._matches(d, filt)]


def test_catalogue_routes_end_to_end(tmp_path, monkeypatch):
    style, sample, mats, sku_docs = _sample_style_and_specs()

    class _FakeDB:
        catalogue_templates = _FakeCol()
        catalogue_defaults = _FakeCol()
        styles = _FakeCol([style])
        samples = _FakeCol([sample])
        materials = _FakeCol(list(mats.values()))
        sku_map = _FakeCol(sku_docs)

    import routes.catalogue as cat_routes
    monkeypatch.setattr(cat_routes, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(cat_routes, "_get_db", lambda: _FakeDB)

    async def _fake_user(_req):
        return {"email": "admin@sskfootcare.com", "role": "admin", "modules": ["online", "production"]}

    monkeypatch.setattr(cat_routes, "_get_user", _fake_user)

    app = FastAPI()
    app.include_router(catalogue_router)
    client = TestClient(app)

    raw = REAL_NYKAA_XLSM.read_bytes() if REAL_NYKAA_XLSM.exists() else _make_synthetic_xlsx_bytes()
    fname = "sandals__generated.xlsm" if REAL_NYKAA_XLSM.exists() else "myntra_sandals.xlsx"

    res_ins = client.post(
        "/api/catalogue/inspect",
        files={"file": (fname, raw, "application/octet-stream")},
    )
    assert res_ins.status_code == 200, res_ins.text
    tpl = res_ins.json()
    tid = tpl["id"]

    res_list = client.get("/api/catalogue/templates")
    assert res_list.status_code == 200
    assert len(res_list.json()["templates"]) == 1

    res_def = client.put("/api/catalogue/defaults", json={"brand_name": "SSK FOOTCARE"})
    assert res_def.status_code == 200
    assert res_def.json()["defaults"]["brand_name"] == "SSK FOOTCARE"

    res_prev = client.post(
        "/api/catalogue/generate-preview",
        json={
            "template_id": tid,
            "styles": [{"style_id": str(style["_id"]), "colors": ["Black"], "sizes": ["4", "5"]}],
        },
    )
    assert res_prev.status_code == 200, res_prev.text
    prev = res_prev.json()
    assert prev["total_rows"] == 2
    assert prev["rows"][0]["Brand Name"] == "SSK FOOTCARE" if "Brand Name" in prev["rows"][0] else True

    res_exp = client.post(
        "/api/catalogue/export",
        json={"template_id": tid, "rows": prev["rows"]},
    )
    assert res_exp.status_code == 200
    assert len(res_exp.content) > 1000
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(io.BytesIO(res_exp.content), "r") as zout:
        assert zin.namelist() == zout.namelist()
