"""Portal Catalogue Auto-Filler Routes.

Uploads marketplace catalogue templates (.xlsm / .xlsx / .csv), stores the untouched
original bytes on disk so every macro, encoding, XML structure, comment, style, and
hidden mastersheet stays 100% intact, maps Style Master + Sample Specs + SKU Map +
Company Defaults into matrix rows, and exports filled templates byte-preservingly.
"""

import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from services.catalogue_mapper_service import (
    DEFAULT_COMPANY_CATALOGUE_DEFAULTS,
    enrich_rows_with_gemini,
    generate_catalogue_rows,
)
from services.catalogue_template_service import (
    fill_catalogue_file,
    inspect_catalogue_file,
)
from services.upload_validator import sanitize_filename

log = logging.getLogger("catalogue_routes")

catalogue_router = APIRouter(prefix="/api/catalogue", tags=["Portal Catalogue Generator"])

UPLOAD_ROOT = Path(__file__).resolve().parent.parent / "uploads" / "catalogue_templates"
MAX_TEMPLATE_BYTES = 25 * 1024 * 1024  # 25 MB

_ALLOWED_ROLES = {"admin", "manager", "production", "sales"}
_ALLOWED_MODULES = {"online", "production", "orders_sales"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_db():
    import server
    return getattr(server, "db", None)


async def _get_user(request: Request) -> Dict[str, Any]:
    if request is not None:
        user = getattr(request.state, "user", None)
        if user:
            return user
    import server
    if getattr(server, "get_current_user", None) is not None:
        return await server.get_current_user(request)
    from auth import get_current_user_factory
    fn = await get_current_user_factory(_get_db())
    return await fn(request)


async def _require_catalogue_user(request: Request) -> Dict[str, Any]:
    user = await _get_user(request)
    role = str(user.get("role") or "").lower()
    modules = set(user.get("modules") or [])
    if role == "admin" or role in _ALLOWED_ROLES or bool(modules & _ALLOWED_MODULES):
        return user
    raise HTTPException(403, "Insufficient permissions to access Portal Catalogue Generator")


def _serialize_template(doc: Dict[str, Any], include_columns: bool = True) -> Dict[str, Any]:
    d = dict(doc)
    if "_id" in d:
        d["id"] = str(d.pop("_id"))
    d.pop("file_path", None)
    if not include_columns and "columns" in d:
        d["column_count"] = len(d["columns"] or [])
        d.pop("columns", None)
    return d


def _oid(val: str) -> ObjectId:
    try:
        return ObjectId(str(val))
    except Exception:
        raise HTTPException(400, f"Invalid ID format: '{val}'")


class StyleSelectionIn(BaseModel):
    style_id: str
    colors: List[str] = Field(default_factory=list)
    sizes: List[str] = Field(default_factory=lambda: ["3", "4", "5", "6", "7", "8"])
    mrp_override: Optional[str] = None


class GeneratePreviewIn(BaseModel):
    template_id: str
    styles: List[StyleSelectionIn]
    company_defaults: Optional[Dict[str, Any]] = None
    use_ai: bool = False


class ExportCatalogueIn(BaseModel):
    template_id: str
    rows: List[Dict[str, Any]]
    filename_prefix: Optional[str] = None


@catalogue_router.post("/inspect")
async def inspect_and_save_template(
    request: Request,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
):
    """Upload a portal catalogue file (.xlsm/.xlsx/.csv), inspect columns & save untouched."""
    user = await _require_catalogue_user(request)
    raw_filename = sanitize_filename(file.filename or "catalogue_template.xlsx")
    ext = (raw_filename.rsplit(".", 1)[-1] if "." in raw_filename else "").lower()
    if ext not in ("xlsm", "xlsx", "csv"):
        raise HTTPException(400, "Only .xlsm, .xlsx, or .csv catalogue templates are supported.")

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(400, "Uploaded file is empty.")
    if len(file_bytes) > MAX_TEMPLATE_BYTES:
        raise HTTPException(413, "Uploaded template exceeds 25 MB limit.")

    try:
        meta = inspect_catalogue_file(file_bytes, raw_filename)
    except ValueError as ve:
        raise HTTPException(400, str(ve))
    except Exception as exc:
        log.exception("Failed inspecting catalogue template")
        raise HTTPException(400, f"Could not inspect catalogue file: {exc}")

    UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
    disk_token = uuid.uuid4().hex[:12]
    safe_disk_name = f"{disk_token}_{raw_filename}"
    disk_path = UPLOAD_ROOT / safe_disk_name
    disk_path.write_bytes(file_bytes)

    display_name = (name or "").strip() or f"{meta['portal'].title()} — {meta['sheet_name']} ({raw_filename})"
    doc = {
        "name": display_name,
        "filename": raw_filename,
        "file_ext": meta["file_ext"],
        "portal": meta["portal"],
        "sheet_name": meta["sheet_name"],
        "sheet_names": meta["sheet_names"],
        "header_row": meta["header_row"],
        "section_row": meta["section_row"],
        "data_start_row": meta["data_start_row"],
        "columns": meta["columns"],
        "mandatory_count": meta["mandatory_count"],
        "dropdown_count": meta["dropdown_count"],
        "csv_meta": meta.get("csv_meta"),
        "template_hash": meta["template_hash"],
        "file_path": str(disk_path),
        "file_size_bytes": len(file_bytes),
        "created_at": _now_iso(),
        "created_by": user.get("email") or user.get("name") or "user",
    }

    db = _get_db()
    res = await db.catalogue_templates.insert_one(doc)
    doc["_id"] = res.inserted_id
    return _serialize_template(doc, include_columns=True)


@catalogue_router.get("/templates")
async def list_templates(request: Request):
    """List saved portal catalogue templates."""
    await _require_catalogue_user(request)
    db = _get_db()
    docs = await db.catalogue_templates.find({}).sort("created_at", -1).to_list(100)
    return {"templates": [_serialize_template(d, include_columns=True) for d in docs]}


@catalogue_router.get("/templates/{template_id}")
async def get_template(template_id: str, request: Request):
    """Fetch full metadata & columns for a saved template."""
    await _require_catalogue_user(request)
    db = _get_db()
    doc = await db.catalogue_templates.find_one({"_id": _oid(template_id)})
    if not doc:
        raise HTTPException(404, "Catalogue template not found.")
    return _serialize_template(doc, include_columns=True)


@catalogue_router.delete("/templates/{template_id}")
async def delete_template(template_id: str, request: Request):
    """Delete a saved portal catalogue template and its untouched source file."""
    await _require_catalogue_user(request)
    db = _get_db()
    doc = await db.catalogue_templates.find_one({"_id": _oid(template_id)})
    if not doc:
        raise HTTPException(404, "Catalogue template not found.")
    fpath = doc.get("file_path")
    if fpath and os.path.exists(fpath):
        try:
            os.remove(fpath)
        except Exception as e:
            log.warning(f"Could not delete template disk file {fpath}: {e}")
    await db.catalogue_templates.delete_one({"_id": doc["_id"]})
    return {"deleted": True, "id": template_id}


@catalogue_router.get("/defaults")
async def get_catalogue_defaults(request: Request):
    """Return company-wide catalogue defaults merged with ERP factory presets."""
    await _require_catalogue_user(request)
    db = _get_db()
    doc = await db.catalogue_defaults.find_one({"_id": "company_defaults"})
    saved = {k: v for k, v in (doc or {}).items() if k != "_id"}
    merged = {**DEFAULT_COMPANY_CATALOGUE_DEFAULTS, **saved}
    return {"defaults": merged, "presets": DEFAULT_COMPANY_CATALOGUE_DEFAULTS}


@catalogue_router.put("/defaults")
async def save_catalogue_defaults(payload: Dict[str, Any], request: Request):
    """Persist company-wide catalogue defaults (Brand, Manufacturer, HSN, BIS, Dispatch days, etc.)."""
    user = await _require_catalogue_user(request)
    db = _get_db()
    clean = {k: v for k, v in (payload or {}).items() if k not in ("_id", "id")}
    clean["updated_at"] = _now_iso()
    clean["updated_by"] = user.get("email") or user.get("name") or "user"
    await db.catalogue_defaults.update_one(
        {"_id": "company_defaults"},
        {"$set": clean},
        upsert=True,
    )
    doc = await db.catalogue_defaults.find_one({"_id": "company_defaults"})
    saved = {k: v for k, v in (doc or {}).items() if k != "_id"}
    return {"defaults": {**DEFAULT_COMPANY_CATALOGUE_DEFAULTS, **saved}}


@catalogue_router.post("/generate-preview")
async def generate_preview(body: GeneratePreviewIn, request: Request):
    """Map selected Style Master styles (+ colors & sizes) into the template's columns."""
    await _require_catalogue_user(request)
    if not body.styles:
        raise HTTPException(400, "Select at least one style to generate catalogue rows.")

    db = _get_db()
    tpl = await db.catalogue_templates.find_one({"_id": _oid(body.template_id)})
    if not tpl:
        raise HTTPException(404, "Catalogue template not found.")

    # Load company defaults
    def_doc = await db.catalogue_defaults.find_one({"_id": "company_defaults"})
    company_defaults = {
        **DEFAULT_COMPANY_CATALOGUE_DEFAULTS,
        **{k: v for k, v in (def_doc or {}).items() if k != "_id"},
        **(body.company_defaults or {}),
    }

    # Gather all requested styles
    style_oids = [_oid(s.style_id) for s in body.styles]
    style_docs = await db.styles.find({"_id": {"$in": style_oids}}).to_list(None)
    style_map = {str(s["_id"]): s for s in style_docs}
    if not style_map:
        raise HTTPException(404, "None of the selected styles were found.")

    # Gather linked samples (by style_id or sample_id or code)
    sample_ids = []
    style_codes = []
    for s in style_docs:
        if s.get("sample_id"):
            try:
                sample_ids.append(ObjectId(str(s["sample_id"])))
            except Exception:
                pass
        if s.get("code"):
            style_codes.append(str(s["code"]))

    sample_query_or = [{"style_id": {"$in": [str(s["_id"]) for s in style_docs]}}]
    if sample_ids:
        sample_query_or.append({"_id": {"$in": sample_ids}})
    sample_docs = await db.samples.find({"$or": sample_query_or}).to_list(None)
    samples_by_id = {str(sm["_id"]): sm for sm in sample_docs}
    samples_by_style_id = {str(sm.get("style_id")): sm for sm in sample_docs if sm.get("style_id")}

    # Collect all referenced material IDs across styles & samples
    mat_oids = []
    for s in style_docs:
        for b in s.get("bom") or []:
            mid = isinstance(b, dict) and b.get("material_id")
            if mid and len(str(mid)) == 24:
                try:
                    mat_oids.append(ObjectId(str(mid)))
                except Exception:
                    pass
    for sm in sample_docs:
        for spec_key in ("upper_spec", "sole_spec", "insole_spec"):
            spec = sm.get(spec_key) or {}
            if isinstance(spec, dict):
                for mk in ("material_id", "sandwich_layer1_id", "sole_material_id", "cushion_material_id", "socks_material_id", "insole_board_material_id"):
                    mid = spec.get(mk)
                    if mid and len(str(mid)) == 24:
                        try:
                            mat_oids.append(ObjectId(str(mid)))
                        except Exception:
                            pass

    materials_by_id: Dict[str, Dict[str, Any]] = {}
    if mat_oids:
        mat_docs = await db.materials.find({"_id": {"$in": list(set(mat_oids))}}).to_list(None)
        materials_by_id = {str(m["_id"]): m for m in mat_docs}

    # Fetch SKU mappings matching requested style codes or style IDs
    sku_docs_all: List[Dict[str, Any]] = []
    if style_codes:
        sku_docs_all = await db.sku_map.find({"style_code": {"$in": style_codes}}).to_list(None)
    skus_by_style_code: Dict[str, List[Dict[str, Any]]] = {}
    for sd in sku_docs_all:
        sc = str(sd.get("style_code") or "").strip()
        if sc:
            skus_by_style_code.setdefault(sc, []).append(sd)

    styles_payload: List[Dict[str, Any]] = []
    for sel in body.styles:
        sdoc = style_map.get(sel.style_id)
        if not sdoc:
            continue
        linked_sample = (
            samples_by_id.get(str(sdoc.get("sample_id") or ""))
            or samples_by_style_id.get(str(sdoc["_id"]))
        )
        # Discover default colors from style BOM overrides or color master if none selected
        colors = [c.strip() for c in sel.colors if c.strip()]
        if not colors:
            override_colors = [
                str(o.get("color")).strip()
                for o in (sdoc.get("color_material_overrides") or [])
                if isinstance(o, dict) and o.get("color")
            ]
            colors = list(dict.fromkeys(override_colors)) or ["Black"]

        styles_payload.append({
            "style": sdoc,
            "sample": linked_sample,
            "materials_by_id": materials_by_id,
            "sku_docs": skus_by_style_code.get(str(sdoc.get("code") or "").strip(), []),
            "colors": colors,
            "sizes": sel.sizes or ["4", "5", "6", "7", "8"],
            "mrp_override": sel.mrp_override,
        })

    result = generate_catalogue_rows(tpl, styles_payload, company_defaults)

    ai_status = {"applied": False}
    if body.use_ai and result["rows"]:
        ai_res = await enrich_rows_with_gemini(
            tpl.get("columns") or [],
            result["rows"],
            styles_payload,
            tpl.get("portal") or "other",
        )
        result["rows"] = ai_res["rows"]
        ai_status = {k: v for k, v in ai_res.items() if k != "rows"}
        # Recompute missing mandatory count after AI fill
        missing_cnt = 0
        for r in result["rows"]:
            for mh in result["mandatory_columns"]:
                if not str(r.get(mh) or "").strip():
                    missing_cnt += 1
        result["missing_mandatory_cells"] = missing_cnt

    return {
        "template_id": body.template_id,
        "portal": tpl.get("portal"),
        "sheet_name": tpl.get("sheet_name"),
        "filename": tpl.get("filename"),
        "file_ext": tpl.get("file_ext"),
        "columns": tpl.get("columns") or [],
        "ai_status": ai_status,
        **result,
    }


@catalogue_router.post("/export")
async def export_filled_catalogue(body: ExportCatalogueIn, request: Request):
    """Write filled rows into the untouched original template and stream for download."""
    await _require_catalogue_user(request)
    if not body.rows:
        raise HTTPException(400, "No rows to export.")

    db = _get_db()
    tpl = await db.catalogue_templates.find_one({"_id": _oid(body.template_id)})
    if not tpl:
        raise HTTPException(404, "Catalogue template not found.")

    fpath = tpl.get("file_path")
    if not fpath or not os.path.exists(fpath):
        raise HTTPException(404, "Original uploaded template file is missing from storage. Please re-upload it.")

    template_bytes = Path(fpath).read_bytes()
    orig_filename = tpl.get("filename") or f"catalogue.{tpl.get('file_ext', 'xlsx')}"
    ext = (tpl.get("file_ext") or "xlsx").lower()

    out_bytes = fill_catalogue_file(
        template_bytes=template_bytes,
        filename=orig_filename,
        sheet_name=tpl.get("sheet_name") or "Sheet1",
        data_start_row=int(tpl.get("data_start_row") or 2),
        columns=tpl.get("columns") or [],
        rows=body.rows,
        csv_meta=tpl.get("csv_meta"),
    )

    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", (body.filename_prefix or orig_filename.rsplit(".", 1)[0]).strip())
    out_filename = f"{stem}_filled.{ext}"

    media_types = {
        "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "csv": "text/csv",
    }
    media_type = media_types.get(ext, "application/octet-stream")

    return StreamingResponse(
        iter([out_bytes]),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{out_filename}"'},
    )
