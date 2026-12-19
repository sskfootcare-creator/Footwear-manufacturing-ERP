"""B2B Purchase Orders, Production Jobs & Stages, Defect Tracking, and Production Card Routes."""

import io
import os
import re
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Literal, Dict, Any
from collections import defaultdict
from io import BytesIO

from fastapi import APIRouter, HTTPException, Request, Depends, UploadFile, File, Query
from fastapi.responses import StreamingResponse
from bson import ObjectId
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument

from auth import get_current_user_factory, require_roles
from models.orders import (
    POIn, POLineItem, ProductionStageUpdate, PRODUCTION_STAGES,
    ArchiveJobsRequest, ComponentStageUpdate, OutsideLabourWork,
    SubTaskAssignment, ComponentBulkAssign, POExtensionResponseIn,
)
from models.materials import QuantityUpdate
from models.components import ComponentUpdate
from services.component_spec_service import (
    derive_component_specs,
    init_component_tracks,
    check_merge_gates,
    MERGE_GATES,
)
from models.workers import AssignmentUpdate, BulkAssign
from models.vendors import GRNIn, GRNLineItem, DefectIn, PaymentIn
from models.clients import extract_state_code, INDIAN_STATES_MAP
from rate_limiter import upload_rate_limiter, pdf_rate_limiter
from po_extractor import extract_po_from_pdf, extract_po_from_xlsx
from pdf_card import build_production_card, build_production_card_dual_a4

log = logging.getLogger("pos_routes")

pos_router = APIRouter(prefix="/api", tags=["Purchase Orders & Production"])


def get_db():
    import server
    return server.db


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def oid(v) -> ObjectId:
    try:
        return ObjectId(v)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid id")


def stringify(doc: dict) -> dict:
    if doc is None:
        return doc
    doc = dict(doc)
    if "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    for key, value in doc.items():
        if isinstance(value, ObjectId):
            doc[key] = str(value)
        elif isinstance(value, dict):
            doc[key] = stringify(value)
        elif isinstance(value, list):
            doc[key] = [stringify(item) if isinstance(item, dict) else (str(item) if isinstance(item, ObjectId) else item) for item in value]
    return doc


async def _get_user(request: Request):
    if request is None:
        return {"id": "system", "email": "system@sskfootcare.com", "role": "admin", "roles": ["admin"]}
    user = getattr(request.state, "user", None)
    if user:
        return user
    import server
    if getattr(server, "get_current_user", None) is not None:
        return await server.get_current_user(request)
    from auth import get_current_user_factory
    fn = await get_current_user_factory(get_db())
    return await fn(request)


async def _log_activity(action: str, category: str, details: str, email: str, db=None):
    db = db if db is not None else get_db()
    try:
        await db.audit_logs.insert_one({
            "action": action,
            "category": category,
            "details": details,
            "by": email,
            "created_at": now_iso(),
        })
    except Exception as e:
        log.warning(f"Failed to write audit log: {e}")

async def _get_stage_durations(db=None) -> Dict[str, float]:
    defaults = {"procurement": 24.0, "cutting": 48.0, "stitching": 48.0, "assembly": 48.0, "finishing": 24.0, "packaging": 24.0, "dispatch": 24.0}
    if db is None:
        import server
        db = getattr(server, "db", None)
    if db is None or not hasattr(db, "settings"):
        return defaults
    try:
        doc = await db.settings.find_one({"_id": "stage_durations"})
        if isinstance(doc, dict) and doc.get("durations"):
            return {**defaults, **doc["durations"]}
    except Exception:
        pass
    return defaults


def _compute_deadline(entered_iso: str, duration_hours: float) -> str:
    import server
    if hasattr(server, "_compute_deadline"):
        return server._compute_deadline(entered_iso, duration_hours)
    try:
        t = datetime.fromisoformat(entered_iso)
        return (t + timedelta(hours=duration_hours)).isoformat()
    except Exception:
        return ""


def _overdue_hours(deadline_iso: Optional[str]) -> float:
    import server
    if hasattr(server, "_overdue_hours"):
        return server._overdue_hours(deadline_iso)
    if not deadline_iso:
        return 0.0
    try:
        dl = datetime.fromisoformat(deadline_iso)
        now = datetime.now(timezone.utc)
        hrs = (now - dl).total_seconds() / 3600.0
        return round(hrs, 1) if hrs > 0 else 0.0
    except Exception:
        return 0.0


async def next_grn_no(db=None) -> str:
    db = db if db is not None else get_db()
    c = await db.counters.find_one_and_update(
        {"_id": "grn_no"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    seq = c["seq"] if c else 1
    return f"GRN-{seq:05d}"


async def next_payment_no(db=None) -> str:
    db = db if db is not None else get_db()
    c = await db.counters.find_one_and_update(
        {"_id": "payment_no"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    seq = c["seq"] if c else 1
    return f"PAY-{seq:05d}"


# ── Costing & Profitability Helpers ──────────────────────────────────────────

async def compute_style_costing_async(style: dict, db=None, color: Optional[str] = None) -> dict:
    db = db if db is not None else get_db()
    import server
    if hasattr(server, "compute_style_costing_async"):
        return await server.compute_style_costing_async(style, db, color=color)
    if hasattr(server, "compute_style_costing_from_jobs"):
        try:
            style_id = str(style.get("_id", style.get("id", "")))
            style_code = style.get("code", "")
            if not style_id and not style_code:
                return server.compute_style_costing_from_jobs(style, [], color=color)
            qc = []
            if style_id:
                qc.append({"style_id": style_id})
            if style_code:
                qc.append({"style_code": style_code})
            fetched_jobs = await db.production_jobs.find(
                {"$or": qc} if len(qc) > 1 else qc[0]
            ).to_list(500)
            return server.compute_style_costing_from_jobs(style, fetched_jobs, color=color)
        except Exception:
            return server.compute_style_costing_from_jobs(style, [], color=color)
    return {}


async def compute_po_profitability(po_line: dict, style_obj: dict, db=None) -> dict:
    db = db if db is not None else get_db()
    po_color = po_line.get("color")
    c = await compute_style_costing_async(style_obj, db, color=po_color)
    bom_cost = float(c.get("materials_cost", 0))
    overhead = float(c.get("overhead_cost", 0))
    packing = float(c.get("packing_cost", 0) or style_obj.get("packing_cost", 0) or 0)
    labor_cost = float(c.get("labor_cost", 0))
    labor_source = c.get("labor_source", "estimated")
    outside_cost = float(c.get("outside_cost", 0))
    outside_source = c.get("outside_source", "estimated")

    unit_price = float(po_line.get("unit_price", 0))
    total_cost = round(bom_cost + labor_cost + outside_cost + packing, 2)
    profit = round(unit_price - total_cost, 2) if unit_price > 0 else None
    profit_pct = round(profit / unit_price * 100, 1) if (profit is not None and unit_price > 0) else None

    return {
        "style_code": style_obj.get("code", "") or po_line.get("style_code", ""),
        "unit_price": round(unit_price, 2),
        "bom_cost": round(bom_cost, 2),
        "labor_cost": round(labor_cost, 2),
        "labor_source": labor_source,
        "is_estimated": labor_source == "estimated",
        "assigned_roles": c.get("assigned_roles") or [],
        "outside_cost": round(outside_cost, 2),
        "outside_source": outside_source,
        "is_outside_estimated": outside_source == "estimated",
        "overhead_cost": round(overhead, 2),
        "packing_cost": round(packing, 2),
        "total_cost": total_cost,
        "profit": profit,
        "profit_pct": profit_pct,
    }


def _format_po_line_profitability(po_line: dict, style_obj: dict, costing: dict) -> dict:
    bom_cost = float(costing.get("materials_cost", 0))
    overhead = float(costing.get("overhead_cost", 0))
    packing = float(costing.get("packing_cost", 0) or style_obj.get("packing_cost", 0) or 0)
    labor_cost = float(costing.get("labor_cost", 0))
    labor_source = costing.get("labor_source", "estimated")
    outside_cost = float(costing.get("outside_cost", 0))
    outside_source = costing.get("outside_source", "estimated")

    unit_price = float(po_line.get("unit_price", 0))
    total_cost = round(bom_cost + labor_cost + outside_cost + packing, 2)
    profit = round(unit_price - total_cost, 2) if unit_price > 0 else None
    profit_pct = round(profit / unit_price * 100, 1) if (profit is not None and unit_price > 0) else None

    return {
        "style_code": style_obj.get("code", "") or po_line.get("style_code", ""),
        "unit_price": round(unit_price, 2),
        "bom_cost": round(bom_cost, 2),
        "labor_cost": round(labor_cost, 2),
        "labor_source": labor_source,
        "is_estimated": labor_source == "estimated",
        "assigned_roles": costing.get("assigned_roles") or [],
        "outside_cost": round(outside_cost, 2),
        "outside_source": outside_source,
        "is_outside_estimated": outside_source == "estimated",
        "overhead_cost": round(overhead, 2),
        "packing_cost": round(packing, 2),
        "total_cost": total_cost,
        "profit": profit,
        "profit_pct": profit_pct,
    }


async def _attach_po_profitability(po_docs: list, db=None):
    db = db if db is not None else get_db()
    codes = set()
    ids = set()
    for d in po_docs:
        d_items = d.get("line_items") or d.get("items") or []
        for item in d_items:
            if item.get("style_code"):
                codes.add(item["style_code"].strip())
            if item.get("style_id"):
                try:
                    ids.add(oid(item["style_id"]))
                except Exception:
                    pass

    query_or = []
    if codes:
        query_or.append({"code": {"$in": list(codes)}})
    if ids:
        query_or.append({"_id": {"$in": list(ids)}})

    styles_map = {}
    unique_styles = []
    seen_style_keys = set()
    if query_or:
        styles = await db.styles.find({"$or": query_or} if len(query_or) > 1 else query_or[0]).to_list(10000)
        for s in styles:
            s_code = s.get("code", "")
            s_id = str(s.get("_id", ""))
            if s_code:
                styles_map[s_code] = s
            if s_id:
                styles_map[s_id] = s
            st_key = s_id or s_code
            if st_key and st_key not in seen_style_keys:
                seen_style_keys.add(st_key)
                unique_styles.append(s)

    # 1. Collect all style_ids and style_codes present across styles_map
    style_ids = [str(s.get("_id") or s.get("id")) for s in unique_styles if (s.get("_id") or s.get("id"))]
    style_codes = [s.get("code") for s in unique_styles if s.get("code")]

    jobs_by_style_id = defaultdict(list)
    jobs_by_style_code = defaultdict(list)
    po_jobs_by_poid = defaultdict(list)
    po_jobs_by_ponum = defaultdict(list)

    combined_job_or = []
    if style_ids:
        combined_job_or.append({"style_id": {"$in": style_ids}})
    if style_codes:
        combined_job_or.append({"style_code": {"$in": style_codes}})

    for d in po_docs:
        d_id = str(d.get("_id") or d.get("id") or "")
        d_num = str(d.get("po_number") or "")
        if d_id:
            combined_job_or.append({"po_id": d_id})
            if ObjectId.is_valid(d_id):
                try:
                    combined_job_or.append({"po_id": oid(d_id)})
                except Exception:
                    pass
        if d_num:
            combined_job_or.append({"po_number": d_num})

    if combined_job_or and hasattr(db, "production_jobs"):
        try:
            job_query = {"$or": combined_job_or} if len(combined_job_or) > 1 else combined_job_or[0]
            all_jobs = await db.production_jobs.find(job_query).to_list(50000)

            for job in all_jobs:
                jid = job.get("style_id")
                if jid:
                    jobs_by_style_id[str(jid)].append(job)
                jcode = job.get("style_code")
                if jcode:
                    jobs_by_style_code[jcode].append(job)
                p_id_val = str(job.get("po_id") or "")
                p_num_val = str(job.get("po_number") or "")
                if p_id_val:
                    po_jobs_by_poid[p_id_val].append(job)
                if p_num_val:
                    po_jobs_by_ponum[p_num_val].append(job)
        except Exception as e:
            log.warning(f"Error fetching production jobs in _attach_po_profitability: {e}")

    # Precompute costing per unique style
    from routes.styles import compute_style_costing_from_jobs
    costing_cache = {}
    for s in unique_styles:
        sid = str(s.get("_id") or s.get("id") or "")
        scode = s.get("code", "")
        matched_jobs = []
        seen_job_ids = set()
        for job in jobs_by_style_id.get(sid, []):
            job_id_key = str(job.get("_id", id(job)))
            if job_id_key not in seen_job_ids:
                seen_job_ids.add(job_id_key)
                matched_jobs.append(job)
        for job in jobs_by_style_code.get(scode, []):
            job_id_key = str(job.get("_id", id(job)))
            if job_id_key not in seen_job_ids:
                seen_job_ids.add(job_id_key)
                matched_jobs.append(job)

        c = compute_style_costing_from_jobs(s, matched_jobs)
        if sid:
            costing_cache[sid] = c
        if scode:
            costing_cache[scode] = c

    for d in po_docs:
        d_id_str = str(d.get("_id") or d.get("id") or "")
        d_num_str = str(d.get("po_number") or "")
        d_jobs_raw = po_jobs_by_poid.get(d_id_str, []) + po_jobs_by_ponum.get(d_num_str, [])
        seen_dj_ids = set()
        d_specific_jobs = []
        for j in d_jobs_raw:
            jid_k = str(j.get("_id", id(j)))
            if jid_k not in seen_dj_ids:
                seen_dj_ids.add(jid_k)
                d_specific_jobs.append(j)

        po_assigned_roles = {}
        for j in d_specific_jobs:
            asgns = j.get("assignments") or {}
            if isinstance(asgns, dict):
                for r_k, r_v in asgns.items():
                    if isinstance(r_v, dict) and r_v.get("worker_id") and r_k not in po_assigned_roles:
                        po_assigned_roles[r_k] = {
                            "role": r_k,
                            "worker_id": str(r_v.get("worker_id")),
                            "worker_name": r_v.get("worker_name", ""),
                            "rate_per_pair": float(r_v.get("rate_per_pair") or 0),
                        }

        d_items = d.get("line_items") or d.get("items") or []
        for item in d_items:
            code = (item.get("style_code") or "").strip()
            sid = str(item.get("style_id") or "")
            style_doc = styles_map.get(code) or styles_map.get(sid)
            if style_doc:
                item_img = style_doc.get("image_thumbnail_url") or style_doc.get("image_url") or style_doc.get("image_display_url") or ""
                if item_img:
                    item["image_url"] = item_img
                    item["image_thumbnail_url"] = item_img
            if style_doc:
                item_color = item.get("color")
                # Check if this PO has specific jobs with assigned karigars for this line item
                code_up = code.upper()
                line_po_jobs = [
                    j for j in d_specific_jobs
                    if (
                        (j.get("style_code") and str(j.get("style_code")).strip().upper() == code_up) or
                        (j.get("style_id") and str(j.get("style_id")) == sid)
                    ) and (not item_color or not j.get("color") or str(j.get("color")).lower() == str(item_color).lower())
                ]
                has_line_assignment = any(
                    isinstance(j.get("assignments"), dict) and any(float((a or {}).get("rate_per_pair") or 0) > 0 for a in j.get("assignments", {}).values() if isinstance(a, dict))
                    for j in line_po_jobs
                )

                if has_line_assignment:
                    costing = compute_style_costing_from_jobs(style_doc, line_po_jobs, color=item_color)
                elif item_color and (style_doc.get("color_material_overrides") or style_doc.get("color_bom_overrides")) :
                    style_id_str = str(style_doc.get("_id") or style_doc.get("id") or "")
                    style_code_str = style_doc.get("code", "")
                    matched_jobs = []
                    seen_job_ids = set()
                    for job in jobs_by_style_id.get(style_id_str, []):
                        job_id_key = str(job.get("_id", id(job)))
                        if job_id_key not in seen_job_ids:
                            seen_job_ids.add(job_id_key)
                            matched_jobs.append(job)
                    for job in jobs_by_style_code.get(style_code_str, []):
                        job_id_key = str(job.get("_id", id(job)))
                        if job_id_key not in seen_job_ids:
                            seen_job_ids.add(job_id_key)
                            matched_jobs.append(job)
                    costing = compute_style_costing_from_jobs(style_doc, matched_jobs, color=item_color)
                else:
                    costing = costing_cache.get(code) or costing_cache.get(sid)
                    if costing is None:
                        # In-memory lookup from grouped jobs dict without DB queries
                        style_id_str = str(style_doc.get("_id") or style_doc.get("id") or "")
                        style_code_str = style_doc.get("code", "")
                        matched_jobs = []
                        seen_job_ids = set()
                        for job in jobs_by_style_id.get(style_id_str, []):
                            job_id_key = str(job.get("_id", id(job)))
                            if job_id_key not in seen_job_ids:
                                seen_job_ids.add(job_id_key)
                                matched_jobs.append(job)
                        for job in jobs_by_style_code.get(style_code_str, []):
                            job_id_key = str(job.get("_id", id(job)))
                            if job_id_key not in seen_job_ids:
                                seen_job_ids.add(job_id_key)
                                matched_jobs.append(job)
                        costing = compute_style_costing_from_jobs(style_doc, matched_jobs)

                bom_cost = float(costing.get("materials_cost", 0))
                overhead = float(costing.get("overhead_cost", 0))
                packing = float(costing.get("packing_cost", 0) or style_doc.get("packing_cost", 0) or 0)
                labor_cost = float(costing.get("labor_cost", 0))
                labor_source = costing.get("labor_source", "estimated")
                outside_cost = float(costing.get("outside_cost", 0))
                outside_source = costing.get("outside_source", "estimated")

                unit_price = float(item.get("unit_price", 0))
                total_cost = round(bom_cost + labor_cost + outside_cost + packing, 2)
                profit = round(unit_price - total_cost, 2) if unit_price > 0 else None
                profit_pct = round(profit / unit_price * 100, 1) if (profit is not None and unit_price > 0) else None

                item["profitability"] = {
                    "style_code": style_doc.get("code", "") or item.get("style_code", ""),
                    "unit_price": round(unit_price, 2),
                    "bom_cost": round(bom_cost, 2),
                    "labor_cost": round(labor_cost, 2),
                    "labor_source": labor_source,
                    "is_estimated": labor_source == "estimated",
                    "outside_cost": round(outside_cost, 2),
                    "outside_source": outside_source,
                    "is_outside_estimated": outside_source == "estimated",
                    "overhead_cost": round(overhead, 2),
                    "packing_cost": round(packing, 2),
                    "total_cost": total_cost,
                    "profit": profit,
                    "profit_pct": profit_pct,
                    "assigned_roles": costing.get("assigned_roles") or [],
                }

        # 5. Compute PO-level Production Budget and Profitability Rollup
        tot_bom = 0.0
        tot_labor = 0.0
        tot_packing = 0.0
        tot_outside = 0.0
        tot_qty = 0
        has_est = False
        has_act = False

        for item in d_items:
            qty = int(item.get("quantity") or 0)
            tot_qty += qty
            prof = item.get("profitability") or {}
            tot_bom += float(prof.get("bom_cost") or 0) * qty
            tot_labor += float(prof.get("labor_cost") or 0) * qty
            tot_packing += float(prof.get("packing_cost") or 0) * qty
            tot_outside += float(prof.get("outside_cost") or 0) * qty
            if prof.get("is_estimated", True):
                has_est = True
            else:
                has_act = True

        tot_production_budget = round(tot_bom + tot_labor + tot_packing + tot_outside, 2)
        subtotal = float(d.get("subtotal") or sum(float(it.get("amount") or (float(it.get("unit_price") or it.get("pair_price") or 0) * int(it.get("quantity") or 0))) for it in d_items))
        tot_profit = round(subtotal - tot_production_budget, 2)
        tot_profit_pct = round((tot_profit / subtotal * 100), 1) if subtotal > 0 else 0.0

        budget_summary = {
            "total_bom_cost": round(tot_bom, 2),
            "total_labor_cost": round(tot_labor, 2),
            "total_packing_cost": round(tot_packing, 2),
            "total_outside_cost": round(tot_outside, 2),
            "total_budget": tot_production_budget,
            "total_cost": tot_production_budget,
            "total_revenue": round(subtotal, 2),
            "total_profit": tot_profit,
            "profit_pct": tot_profit_pct,
            "total_quantity": tot_qty,
            "labor_source": "actual" if (has_act and not has_est) else ("partial" if has_act else "estimated"),
            "is_estimated": has_est or (not has_act and tot_labor == 0),
            "is_fully_allocated": has_act and not has_est,
            "assigned_roles": list(po_assigned_roles.values()),
        }
        d["profitability"] = budget_summary
        d["production_budget"] = budget_summary


async def _attach_po_status(po_docs: list, db=None):
    """Compute and attach derived completion status for purchase orders.
    A PO is completed when ALL its production_jobs are archived/dispatched AND it has at least one invoice/dispatch on file.
    """
    db = db if db is not None else get_db()
    if not po_docs:
        return

    pid_strs = []
    pid_oids = []
    po_nums = []
    for d in po_docs:
        raw_id = d.get("_id") or d.get("id")
        if raw_id:
            s_id = str(raw_id)
            pid_strs.append(s_id)
            if ObjectId.is_valid(s_id):
                try:
                    pid_oids.append(oid(s_id))
                except Exception:
                    pass
        num = d.get("po_number")
        if num:
            po_nums.append(str(num))

    job_query_or = []
    if pid_strs:
        job_query_or.append({"po_id": {"$in": pid_strs}})
    if pid_oids:
        job_query_or.append({"po_id": {"$in": pid_oids}})
    if po_nums:
        job_query_or.append({"po_number": {"$in": po_nums}})

    jobs = []
    if job_query_or and hasattr(db, "production_jobs"):
        try:
            jobs = await db.production_jobs.find(
                {"$or": job_query_or} if len(job_query_or) > 1 else job_query_or[0],
                {"po_id": 1, "po_number": 1, "archived": 1, "stage": 1, "invoice_generated_at": 1, "status": 1}
            ).to_list(10000)
        except Exception as e:
            log.warning(f"Error querying production_jobs in _attach_po_status: {e}")

    inv_query_or = []
    if pid_strs:
        inv_query_or.append({"po_id": {"$in": pid_strs}})
        inv_query_or.append({"po_ids": {"$in": pid_strs}})
    if po_nums:
        inv_query_or.append({"po_number": {"$in": po_nums}})
        inv_query_or.append({"po_numbers": {"$in": po_nums}})

    invoices = []
    if inv_query_or and hasattr(db, "invoices"):
        try:
            invoices = await db.invoices.find(
                {"$or": inv_query_or} if len(inv_query_or) > 1 else inv_query_or[0],
                {"po_id": 1, "po_ids": 1, "po_number": 1, "po_numbers": 1}
            ).to_list(10000)
        except Exception as e:
            log.warning(f"Error querying invoices in _attach_po_status: {e}")

    dr_query_or = []
    if pid_strs:
        dr_query_or.append({"po_id": {"$in": pid_strs}})
        dr_query_or.append({"po_ids": {"$in": pid_strs}})
    if po_nums:
        dr_query_or.append({"po_number": {"$in": po_nums}})
        dr_query_or.append({"po_numbers": {"$in": po_nums}})

    dispatch_records = []
    if dr_query_or and hasattr(db, "dispatch_records"):
        try:
            dispatch_records = await db.dispatch_records.find(
                {"$or": dr_query_or} if len(dr_query_or) > 1 else dr_query_or[0],
                {"po_id": 1, "po_ids": 1, "po_number": 1, "po_numbers": 1}
            ).to_list(10000)
        except Exception as e:
            log.warning(f"Error querying dispatch_records in _attach_po_status: {e}")

    def _is_job_finished(j: dict) -> bool:
        return bool(
            j.get("archived") is True
            or j.get("stage") in ("dispatched", "completed")
            or j.get("status") in ("dispatched", "completed")
            or j.get("invoice_generated_at")
        )

    for d in po_docs:
        d_id = str(d.get("_id") or d.get("id") or "")
        d_num = str(d.get("po_number") or "")

        po_jobs = [
            j for j in jobs
            if (d_id and str(j.get("po_id") or "") == d_id)
            or (d_num and str(j.get("po_number") or "") == d_num)
        ]

        po_invoices = [
            inv for inv in invoices
            if (d_id and str(inv.get("po_id") or "") == d_id)
            or (d_id and isinstance(inv.get("po_ids"), list) and d_id in [str(x) for x in inv["po_ids"]])
            or (d_num and (str(inv.get("po_number") or "") == d_num or (isinstance(inv.get("po_numbers"), list) and d_num in inv["po_numbers"])))
        ]

        po_dispatches = [
            dr for dr in dispatch_records
            if (d_id and str(dr.get("po_id") or "") == d_id)
            or (d_id and isinstance(dr.get("po_ids"), list) and d_id in [str(x) for x in dr["po_ids"]])
            or (d_num and (str(dr.get("po_number") or "") == d_num or (isinstance(dr.get("po_numbers"), list) and d_num in dr["po_numbers"])))
        ]

        has_jobs = len(po_jobs) > 0
        all_jobs_done = has_jobs and all(_is_job_finished(j) for j in po_jobs)
        has_invoice_or_dispatch = (len(po_invoices) > 0) or (len(po_dispatches) > 0)

        is_completed = bool(all_jobs_done and has_invoice_or_dispatch)
        d["is_completed"] = is_completed
        d["computed_status"] = "completed" if is_completed else "active"
        if is_completed:
            d["status"] = "completed"
        elif not d.get("status") or d.get("status") == "completed":
            d["status"] = "active"

        # Determine manufacturing stage and eligibility for new PO funding
        job_stages = [str(j.get("stage") or "planning").lower() for j in po_jobs if j.get("stage")]
        is_dispatched = bool(
            is_completed
            or has_invoice_or_dispatch
            or any(j.get("stage") in ("dispatched", "completed") for j in po_jobs)
            or any(j.get("status") in ("dispatched", "completed") for j in po_jobs)
        )
        d["is_dispatched"] = is_dispatched

        if not has_jobs or not job_stages or all(s == "planning" for s in job_stages):
            po_stage = "planning"
        elif any(s == "procurement" for s in job_stages) and all(s in ("planning", "procurement") for s in job_stages):
            po_stage = "procurement"
        elif is_dispatched:
            po_stage = "dispatched" if not is_completed else "completed"
        else:
            po_stage = "in_production"

        d["production_stage"] = po_stage
        d["production_stages"] = list(set(job_stages)) if job_stages else ["planning"]
        # Only POs strictly in planning or procurement that are not dispatched or completed are eligible for advance funding
        d["is_fundable_stage"] = bool(po_stage in ("planning", "procurement") and not is_dispatched and not is_completed)


async def validate_po_styles(payload: POIn, db=None):
    """Validate and normalise style codes on a PO payload."""
    db = db if db is not None else get_db()
    import server
    from routes.sku_map import resolve_style

    all_styles = await db.styles.find({}, {"code": 1}).to_list(10000)
    existing_codes_upper = {s["code"].strip().upper(): s["code"] for s in all_styles}

    # Pass 1 — exact match
    unresolved = []
    for i, li in enumerate(payload.line_items):
        ext_code = (li.style_code or "").strip()
        if not ext_code:
            raise HTTPException(422, {
                "message": f"Line item #{i+1} has no style_code.",
                "unresolved_line_items": [],
            })
        if ext_code.upper() in existing_codes_upper:
            li.style_code = existing_codes_upper[ext_code.upper()]
        else:
            unresolved.append((i, ext_code))

    # Pass 2 — resolve_style() sku_map lookup
    still_missing = []
    for i, ext_code in unresolved:
        li_obj = payload.line_items[i]
        result = await resolve_style(
            source_type="b2b_client",
            source_name=payload.client_name,
            external_sku=ext_code,
            external_color=li_obj.color or None,
            external_size=str(li_obj.size) if li_obj.size else None,
            db=db,
        )
        if result["matched"] and result["match_via"] == "sku_map" and result.get("matched_exact", True):
            payload.line_items[i].style_code = result["style_code"]
            if result["color"] and result["color"] != (li_obj.color or ""):
                payload.line_items[i].color = result["color"]
            if result["size"] and result["size"] != str(li_obj.size or ""):
                payload.line_items[i].size = result["size"]
            payload.line_items[i].__dict__["_sku_map_meta"] = {
                "mapped_from_sku": result["mapped_from_sku"],
                "mapping_id":      result["mapping_id"],
            }
        elif result["matched"] and result["match_via"] == "style_code" and result.get("matched_exact", True):
            payload.line_items[i].style_code = result["style_code"]
        else:
            still_missing.append({
                "line_index":    i,
                "external_code": ext_code,
                "description":   li_obj.description or "",
                "color":         li_obj.color or "",
                "size":          str(li_obj.size or ""),
                "quantity":      li_obj.quantity,
            })

    # Pass 3 — refuse the PO if anything is still unresolved
    if still_missing:
        raise HTTPException(422, {
            "message": (
                f"{len(still_missing)} line item(s) reference style codes that "
                f"don't exist in our catalogue. Map each external code to an "
                f"existing SSK style (or create the styles first), then re-submit."
            ),
            "unresolved_line_items": still_missing,
            "client_name":           payload.client_name,
        })


async def _sync_po_sku_mappings(client_name: str, line_items: list, user_email: str, db=None):
    """Automatically persist or update SKU mappings for PO line items where external_sku is provided."""
    db = db if db is not None else get_db()
    from routes.sku_map import _norm_marketplace, _norm_key, _update_unmatched_jobs_for_sku_mapping

    client_name = (client_name or "").strip()
    if not client_name or not line_items:
        return

    all_styles = await db.styles.find({}, {"code": 1, "_id": 1}).to_list(10000)
    styles_by_code = {s["code"].strip().upper(): s for s in all_styles}

    for li in line_items:
        ext_sku = (li.get("external_sku") if isinstance(li, dict) else getattr(li, "external_sku", "")) or ""
        ext_sku = ext_sku.strip()
        style_code = (li.get("style_code") if isinstance(li, dict) else getattr(li, "style_code", "")) or ""
        style_code = style_code.strip()
        if not ext_sku or not style_code:
            continue
        if ext_sku.upper() == style_code.upper():
            continue

        style = styles_by_code.get(style_code.upper())
        if not style:
            continue

        existing = await db.sku_map.find_one({
            "source_type": "b2b_client",
            "source_name_key": _norm_marketplace(client_name),
            "external_sku_key": _norm_key(ext_sku),
        })
        if not existing:
            desc = (li.get("description") if isinstance(li, dict) else getattr(li, "description", "")) or ""
            mapping_doc = {
                "style_id": str(style["_id"]),
                "style_code": style["code"],
                "source_type": "b2b_client",
                "source_name": client_name,
                "external_sku": ext_sku,
                "external_style_name": desc,
                "source_name_key": _norm_marketplace(client_name),
                "external_sku_key": _norm_key(ext_sku),
                "color_map": {},
                "size_map": {},
                "image_url": "",
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "created_by": user_email,
            }
            try:
                res = await db.sku_map.insert_one(mapping_doc)
                mapping_doc["id"] = str(res.inserted_id)
                await _log_activity("CREATE", "sku_map", f"Auto-mapped {ext_sku} ({client_name}) → {style['code']} from PO", user_email, db=db)
                await _update_unmatched_jobs_for_sku_mapping(res.inserted_id, mapping_doc, db=db)
            except DuplicateKeyError:
                pass


def compute_archive_summary(job: dict) -> dict:
    """Compute lightweight archive summary for a production job at the moment of archiving."""
    style_code = job.get("style_code") or ""
    color = job.get("color") or ""
    total_pairs = job.get("total_pairs")
    if total_pairs is None:
        total_pairs = job.get("quantity", 0) or 0
    po_number = job.get("po_number") or ""
    client_name = job.get("client_name") or ""
    dispatched_at = (
        job.get("dispatched_at")
        or job.get("invoice_generated_at")
        or job.get("archived_at")
        or ""
    )
    invoice_id = job.get("invoice_id")

    karigars = set()
    for a in (job.get("assignments") or {}).values():
        if isinstance(a, dict):
            if a.get("worker_name"):
                karigars.add(a["worker_name"].strip())
            if isinstance(a.get("completed_by"), dict) and a["completed_by"].get("worker_name"):
                karigars.add(a["completed_by"]["worker_name"].strip())
            elif isinstance(a.get("completed_by"), str) and "@" not in a["completed_by"] and a["completed_by"].lower() not in ("admin", "system"):
                karigars.add(a["completed_by"].strip())
    for h in job.get("history", []):
        if isinstance(h, dict):
            if h.get("worker_name"):
                karigars.add(h["worker_name"].strip())
            if isinstance(h.get("completed_by"), dict) and h["completed_by"].get("worker_name"):
                karigars.add(h["completed_by"]["worker_name"].strip())
            elif isinstance(h.get("completed_by"), str) and "@" not in h["completed_by"] and h["completed_by"].lower() not in ("admin", "system"):
                karigars.add(h["completed_by"].strip())

    karigars_involved = sorted([k for k in karigars if k])

    total_labor_cost = 0.0
    for a in (job.get("assignments") or {}).values():
        if isinstance(a, dict):
            rate = float(
                a.get("rate_per_pair")
                or (a.get("completed_by", {}).get("rate_per_pair") if isinstance(a.get("completed_by"), dict) else 0)
                or 0
            )
            c_qty = a.get("completed_qty")
            if c_qty is None and isinstance(a.get("completed_by"), dict):
                c_qty = a["completed_by"].get("completed_qty")
            c_qty_val = float(c_qty or 0)
            total_labor_cost += c_qty_val * rate
    total_labor_cost = round(total_labor_cost, 2)

    comp_summary = {}
    raw_specs = job.get("component_specs") or {}
    comps = raw_specs.get("components") if isinstance(raw_specs, dict) and "components" in raw_specs else (raw_specs if isinstance(raw_specs, dict) else {})
    tracks = job.get("component_tracks") or {}
    done_flags = job.get("components") or {}

    for comp_name, spec in comps.items():
        if not isinstance(comp_name, str):
            continue
        c_done = done_flags.get(f"{comp_name}_done")
        tr = tracks.get(comp_name) or {}
        tr_status = tr.get("status") if isinstance(tr, dict) else None
        ready_empty = isinstance(spec, dict) and spec.get("ready_if_empty") and not spec.get("stages")

        if c_done is True or tr_status in ("ready", "done", "completed") or ready_empty:
            comp_summary[comp_name] = "done"
        else:
            comp_summary[comp_name] = "partial"

    if not comp_summary and done_flags:
        for k, v in done_flags.items():
            if k.endswith("_done"):
                c_name = k[:-5]
                comp_summary[c_name] = "done" if v else "partial"

    return {
        "style_code": style_code,
        "color": color,
        "total_pairs": total_pairs,
        "po_number": po_number,
        "client_name": client_name,
        "dispatched_at": dispatched_at,
        "invoice_id": invoice_id,
        "karigars_involved": karigars_involved,
        "total_labor_cost": total_labor_cost,
        "component_summary": comp_summary,
    }


def _archive_if_complete(job_update: dict) -> None:
    if job_update.get("invoice_generated_at") and job_update.get("packing_generated_at"):
        job_update["archived"] = True
        job_update["archived_at"] = now_iso()
        job_update["archive_summary"] = compute_archive_summary(job_update)


async def _flag_jobs(job_ids: list, field: str, db=None) -> None:
    db = db if db is not None else get_db()
    if not job_ids:
        return
    obj_ids = []
    for jid in job_ids:
        try:
            obj_ids.append(oid(jid))
        except HTTPException:
            continue
    now = now_iso()
    update_fields = {field: now}
    if field == "invoice_generated_at":
        update_fields["stage"] = "dispatched"
        update_fields["stage_entered_at"] = now
        update_fields["stage_deadline"] = None

    await db.production_jobs.update_many(
        {"_id": {"$in": obj_ids}},
        {"$set": update_fields},
    )
    
    if field == "invoice_generated_at":
        for o_id in obj_ids:
            await db.production_jobs.update_one(
                {"_id": o_id},
                {"$push": {"history": {
                    "stage": "dispatched", "at": now, "by": "system",
                    "notes": "Invoice generated and job dispatched",
                    "qc_pass": None, "rejected_qty": 0
                }}}
            )

    docs = await db.production_jobs.find({"_id": {"$in": obj_ids}}).to_list(2000)
    archive_docs = [d for d in docs if d.get("invoice_generated_at") and d.get("packing_generated_at")]
    for d in archive_docs:
        d_copy = dict(d)
        d_copy["archived"] = True
        d_copy["archived_at"] = now
        d_copy.update(update_fields)
        summary = compute_archive_summary(d_copy)
        await db.production_jobs.update_one(
            {"_id": d["_id"]},
            {"$set": {"archived": True, "archived_at": now, "archive_summary": summary}},
        )


async def _build_client_ledger(cid_or_name: str, db=None) -> dict:
    db = db if db is not None else get_db()
    from routes.invoice_packing import (
        _aggregate_payments_for_invoices,
        _aggregate_grn_adjustments,
        _decorate_invoice,
        _invoice_iso_date,
        _due_iso,
    )

    client_name = cid_or_name
    if cid_or_name and ObjectId.is_valid(cid_or_name):
        c_doc = await db.clients.find_one({"_id": oid(cid_or_name)})
        if c_doc and c_doc.get("name"):
            client_name = c_doc["name"]
        else:
            inv_doc = await db.invoices.find_one({"_id": oid(cid_or_name)})
            if inv_doc and inv_doc.get("client_name"):
                client_name = inv_doc["client_name"]

    name_regex = {"$regex": f"^{re.escape(client_name.strip())}$", "$options": "i"} if client_name else client_name
    inv_q = {"$or": [{"client_name": client_name}, {"client_name": name_regex}]} if client_name else {"client_name": client_name}
    invs = await db.invoices.find(inv_q, {"file_b64": 0}).to_list(2000)
    inv_ids = [str(d["_id"]) for d in invs]

    grn_q = {"$or": [{"client_name": client_name}, {"client_name": name_regex}]} if client_name else {"client_name": client_name}
    if inv_ids:
        grn_q["$or"].append({"invoice_id": {"$in": inv_ids}})
    raw_grns = await db.grns.find(grn_q).to_list(2000)
    seen_grn_ids = set()
    grns = []
    for g in raw_grns:
        gid = str(g.get("_id"))
        if gid not in seen_grn_ids:
            seen_grn_ids.add(gid)
            grns.append(g)

    pay_q = {"$or": [{"client_name": client_name}, {"client_name": name_regex}]} if client_name else {"client_name": client_name}
    if inv_ids:
        pay_q["$or"].append({"invoice_ids": {"$in": inv_ids}})
    raw_pays = await db.payments.find(pay_q).to_list(2000)
    seen_pay_ids = set()
    pays = []
    for p in raw_pays:
        pid = str(p.get("_id"))
        if pid not in seen_pay_ids:
            seen_pay_ids.add(pid)
            pays.append(p)

    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    decorated = [_decorate_invoice(d, pay_map, grn_map) for d in invs]

    price_idx: dict[str, dict] = {}
    for inv in invs:
        iid = str(inv["_id"])
        prices = {(li.get("style_code"), li.get("color"), str(li.get("size") or "")):
                  float(li.get("unit_price") or 0) for li in (inv.get("line_items_snapshot") or [])}
        price_idx[iid] = prices

    entries = []
    transactions = []
    for inv in invs:
        d = inv.get("invoice_iso_date") or _invoice_iso_date(inv.get("invoice_date", ""))
        grand = float(inv.get("grand_total") or inv.get("net_amount") or 0)
        due_date = _due_iso(inv["grn_date"], int(inv.get("payment_terms_days") or 45)) if inv.get("grn_date") else inv.get("due_date")
        po_num = (inv.get("po_numbers") or [inv.get("po_number") or ""])[0] or ""
        particulars = f"Inv {inv.get('invoice_no')} · {po_num}".strip(" ·")
        entries.append({
            "date": d,
            "vch_type": "Invoice",
            "vch_no": inv.get("invoice_no"),
            "particulars": particulars,
            "debit": grand,
            "credit": 0.0,
            "ref_id": str(inv["_id"]),
            "due_date": due_date,
            "grn_date": inv.get("grn_date"),
        })

    for g in grns:
        iid = str(g.get("invoice_id") or "")
        short_value = 0.0
        if iid and iid in grn_map and float(grn_map[iid].get("adjustment") or 0.0) > 0:
            short_value = float(grn_map[iid]["adjustment"])
        else:
            prices = price_idx.get(iid, {})
            for ln in g.get("line_items", []):
                short = max(0, int(ln.get("dispatched_qty", 0)) - int(ln.get("accepted_qty", 0)))
                unit = prices.get((ln.get("style_code"), ln.get("color"), str(ln.get("size") or ""))) or 0
                short_value += short * unit
        if short_value > 0:
            short_pcs = g.get("total_dispatched", 0) - g.get("total_accepted", 0)
            entries.append({
                "date": g.get("grn_date") or g.get("received_date") or "",
                "vch_type": "GR Adj",
                "vch_no": g.get("grn_no"),
                "particulars": f"GRN {g.get('grn_no')} · short/rejected {short_pcs} pcs",
                "debit": 0.0,
                "credit": round(short_value, 2),
                "ref_id": str(g["_id"]),
            })

    for p in pays:
        entries.append({
            "date": p.get("payment_date") or "",
            "vch_type": "Payment",
            "vch_no": p.get("payment_no"),
            "particulars": f"{p.get('mode') or ''} · {p.get('reference', '')}".strip(" ·"),
            "debit": 0.0,
            "credit": float(p.get("amount") or 0),
            "ref_id": str(p["_id"]),
            "mode": p.get("mode"),
            "reference": p.get("reference"),
        })

    entries.sort(key=lambda e: (e["date"] or "", 0 if e["vch_type"] == "Invoice" else (1 if e["vch_type"] == "GR Adj" else 2)))
    bal = 0.0
    for e in entries:
        bal += float(e["debit"]) - float(e["credit"])
        bal = round(bal, 2)
        e["debit"] = round(float(e["debit"]), 2)
        e["credit"] = round(float(e["credit"]), 2)
        e["balance"] = bal
        e["running_balance"] = bal
        e["balance_type"] = "Dr" if bal >= 0 else "Cr"
        tx_item = {
            "type": e["vch_type"].lower().replace(" ", "_"),
            "vch_type": e["vch_type"],
            "date": e["date"],
            "reference": e.get("vch_no") or e.get("ref_id"),
            "description": e["particulars"],
            "debit": e["debit"],
            "credit": e["credit"],
            "running_balance": bal,
            "due_date": e.get("due_date"),
            "balance_type": e["balance_type"],
        }
        transactions.append(tx_item)

    tot_invoiced = sum(float(r.get("net_amount") or 0) for r in decorated)
    tot_received = sum(float(r.get("received_amount") or 0) for r in decorated)
    tot_outstanding = sum(float(r.get("outstanding") or 0) for r in decorated)
    totals = {
        "invoiced": round(tot_invoiced, 2),
        "received": round(tot_received, 2),
        "outstanding": round(tot_outstanding, 2),
    }

    today = datetime.now(timezone.utc).date()
    ageing_buckets = {
        "current": 0.0,
        "days_1_30": 0.0,
        "days_31_60": 0.0,
        "days_61_90": 0.0,
        "days_60_plus": 0.0,
        "days_90_plus": 0.0,
    }
    aging_counts = {
        "0-30": 0,
        "31-60": 0,
        "61-90": 0,
        "90+": 0,
    }
    aging_amounts = {
        "0-30": 0.0,
        "31-60": 0.0,
        "61-90": 0.0,
        "90+": 0.0,
    }

    for r in decorated:
        outstanding = float(r.get("outstanding") or 0)
        if outstanding <= 0:
            continue
        due_str = r.get("due_date") or r.get("invoice_date")
        if not due_str:
            ageing_buckets["current"] = round(ageing_buckets["current"] + outstanding, 2)
            aging_amounts["0-30"] = round(aging_amounts["0-30"] + outstanding, 2)
            aging_counts["0-30"] += 1
            continue
        try:
            due = datetime.strptime(str(due_str)[:10], "%Y-%m-%d").date()
            days_overdue = (today - due).days
        except Exception:
            days_overdue = 0

        if days_overdue <= 0:
            ageing_buckets["current"] = round(ageing_buckets["current"] + outstanding, 2)
            aging_amounts["0-30"] = round(aging_amounts["0-30"] + outstanding, 2)
            aging_counts["0-30"] += 1
        elif 1 <= days_overdue <= 30:
            ageing_buckets["days_1_30"] = round(ageing_buckets["days_1_30"] + outstanding, 2)
            aging_amounts["0-30"] = round(aging_amounts["0-30"] + outstanding, 2)
            aging_counts["0-30"] += 1
        elif 31 <= days_overdue <= 60:
            ageing_buckets["days_31_60"] = round(ageing_buckets["days_31_60"] + outstanding, 2)
            aging_amounts["31-60"] = round(aging_amounts["31-60"] + outstanding, 2)
            aging_counts["31-60"] += 1
        elif 61 <= days_overdue <= 90:
            ageing_buckets["days_61_90"] = round(ageing_buckets["days_61_90"] + outstanding, 2)
            ageing_buckets["days_60_plus"] = round(ageing_buckets["days_60_plus"] + outstanding, 2)
            aging_amounts["61-90"] = round(aging_amounts["61-90"] + outstanding, 2)
            aging_counts["61-90"] += 1
        else:
            ageing_buckets["days_90_plus"] = round(ageing_buckets["days_90_plus"] + outstanding, 2)
            ageing_buckets["days_60_plus"] = round(ageing_buckets["days_60_plus"] + outstanding, 2)
            aging_amounts["90+"] = round(aging_amounts["90+"] + outstanding, 2)
            aging_counts["90+"] += 1

    aging_list = [
        {"bucket": "0-30", "amount": round(aging_amounts["0-30"], 2), "count": aging_counts["0-30"]},
        {"bucket": "31-60", "amount": round(aging_amounts["31-60"], 2), "count": aging_counts["31-60"]},
        {"bucket": "61-90", "amount": round(aging_amounts["61-90"], 2), "count": aging_counts["61-90"]},
        {"bucket": "90+", "amount": round(aging_amounts["90+"], 2), "count": aging_counts["90+"]},
    ]

    bal_type = "Dr" if bal >= 0 else "Cr"

    return {
        "client_name": client_name,
        "total_invoiced": round(tot_invoiced, 2),
        "total_received": round(tot_received, 2),
        "outstanding": round(tot_outstanding, 2),
        "current_balance": bal,
        "closing_balance": bal,
        "closing_balance_type": bal_type,
        "balance_type": bal_type,
        "totals": totals,
        "aging": aging_list,
        "ageing_buckets": ageing_buckets,
        "ledger": entries,
        "entries": entries,
        "transactions": transactions,
        "invoices": decorated,
    }


# ── B2B Profitability Endpoint ──────────────────────────────────────────────

@pos_router.get("/b2b-profitability")
async def get_b2b_profitability(
    request: Request,
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    client_id: Optional[str] = Query(None),
    style_id: Optional[str] = Query(None),
    db_override: Any = None,
):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db_inst = db_override or getattr(getattr(request, "app", None), "state", None) and getattr(request.app.state, "db", None) or get_db()

    today_str = now_iso()[:10]
    if not date_to or not date_to.strip():
        date_to = today_str
    if not date_from or not date_from.strip():
        try:
            d_to = datetime.strptime(date_to[:10], "%Y-%m-%d")
            date_from = (d_to - timedelta(days=30)).strftime("%Y-%m-%d")
        except Exception:
            date_from = "2000-01-01"

    inv_query = {}
    if date_from and date_to:
        inv_query["$or"] = [
            {"invoice_date": {"$gte": date_from, "$lte": date_to + "T23:59:59"}},
            {"invoice_iso_date": {"$gte": date_from, "$lte": date_to + "T23:59:59"}},
            {"supply_date": {"$gte": date_from, "$lte": date_to + "T23:59:59"}},
            {"created_at": {"$gte": date_from, "$lte": date_to + "T23:59:59"}},
        ]

    invoices = await db_inst.invoices.find(inv_query, {"file_b64": 0}).sort("created_at", -1).to_list(5000)

    pos_map = {}
    po_ids = set()
    for inv in invoices:
        if inv.get("po_id"):
            try:
                po_ids.add(oid(inv["po_id"]))
            except Exception:
                pass

    if po_ids:
        pos_list = await db_inst.pos.find({"_id": {"$in": list(po_ids)}}).to_list(5000)
        for p in pos_list:
            pos_map[str(p["_id"])] = stringify(p)
            if p.get("po_number"):
                pos_map[p["po_number"]] = stringify(p)

    all_lines = []
    if not invoices:
        po_query = {}
        if date_from and date_to:
            po_query["$or"] = [
                {"po_date": {"$gte": date_from, "$lte": date_to + "T23:59:59"}},
                {"created_at": {"$gte": date_from, "$lte": date_to + "T23:59:59"}},
            ]
        po_docs = await db_inst.pos.find(po_query).sort("created_at", -1).to_list(5000)
        for p in po_docs:
            p_str = stringify(p)
            c_name = p_str.get("client_name") or p_str.get("client", {}).get("name") or "Unknown Client"
            c_id = p_str.get("client_id") or ""
            p_date = (p_str.get("po_date") or p_str.get("created_at") or "")[:10]
            po_no = p_str.get("po_number", "PO-N/A")

            for item in p_str.get("line_items", []):
                all_lines.append({
                    "po_id": p_str.get("id"),
                    "po_number": po_no,
                    "invoice_no": None,
                    "invoice_date": p_date,
                    "client_id": c_id,
                    "client_name": c_name,
                    "item": item,
                })
    else:
        for inv in invoices:
            inv_str = stringify(inv)
            inv_no = inv_str.get("invoice_no") or "INV-N/A"
            inv_date = (inv_str.get("invoice_date") or inv_str.get("invoice_iso_date") or inv_str.get("created_at") or "")[:10]
            po_id = inv_str.get("po_id")
            po_obj = pos_map.get(str(po_id)) or pos_map.get(inv_str.get("po_number")) or {}
            c_name = inv_str.get("client_name") or po_obj.get("client_name") or "Unknown Client"
            c_id = po_obj.get("client_id") or ""

            line_items = inv_str.get("line_items_snapshot") or inv_str.get("line_items") or po_obj.get("line_items", [])
            for item in line_items:
                all_lines.append({
                    "po_id": po_id,
                    "po_number": inv_str.get("po_number") or po_obj.get("po_number") or "PO-N/A",
                    "invoice_no": inv_no,
                    "invoice_date": inv_date,
                    "client_id": c_id,
                    "client_name": c_name,
                    "item": item,
                })

    if client_id and isinstance(client_id, str):
        c_id_lower = client_id.lower().strip()
        all_lines = [
            l for l in all_lines
            if (l["client_id"] and str(l["client_id"]).lower() == c_id_lower) or
               (l["client_name"] and c_id_lower in str(l["client_name"]).lower())
        ]

    codes = set()
    sids = set()
    for l in all_lines:
        it = l["item"]
        if it.get("style_code"):
            codes.add(str(it["style_code"]).strip())
        if it.get("style_id"):
            try:
                sids.add(oid(it["style_id"]))
            except Exception:
                pass

    query_styles = []
    if codes:
        query_styles.append({"code": {"$in": list(codes)}})
    if sids:
        query_styles.append({"_id": {"$in": list(sids)}})

    styles_map = {}
    unique_styles = []
    seen_style_keys = set()
    if query_styles:
        found_styles = await db_inst.styles.find({"$or": query_styles} if len(query_styles) > 1 else query_styles[0]).to_list(10000)
        for s in found_styles:
            s_code = s.get("code", "")
            s_id = str(s.get("_id", ""))
            if s_code:
                styles_map[s_code] = s
            if s_id:
                styles_map[s_id] = s
            st_key = s_id or s_code
            if st_key and st_key not in seen_style_keys:
                seen_style_keys.add(st_key)
                unique_styles.append(s)

    # 1. Batch fetch production jobs for all unique styles
    style_ids = [str(s.get("_id") or s.get("id")) for s in unique_styles if (s.get("_id") or s.get("id"))]
    style_codes = [s.get("code") for s in unique_styles if s.get("code")]

    jobs_by_style_id = defaultdict(list)
    jobs_by_style_code = defaultdict(list)

    if style_ids or style_codes:
        job_or = []
        if style_ids:
            job_or.append({"style_id": {"$in": style_ids}})
        if style_codes:
            job_or.append({"style_code": {"$in": style_codes}})
        job_query = {"$or": job_or} if len(job_or) > 1 else job_or[0]
        all_jobs = await db_inst.production_jobs.find(job_query).to_list(50000)
        for job in all_jobs:
            jid = job.get("style_id")
            if jid:
                jobs_by_style_id[str(jid)].append(job)
            jcode = job.get("style_code")
            if jcode:
                jobs_by_style_code[jcode].append(job)

    from routes.styles import compute_style_costing_from_jobs
    costing_cache = {}
    for s in unique_styles:
        sid = str(s.get("_id") or s.get("id") or "")
        scode = s.get("code", "")
        matched_jobs = []
        seen_job_ids = set()
        for job in jobs_by_style_id.get(sid, []):
            job_id_key = str(job.get("_id", id(job)))
            if job_id_key not in seen_job_ids:
                seen_job_ids.add(job_id_key)
                matched_jobs.append(job)
        for job in jobs_by_style_code.get(scode, []):
            job_id_key = str(job.get("_id", id(job)))
            if job_id_key not in seen_job_ids:
                seen_job_ids.add(job_id_key)
                matched_jobs.append(job)

        c = compute_style_costing_from_jobs(s, matched_jobs)
        if sid:
            costing_cache[sid] = c
        if scode:
            costing_cache[scode] = c

    processed_lines = []
    by_client_map = {}
    by_style_map = {}
    by_month_map = {}

    total_revenue = 0.0
    total_cost = 0.0
    total_profit = 0.0
    total_pairs = 0

    confirmed_revenue = 0.0
    confirmed_cost = 0.0
    confirmed_profit = 0.0
    confirmed_lines_count = 0

    estimated_revenue = 0.0
    estimated_cost = 0.0
    estimated_profit = 0.0
    estimated_lines_count = 0

    for l in all_lines:
        it = l["item"]
        code = str(it.get("style_code") or "").strip()
        sid = str(it.get("style_id") or "")
        style_doc = styles_map.get(code) or styles_map.get(sid)

        if style_id and isinstance(style_id, str):
            st_id_lower = style_id.lower().strip()
            if style_doc:
                s_code = str(style_doc.get("code", "")).lower()
                s_id = str(style_doc.get("_id", "")).lower()
                if st_id_lower not in (s_code, s_id):
                    continue
            elif st_id_lower not in (code.lower(), sid.lower()):
                continue

        qty = int(it.get("quantity") or it.get("qty") or it.get("pairs") or 1)
        if style_doc:
            item_color = it.get("color")
            if item_color and (style_doc.get("color_material_overrides") or style_doc.get("color_bom_overrides")):
                style_id_str = str(style_doc.get("_id") or style_doc.get("id") or "")
                style_code_str = style_doc.get("code", "")
                matched_jobs = []
                seen_job_ids = set()
                for job in jobs_by_style_id.get(style_id_str, []):
                    job_id_key = str(job.get("_id", id(job)))
                    if job_id_key not in seen_job_ids:
                        seen_job_ids.add(job_id_key)
                        matched_jobs.append(job)
                for job in jobs_by_style_code.get(style_code_str, []):
                    job_id_key = str(job.get("_id", id(job)))
                    if job_id_key not in seen_job_ids:
                        seen_job_ids.add(job_id_key)
                        matched_jobs.append(job)
                costing = compute_style_costing_from_jobs(style_doc, matched_jobs, color=item_color)
            else:
                costing = costing_cache.get(code) or costing_cache.get(sid)
                if costing is None:
                    style_id_str = str(style_doc.get("_id") or style_doc.get("id") or "")
                    style_code_str = style_doc.get("code", "")
                    matched_jobs = []
                    seen_job_ids = set()
                    for job in jobs_by_style_id.get(style_id_str, []):
                        job_id_key = str(job.get("_id", id(job)))
                        if job_id_key not in seen_job_ids:
                            seen_job_ids.add(job_id_key)
                            matched_jobs.append(job)
                    for job in jobs_by_style_code.get(style_code_str, []):
                        job_id_key = str(job.get("_id", id(job)))
                        if job_id_key not in seen_job_ids:
                            seen_job_ids.add(job_id_key)
                            matched_jobs.append(job)
                    costing = compute_style_costing_from_jobs(style_doc, matched_jobs)

            bom_cost = float(costing.get("materials_cost", 0))
            overhead = float(costing.get("overhead_cost", 0))
            packing = float(costing.get("packing_cost", 0) or style_doc.get("packing_cost", 0) or 0)
            labor_cost = float(costing.get("labor_cost", 0))
            labor_source = costing.get("labor_source", "estimated")
            outside_cost = float(costing.get("outside_cost", 0))
            outside_source = costing.get("outside_source", "estimated")

            # Fallback if style has no granular BOM/Labor yet but has transfer_price or base cost
            if bom_cost == 0 and labor_cost == 0 and outside_cost == 0:
                base_cost = float(style_doc.get("transfer_price") or style_doc.get("cost") or style_doc.get("total_cost") or 0)
                if base_cost > 0:
                    bom_cost = base_cost

            unit_price = float(it.get("unit_price", 0))
            total_cost_val = round(bom_cost + labor_cost + outside_cost + packing, 2)
            profit_val = round(unit_price - total_cost_val, 2) if unit_price > 0 else None
            profit_pct_val = round(profit_val / unit_price * 100, 1) if (profit_val is not None and unit_price > 0) else None

            prof = {
                "style_code": style_doc.get("code", "") or it.get("style_code", ""),
                "unit_price": round(unit_price, 2),
                "bom_cost": round(bom_cost, 2),
                "labor_cost": round(labor_cost, 2),
                "labor_source": labor_source,
                "is_estimated": labor_source == "estimated",
                "outside_cost": round(outside_cost, 2),
                "outside_source": outside_source,
                "is_outside_estimated": outside_source == "estimated",
                "overhead_cost": round(overhead, 2),
                "packing_cost": round(packing, 2),
                "total_cost": total_cost_val,
                "profit": profit_val,
                "profit_pct": profit_pct_val,
                "assigned_roles": costing.get("assigned_roles") or [],
            }
        else:
            u_price = float(it.get("unit_price") or it.get("price") or it.get("rate") or 0)
            prof = {
                "unit_price": u_price,
                "bom_cost": 0.0,
                "labor_cost": 0.0,
                "labor_source": "estimated",
                "outside_cost": 0.0,
                "outside_source": "estimated",
                "is_estimated": True,
                "overhead_cost": 0.0,
                "packing_cost": 0.0,
                "total_cost": 0.0,
                "profit": u_price,
                "profit_pct": 100.0 if u_price > 0 else 0.0,
                "assigned_roles": [],
            }

        unit_price = float(prof.get("unit_price", 0))
        unit_bom = float(prof.get("bom_cost", 0))
        unit_labor = float(prof.get("labor_cost", 0))
        unit_outside = float(prof.get("outside_cost", 0))
        unit_overhead = float(prof.get("overhead_cost", 0))
        unit_packing = float(prof.get("packing_cost", 0))
        unit_total_cost = float(prof.get("total_cost", 0))
        is_est = bool(prof.get("is_estimated", True))

        line_rev = round(unit_price * qty, 2)
        line_cst = round(unit_total_cost * qty, 2)
        line_prf = round((unit_price - unit_total_cost) * qty, 2)
        line_prf_pct = round((line_prf / line_rev * 100), 1) if line_rev > 0 else 0.0

        style_code_disp = code or (style_doc.get("code") if style_doc else "N/A")
        style_name_disp = it.get("style_name") or (style_doc.get("name") if style_doc else "Unknown Style")
        c_name = l["client_name"]
        inv_d = l["invoice_date"] or "N/A"
        month_key = inv_d[:7] if len(inv_d) >= 7 else "N/A"

        line_rec = {
            "id": f"{l['po_number']}_{style_code_disp}_{qty}",
            "po_number": l["po_number"],
            "invoice_no": l["invoice_no"],
            "invoice_date": inv_d,
            "client_name": c_name,
            "style_code": style_code_disp,
            "style_name": style_name_disp,
            "quantity": qty,
            "unit_price": unit_price,
            "bom_cost": unit_bom,
            "labor_cost": unit_labor,
            "labor_source": prof.get("labor_source", "estimated"),
            "outside_cost": unit_outside,
            "outside_source": prof.get("outside_source", "estimated"),
            "is_estimated": is_est,
            "overhead_cost": unit_overhead,
            "packing_cost": unit_packing,
            "unit_total_cost": unit_total_cost,
            "line_revenue": line_rev,
            "line_cost": line_cst,
            "line_profit": line_prf,
            "profit_pct": line_prf_pct,
        }
        processed_lines.append(line_rec)

        total_revenue += line_rev
        total_cost += line_cst
        total_profit += line_prf
        total_pairs += qty

        if is_est:
            estimated_revenue += line_rev
            estimated_cost += line_cst
            estimated_profit += line_prf
            estimated_lines_count += 1
        else:
            confirmed_revenue += line_rev
            confirmed_cost += line_cst
            confirmed_profit += line_prf
            confirmed_lines_count += 1

        if c_name not in by_client_map:
            by_client_map[c_name] = {
                "client_name": c_name,
                "total_pairs": 0,
                "total_revenue": 0.0,
                "total_cost": 0.0,
                "total_profit": 0.0,
                "confirmed_profit": 0.0,
                "confirmed_lines_count": 0,
                "estimated_profit": 0.0,
                "estimated_lines_count": 0,
                "lines": [],
            }
        bc = by_client_map[c_name]
        bc["total_pairs"] += qty
        bc["total_revenue"] += line_rev
        bc["total_cost"] += line_cst
        bc["total_profit"] += line_prf
        if is_est:
            bc["estimated_profit"] += line_prf
            bc["estimated_lines_count"] += 1
        else:
            bc["confirmed_profit"] += line_prf
            bc["confirmed_lines_count"] += 1
        bc["lines"].append(line_rec)

        if style_code_disp not in by_style_map:
            by_style_map[style_code_disp] = {
                "style_code": style_code_disp,
                "style_name": style_name_disp,
                "total_pairs": 0,
                "total_revenue": 0.0,
                "total_cost": 0.0,
                "total_profit": 0.0,
                "confirmed_profit": 0.0,
                "confirmed_lines_count": 0,
                "estimated_profit": 0.0,
                "estimated_lines_count": 0,
                "lines": [],
            }
        bs = by_style_map[style_code_disp]
        bs["total_pairs"] += qty
        bs["total_revenue"] += line_rev
        bs["total_cost"] += line_cst
        bs["total_profit"] += line_prf
        if is_est:
            bs["estimated_profit"] += line_prf
            bs["estimated_lines_count"] += 1
        else:
            bs["confirmed_profit"] += line_prf
            bs["confirmed_lines_count"] += 1
        bs["lines"].append(line_rec)

        if month_key not in by_month_map:
            by_month_map[month_key] = {
                "month": month_key,
                "total_pairs": 0,
                "total_revenue": 0.0,
                "total_cost": 0.0,
                "total_profit": 0.0,
                "confirmed_profit": 0.0,
                "confirmed_lines_count": 0,
                "estimated_profit": 0.0,
                "estimated_lines_count": 0,
            }
        bm = by_month_map[month_key]
        bm["total_pairs"] += qty
        bm["total_revenue"] += line_rev
        bm["total_cost"] += line_cst
        bm["total_profit"] += line_prf
        if is_est:
            bm["estimated_profit"] += line_prf
            bm["estimated_lines_count"] += 1
        else:
            bm["confirmed_profit"] += line_prf
            bm["confirmed_lines_count"] += 1

    def _finalize_list(item_map):
        res = []
        for k, v in item_map.items():
            v["total_revenue"] = round(v["total_revenue"], 2)
            v["total_cost"] = round(v["total_cost"], 2)
            v["total_profit"] = round(v["total_profit"], 2)
            v["confirmed_profit"] = round(v["confirmed_profit"], 2)
            v["estimated_profit"] = round(v["estimated_profit"], 2)
            v["profit_pct"] = round((v["total_profit"] / v["total_revenue"] * 100), 1) if v["total_revenue"] > 0 else 0.0
            res.append(v)
        res.sort(key=lambda x: x["total_profit"], reverse=True)
        return res

    by_client = _finalize_list(by_client_map)
    by_style = _finalize_list(by_style_map)

    by_month = []
    for k, v in by_month_map.items():
        v["total_revenue"] = round(v["total_revenue"], 2)
        v["total_cost"] = round(v["total_cost"], 2)
        v["total_profit"] = round(v["total_profit"], 2)
        v["confirmed_profit"] = round(v["confirmed_profit"], 2)
        v["estimated_profit"] = round(v["estimated_profit"], 2)
        v["profit_pct"] = round((v["total_profit"] / v["total_revenue"] * 100), 1) if v["total_revenue"] > 0 else 0.0
        by_month.append(v)
    by_month.sort(key=lambda x: x["month"])

    tot_rev = round(total_revenue, 2)
    tot_cst = round(total_cost, 2)
    tot_prf = round(total_profit, 2)
    tot_pct = round((tot_prf / tot_rev * 100), 1) if tot_rev > 0 else 0.0

    return {
        "summary": {
            "total_revenue": tot_rev,
            "total_cost": tot_cst,
            "total_profit": tot_prf,
            "profit_pct": tot_pct,
            "total_pairs": total_pairs,
            "confirmed_revenue": round(confirmed_revenue, 2),
            "confirmed_cost": round(confirmed_cost, 2),
            "confirmed_profit": round(confirmed_profit, 2),
            "confirmed_lines_count": confirmed_lines_count,
            "estimated_revenue": round(estimated_revenue, 2),
            "estimated_cost": round(estimated_cost, 2),
            "estimated_profit": round(estimated_profit, 2),
            "estimated_lines_count": estimated_lines_count,
            "total_lines_count": len(processed_lines),
        },
        "by_client": by_client,
        "by_style": by_style,
        "by_month": by_month,
        "lines": processed_lines,
    }


# ── Purchase Orders Endpoints ────────────────────────────────────────────────

def _parse_iso_date(val: Optional[str]):
    if not val:
        return None
    s = str(val).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _evaluate_po_deadline(po: dict, po_jobs: List[dict], today_date) -> Optional[dict]:
    """Compute PO expiry/delivery SLA tier, predictive delay risk, and extension prompt state."""
    if po.get("is_completed"):
        return None
    deliv_dt = _parse_iso_date(po.get("delivery_date"))
    exp_dt = _parse_iso_date(po.get("expiry_date"))
    candidates = [d for d in (deliv_dt, exp_dt) if d is not None]
    if not candidates:
        return None
    effective_due = min(candidates)
    due_source = "expiry_date" if (exp_dt is not None and exp_dt == effective_due) else "delivery_date"
    days_left = (effective_due - today_date).days

    # Check snooze (only hides warning/prompt, never hides expired or pending_extension)
    snoozed_until = _parse_iso_date(po.get("alert_snoozed_until"))
    is_snoozed = bool(snoozed_until and snoozed_until >= today_date and days_left > 0)

    # Determine production stage progress for predictive risk
    open_jobs = [j for j in (po_jobs or []) if j.get("stage") != "dispatched" and not j.get("archived")]
    stages = [j.get("stage", "planning") for j in open_jobs]
    early_stages = {"planning", "procurement", "cutting"}
    late_stages = {"qc_pack", "dispatched"}

    at_risk = False
    risk_reason = ""
    if open_jobs:
        if days_left <= 7 and all(s in early_stages for s in stages):
            at_risk = True
            risk_reason = f"Behind schedule: jobs still in {', '.join(sorted(set(stages)))} with {days_left}d left"
        elif days_left <= 3 and not any(s in late_stages for s in stages):
            at_risk = True
            risk_reason = f"High delay risk: no jobs in QC/Packing yet with {days_left}d left"

    tier = None
    if days_left < 0:
        tier = "expired"
    elif days_left == 0:
        tier = "critical_today"
    elif days_left <= 3:
        tier = "urgent_3d"
    elif days_left <= 7:
        tier = "warning_7d"
    elif at_risk:
        tier = "at_risk"

    ext_needed = po.get("extension_needed")
    ext_status = po.get("extension_status") or ""
    extension_action_required = bool(ext_needed is True and ext_status != "extended")
    needs_extension_prompt = bool(
        days_left <= 7 and ext_needed is None and ext_status not in ("extended", "not_needed") and not is_snoozed
    )

    if not tier and not extension_action_required:
        return None

    return {
        "po_id": str(po.get("_id") or po.get("id") or ""),
        "po_number": po.get("po_number", ""),
        "client_name": po.get("client_name", ""),
        "delivery_date": po.get("delivery_date", ""),
        "expiry_date": po.get("expiry_date", ""),
        "effective_due_date": effective_due.isoformat(),
        "due_source": due_source,
        "days_left": days_left,
        "tier": tier or "warning_7d",
        "at_risk": at_risk,
        "risk_reason": risk_reason,
        "is_snoozed": is_snoozed,
        "extension_needed": ext_needed,
        "extension_status": ext_status,
        "extension_action_required": extension_action_required,
        "needs_extension_prompt": needs_extension_prompt,
        "delay_reason": po.get("delay_reason", ""),
        "open_jobs_count": len(open_jobs),
        "stages": sorted(set(stages)),
    }


async def _sync_po_deadline_notifications(db, alerts: List[dict]):
    """Insert de-duplicated PO deadline & extension notifications once per PO/tier/day."""
    if not alerts or not hasattr(db, "notifications") or db.notifications is None:
        return
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        users = await db.users.find(
            {"role": {"$in": ["admin", "manager", "production"]}, "active": {"$ne": False}},
            {"_id": 1}
        ).to_list(100)
        user_ids = [str(u["_id"]) for u in users]
        if not user_ids:
            return

        for a in alerts:
            if a.get("is_snoozed") and not a.get("extension_action_required") and a.get("tier") != "expired":
                continue
            tier = a.get("tier")
            notif_type = "po_extension_alert" if a.get("extension_action_required") else "po_deadline"
            dedup_key = f"po_deadline:{a['po_id']}:{tier}:ext={a.get('extension_action_required')}:{today_str}"

            existing = await db.notifications.find_one({"dedup_key": dedup_key})
            if existing:
                continue

            po_num = a.get("po_number", "PO")
            client = a.get("client_name", "")
            dl = a.get("days_left", 0)
            if a.get("extension_action_required"):
                title = f"GET PO EXTENDED: {po_num}"
                msg = f"PO {po_num} ({client}) needs extension — contact client to get delivery/expiry date extended."
            elif dl < 0:
                title = f"PO EXPIRED / OVERDUE: {po_num}"
                msg = f"PO {po_num} ({client}) is overdue by {abs(dl)} day(s) (Due {a['effective_due_date']})."
            elif dl == 0:
                title = f"PO DUE TODAY: {po_num}"
                msg = f"PO {po_num} ({client}) expires/delivers TODAY ({a['effective_due_date']}). Confirm dispatch or extend."
            elif dl <= 3:
                title = f"URGENT PO ({dl}d left): {po_num}"
                msg = f"PO {po_num} ({client}) is due in {dl} day(s) ({a['effective_due_date']}). Does it need an extension?"
            else:
                title = f"7-Day PO Alert ({dl}d left): {po_num}"
                msg = f"PO {po_num} ({client}) is due in {dl} day(s) ({a['effective_due_date']}). Review & confirm if extension is needed."

            now_s = now_iso()
            docs_to_insert = [
                {
                    "user_id": uid,
                    "title": title,
                    "message": msg,
                    "type": notif_type,
                    "link": "/pos?filter=alerts",
                    "po_id": a["po_id"],
                    "po_number": po_num,
                    "dedup_key": dedup_key,
                    "read": False,
                    "created_at": now_s,
                }
                for uid in user_ids
            ]
            if docs_to_insert:
                await db.notifications.insert_many(docs_to_insert)
    except Exception as exc:
        log.warning(f"Failed syncing PO deadline notifications: {exc}")


@pos_router.get("/pos")
async def list_pos(
    request: Request,
    status: Optional[str] = Query(None),
    fundable_only: Optional[bool] = Query(None),
):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    docs = await db.pos.find({}).sort("created_at", -1).to_list(1000)
    await _attach_po_profitability(docs, db)
    await _attach_po_status(docs, db)
    po_ids = [str(d["_id"]) for d in docs]
    jobs_by_po = defaultdict(list)
    if po_ids:
        all_jobs = await db.production_jobs.find({"po_id": {"$in": po_ids}}, {"po_id": 1, "stage": 1, "archived": 1}).to_list(5000)
        for j in all_jobs:
            jobs_by_po[j.get("po_id")].append(j)
    today_date = datetime.now(timezone.utc).date()
    for d in docs:
        d["deadline_alert"] = _evaluate_po_deadline(d, jobs_by_po.get(str(d["_id"]), []), today_date)
    if status == "completed":
        docs = [d for d in docs if d.get("is_completed")]
    elif status == "active":
        docs = [d for d in docs if not d.get("is_completed")]
    if fundable_only:
        docs = [d for d in docs if d.get("is_fundable_stage")]
    return [stringify(d) for d in docs]


@pos_router.get("/pos/deadline-alerts")
async def get_po_deadline_alerts(request: Request):
    """Return active PO expiry / delayed delivery alerts (including 7-day prior & extension prompts) and sync notifications."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    docs = await db.pos.find({}).sort("delivery_date", 1).to_list(1000)
    await _attach_po_status(docs, db)
    po_ids = [str(d["_id"]) for d in docs if not d.get("is_completed")]
    jobs_by_po = defaultdict(list)
    if po_ids:
        all_jobs = await db.production_jobs.find({"po_id": {"$in": po_ids}}, {"po_id": 1, "stage": 1, "archived": 1}).to_list(5000)
        for j in all_jobs:
            jobs_by_po[j.get("po_id")].append(j)

    today_date = datetime.now(timezone.utc).date()
    alerts = []
    for d in docs:
        alert = _evaluate_po_deadline(d, jobs_by_po.get(str(d["_id"]), []), today_date)
        if alert:
            alerts.append(alert)

    alerts.sort(key=lambda x: (0 if x.get("extension_action_required") else 1, x.get("days_left", 999)))
    await _sync_po_deadline_notifications(db, alerts)

    counts = {
        "expired": sum(1 for a in alerts if a["tier"] == "expired"),
        "critical_today": sum(1 for a in alerts if a["tier"] == "critical_today"),
        "urgent_3d": sum(1 for a in alerts if a["tier"] == "urgent_3d"),
        "warning_7d": sum(1 for a in alerts if a["tier"] == "warning_7d"),
        "at_risk": sum(1 for a in alerts if a["at_risk"]),
        "extension_action_required": sum(1 for a in alerts if a["extension_action_required"]),
        "needs_extension_prompt": sum(1 for a in alerts if a["needs_extension_prompt"]),
        "total": len(alerts),
    }
    return {"ok": True, "counts": counts, "alerts": alerts}


@pos_router.post("/pos/{pid}/extension-response")
async def respond_po_extension(pid: str, payload: POExtensionResponseIn, request: Request):
    """Record whether a PO needs a delivery/expiry extension, trigger client-extension alert if Yes, or update extended date."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    po = await db.pos.find_one({"_id": oid(pid)})
    if not po:
        raise HTTPException(404, "Purchase Order not found")

    now_s = now_iso()
    updates: Dict[str, Any] = {"updated_at": now_s}
    if payload.delay_reason is not None:
        updates["delay_reason"] = payload.delay_reason.strip()

    has_new_date = bool((payload.new_delivery_date or "").strip() or (payload.new_expiry_date or "").strip())
    if has_new_date:
        if (payload.new_delivery_date or "").strip():
            updates["delivery_date"] = payload.new_delivery_date.strip()
            await db.production_jobs.update_many(
                {"po_id": pid, "stage": {"$ne": "dispatched"}},
                {"$set": {"delivery_date": payload.new_delivery_date.strip(), "updated_at": now_s}},
            )
        if (payload.new_expiry_date or "").strip():
            updates["expiry_date"] = payload.new_expiry_date.strip()
        updates["extension_needed"] = False
        updates["extension_status"] = "extended"
        updates["alert_snoozed_until"] = ""
    elif payload.needs_extension:
        updates["extension_needed"] = True
        updates["extension_status"] = "pending_extension"
        updates["extension_requested_at"] = now_s
        updates["extension_requested_by"] = u.get("email", "")
        # Immediately notify admin/manager/sales/production to get the PO extended
        try:
            users = await db.users.find(
                {"role": {"$in": ["admin", "manager", "production", "sales"]}, "active": {"$ne": False}},
                {"_id": 1},
            ).to_list(100)
            po_num = po.get("po_number", "")
            client = po.get("client_name", "")
            notifs = [
                {
                    "user_id": str(usr["_id"]),
                    "title": f"GET PO EXTENDED: {po_num}",
                    "message": f"PO {po_num} ({client}) marked as needing extension by {u.get('email', 'user')}. Contact client to extend delivery/expiry date.",
                    "type": "po_extension_alert",
                    "link": "/pos?filter=alerts",
                    "po_id": pid,
                    "po_number": po_num,
                    "read": False,
                    "created_at": now_s,
                }
                for usr in users
            ]
            if notifs and hasattr(db, "notifications") and db.notifications is not None:
                await db.notifications.insert_many(notifs)
        except Exception as exc:
            log.warning(f"Failed creating extension alert notification: {exc}")
    else:
        updates["extension_needed"] = False
        updates["extension_status"] = "not_needed"
        if payload.snooze_days and payload.snooze_days > 0:
            updates["alert_snoozed_until"] = (datetime.now(timezone.utc).date() + timedelta(days=payload.snooze_days)).isoformat()

    await db.pos.update_one({"_id": oid(pid)}, {"$set": updates})
    updated_po = await db.pos.find_one({"_id": oid(pid)})
    await _attach_po_status([updated_po], db)
    jobs = await db.production_jobs.find({"po_id": pid}, {"po_id": 1, "stage": 1, "archived": 1}).to_list(500)
    updated_po["deadline_alert"] = _evaluate_po_deadline(updated_po, jobs, datetime.now(timezone.utc).date())
    return {"ok": True, "po": stringify(updated_po)}


@pos_router.get("/pos/export")
async def export_pos(
    request: Request,
    status: Optional[str] = Query(None),
    search: Optional[str] = None,
    client: Optional[str] = None,
    format: str = "xlsx",
):
    """Export Customer Purchase Orders as audit-grade Excel (.xlsx) or CSV (.csv)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    from services.export_service import build_export_response

    docs = await db.pos.find({}).sort("created_at", -1).to_list(2000)
    await _attach_po_profitability(docs, db)
    await _attach_po_status(docs, db)

    if status == "completed":
        docs = [d for d in docs if d.get("is_completed")]
    elif status == "active":
        docs = [d for d in docs if not d.get("is_completed")]

    if client:
        c_low = client.lower()
        docs = [d for d in docs if c_low in (d.get("client_name") or "").lower()]

    if search:
        s_low = search.lower()
        docs = [
            d for d in docs
            if s_low in f"{d.get('po_number', '')} {d.get('client_name', '')} {d.get('notes', '')}".lower()
        ]

    total_pairs = sum(int(d.get("total_quantity") or 0) for d in docs)
    total_revenue = sum(float(d.get("total_amount") or d.get("grand_total") or 0) for d in docs)
    total_cost = sum(float((d.get("profitability") or {}).get("total_cost") or 0) for d in docs)
    total_profit = sum(float((d.get("profitability") or {}).get("total_profit") or 0) for d in docs)

    summary_kpis = {
        "Total POs": len(docs),
        "Total Pairs": total_pairs,
        "Total PO Revenue (₹)": round(total_revenue, 2),
        "Estimated Cost (₹)": round(total_cost, 2),
        "Estimated Profit (₹)": round(total_profit, 2),
    }

    headers = [
        "PO Number",
        "PO Date",
        "Delivery Date",
        "Client Name",
        "Total Pairs",
        "Total Amount (₹)",
        "Est Cost (₹)",
        "Est Profit (₹)",
        "Margin %",
        "Completion Status",
        "Remarks",
    ]

    export_rows = []
    for d in docs:
        prof = d.get("profitability") or {}
        rev = float(d.get("total_amount") or d.get("grand_total") or prof.get("total_revenue") or 0.0)
        cst = float(prof.get("total_cost") or 0.0)
        prf = float(prof.get("total_profit") or (rev - cst if rev and cst else 0.0))
        pct = float(prof.get("profit_pct") or ((prf / rev * 100) if rev > 0 else 0.0))

        st = "COMPLETED" if d.get("is_completed") else (d.get("status") or "ACTIVE").upper()

        export_rows.append([
            d.get("po_number") or "—",
            str(d.get("po_date") or d.get("order_date") or d.get("created_at") or "")[:10] or "—",
            str(d.get("delivery_date") or "—")[:10],
            d.get("client_name") or "—",
            int(d.get("total_quantity") or 0),
            round(rev, 2),
            round(cst, 2),
            round(prf, 2),
            f"{pct:.1f}%",
            st,
            d.get("notes") or "",
        ])

    return build_export_response(
        filename_base="SSK_Customer_POs",
        title="SSK Footcare - Customer Purchase Orders",
        headers=headers,
        rows=export_rows,
        format=format,
        summary_kpis=summary_kpis,
        currency_col_indices=[6, 7, 8],
        total_col_indices=[5, 6, 7, 8],
        sheet_name="Purchase Orders",
    )


@pos_router.get("/pos/{pid}")
async def get_po(pid: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    d = await db.pos.find_one({"_id": oid(pid)})
    if not d:
        raise HTTPException(404, "Not found")
    await _attach_po_profitability([d], db)
    await _attach_po_status([d], db)
    return stringify(d)


@pos_router.get("/pos/{pid}/planning-jobs")
async def get_po_planning_jobs(pid: str, request: Request):
    """
    Fetch planning stage status and allocated karigars/workers for a Purchase Order.
    Auto-initializes planning production jobs if none exist yet.
    """
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    po = await db.pos.find_one({"_id": oid(pid)})
    if not po:
        raise HTTPException(404, "Purchase Order not found")

    po_id_str = str(po.get("_id") or pid)
    po_num = po.get("po_number", "")

    job_query = [{"po_id": po_id_str}, {"po_number": po_num}]
    if ObjectId.is_valid(po_id_str):
        job_query.append({"po_id": oid(po_id_str)})

    jobs = await db.production_jobs.find({"$or": job_query}).to_list(100)

    # Auto-initialize planning jobs if missing
    if not jobs and po.get("line_items"):
        durations = await _get_stage_durations(db=db)
        entered = now_iso()
        deadline = _compute_deadline(entered, durations.get("procurement", 24))
        all_styles = await db.styles.find({}, {"code": 1, "_id": 1}).to_list(10000)
        style_id_map = {s["code"].strip().upper(): str(s["_id"]) for s in all_styles if s.get("code")}

        new_jobs = []
        for li in po["line_items"]:
            style_code_upper = str(li.get("style_code") or "").strip().upper()
            style_id = style_id_map.get(style_code_upper)
            new_jobs.append({
                "source_type": "b2b_client",
                "po_id": po_id_str,
                "po_number": po_num,
                "client_name": po.get("client_name", ""),
                "style_code": li.get("style_code", ""),
                "po_style_code": li.get("style_code", ""),
                "style_id": style_id,
                "description": li.get("description", ""),
                "color": li.get("color", ""),
                "size": li.get("size", ""),
                "quantity": int(li.get("quantity") or 0),
                "completed_qty": 0,
                "stage": "planning",
                "rejected_qty": 0,
                "delivery_date": po.get("delivery_date", ""),
                "stage_entered_at": entered,
                "stage_deadline": deadline,
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "assignments": {},
                "components": {"upper_done": False, "bottom_done": False, "sole_done": False},
            })
        if new_jobs:
            await db.production_jobs.insert_many(new_jobs)
            jobs = await db.production_jobs.find({"$or": job_query}).to_list(100)

    # Standard footwear manufacturing roles
    standard_roles = [
        {"key": "upper", "label": "Upper Track (Cutting & Stitching)", "category": "component", "suggested_skill": "cutting"},
        {"key": "bottom", "label": "Bottom Track (Insole & Stamping)", "category": "component", "suggested_skill": "cutting"},
        {"key": "sole", "label": "Sole Track (Preparation)", "category": "component", "suggested_skill": "finishing"},
        {"key": "lasting", "label": "Lasting", "category": "assembly", "suggested_skill": "lasting"},
        {"key": "finishing", "label": "Finishing", "category": "assembly", "suggested_skill": "finishing"},
        {"key": "qc_pack", "label": "QC & Packing", "category": "assembly", "suggested_skill": "qc_pack"},
    ]

    roles_status = []
    for r in standard_roles:
        r_key = r["key"]
        assigned_asgn = None
        for j in jobs:
            asgn = (j.get("assignments") or {}).get(r_key)
            if isinstance(asgn, dict) and asgn.get("worker_id"):
                assigned_asgn = asgn
                break
        roles_status.append({
            **r,
            "is_allocated": assigned_asgn is not None,
            "worker_id": assigned_asgn.get("worker_id") if assigned_asgn else None,
            "worker_name": assigned_asgn.get("worker_name") if assigned_asgn else None,
            "rate_per_pair": assigned_asgn.get("rate_per_pair") if assigned_asgn else None,
        })

    allocated_count = sum(1 for r in roles_status if r["is_allocated"])
    workers = await db.workers.find({"active": {"$ne": False}}).sort("name", 1).to_list(1000)

    return {
        "po_id": po_id_str,
        "po_number": po_num,
        "jobs_count": len(jobs),
        "roles": roles_status,
        "allocated_count": allocated_count,
        "total_roles": len(roles_status),
        "is_fully_allocated": allocated_count == len(roles_status),
        "workers": [stringify(w) for w in workers],
    }


@pos_router.post("/pos/{pid}/allocate-karigar")
async def allocate_po_karigar(pid: str, payload: dict, request: Request):
    """
    Allocate or update a worker/karigar for a specific role across production jobs of a PO.
    Payload: { role: str, worker_id: Optional[str], rate_per_pair: Optional[float], style_code: Optional[str] }
    """
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    po = await db.pos.find_one({"_id": oid(pid)})
    if not po:
        raise HTTPException(404, "Purchase Order not found")

    role = payload.get("role")
    if not role:
        raise HTTPException(400, "Missing role")

    worker_id = payload.get("worker_id")
    rate_per_pair = payload.get("rate_per_pair")
    style_filter = payload.get("style_code")

    po_id_str = str(po.get("_id") or pid)
    po_num = po.get("po_number", "")

    job_query = [{"po_id": po_id_str}, {"po_number": po_num}]
    if ObjectId.is_valid(po_id_str):
        job_query.append({"po_id": oid(po_id_str)})
    full_query = {"$or": job_query}
    if style_filter:
        full_query["style_code"] = style_filter

    jobs = await db.production_jobs.find(full_query).to_list(200)

    # Auto-initialize if no jobs existed
    if not jobs and po.get("line_items"):
        durations = await _get_stage_durations(db=db)
        entered = now_iso()
        deadline = _compute_deadline(entered, durations.get("procurement", 24))
        all_styles = await db.styles.find({}, {"code": 1, "_id": 1}).to_list(10000)
        style_id_map = {s["code"].strip().upper(): str(s["_id"]) for s in all_styles if s.get("code")}

        new_jobs = []
        for li in po["line_items"]:
            style_code_upper = str(li.get("style_code") or "").strip().upper()
            style_id = style_id_map.get(style_code_upper)
            new_jobs.append({
                "source_type": "b2b_client",
                "po_id": po_id_str,
                "po_number": po_num,
                "client_name": po.get("client_name", ""),
                "style_code": li.get("style_code", ""),
                "po_style_code": li.get("style_code", ""),
                "style_id": style_id,
                "description": li.get("description", ""),
                "color": li.get("color", ""),
                "size": li.get("size", ""),
                "quantity": int(li.get("quantity") or 0),
                "completed_qty": 0,
                "stage": "planning",
                "rejected_qty": 0,
                "delivery_date": po.get("delivery_date", ""),
                "stage_entered_at": entered,
                "stage_deadline": deadline,
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "assignments": {},
                "components": {"upper_done": False, "bottom_done": False, "sole_done": False},
            })
        if new_jobs:
            await db.production_jobs.insert_many(new_jobs)
            jobs = await db.production_jobs.find(full_query).to_list(200)

    worker_name = ""
    effective_rate = 0.0
    if worker_id:
        worker = await db.workers.find_one({"_id": oid(worker_id)})
        if not worker:
            raise HTTPException(404, "Worker not found")
        worker_name = worker.get("name", "")
        effective_rate = float(rate_per_pair if rate_per_pair is not None else worker.get("rate_per_pair", 0) or 0)

    for j in jobs:
        assignments = j.get("assignments") or {}
        if worker_id:
            assignments[role] = {
                "worker_id": str(worker_id),
                "worker_name": worker_name,
                "rate_per_pair": effective_rate,
                "assigned_at": now_iso(),
            }
        else:
            assignments.pop(role, None)

        await db.production_jobs.update_one(
            {"_id": j["_id"]},
            {
                "$set": {"assignments": assignments, "updated_at": now_iso()},
                "$push": {
                    "history": {
                        "event": "po_karigar_allocation",
                        "role": role,
                        "worker_id": worker_id,
                        "worker_name": worker_name,
                        "rate_per_pair": effective_rate,
                        "at": now_iso(),
                        "by": u.get("email", "system"),
                    }
                }
            }
        )

    # Re-fetch updated PO with recalculated profitability and production budget
    updated_po = await db.pos.find_one({"_id": oid(pid)})
    await _attach_po_profitability([updated_po], db)
    await _attach_po_status([updated_po], db)
    return stringify(updated_po)



@pos_router.post("/pos/validate-styles")
async def validate_po_styles_endpoint(payload: POIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    await validate_po_styles(payload, db=db)
    return {"ok": True, "line_count": len(payload.line_items)}


@pos_router.post("/pos")
async def create_po(payload: POIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    await validate_po_styles(payload, db=db)
    po_num = payload.po_number.strip()
    if await db.pos.find_one({"po_number": {"$regex": f"^{re.escape(po_num)}$", "$options": "i"}}):
        raise HTTPException(status_code=409, detail=f"Purchase Order with PO number '{po_num}' already exists")
    payload.po_number = po_num
    doc = payload.model_dump()
    doc["status"] = "pending"
    doc["created_at"] = now_iso()
    doc["updated_at"] = now_iso()
    if not doc.get("total_quantity"):
        doc["total_quantity"] = sum(li["quantity"] for li in doc["line_items"])
    if not doc.get("subtotal"):
        doc["subtotal"] = sum(li["amount"] for li in doc["line_items"])
    try:
        res = await db.pos.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail=f"Purchase Order with PO number '{po_num}' already exists")
    doc.pop("_id", None)
    doc["id"] = str(res.inserted_id)

    jobs = []
    durations = await _get_stage_durations(db=db)
    entered = now_iso()
    deadline = _compute_deadline(entered, durations.get("procurement", 24))
    
    all_styles = await db.styles.find({}, {"code": 1, "_id": 1}).to_list(10000)
    style_id_map = {s["code"].strip().upper(): str(s["_id"]) for s in all_styles}

    sku_meta_by_code = {}
    for li_obj in payload.line_items:
        meta = getattr(li_obj, "__dict__", {}).get("_sku_map_meta")
        if meta:
            sku_meta_by_code[li_obj.style_code.strip().upper()] = meta

    for li in doc["line_items"]:
        style_code_upper = li["style_code"].strip().upper()
        style_id = style_id_map.get(style_code_upper)
        sku_meta = sku_meta_by_code.get(style_code_upper)

        if style_id and sku_meta:
            match_status = "mapped"
        elif style_id:
            match_status = "matched"
        else:
            match_status = "unmatched"

        mapped_sku = (
            (sku_meta.get("mapped_from_sku") if sku_meta else None) or
            li.get("external_sku") or
            li.get("mapped_from_sku") or
            li.get("customer_style_code") or
            li.get("raw_style_code") or
            li.get("po_style_code") or
            ""
        )

        jobs.append({
            "source_type": "b2b_client",
            "po_id": doc["id"],
            "po_number": doc["po_number"],
            "client_name": doc["client_name"],
            "style_code": li["style_code"],
            "po_style_code": mapped_sku or li.get("po_style_code") or li["style_code"],
            "style_id": style_id,
            "style_match_status": match_status,
            **(({"mapped_from_sku": sku_meta["mapped_from_sku"], "sku_mapping_id": sku_meta["mapping_id"]}) if sku_meta else ({"mapped_from_sku": mapped_sku} if mapped_sku else {})),
            "external_sku": mapped_sku or "",
            "description": li.get("description", ""),
            "color": li.get("color", ""),
            "size": li.get("size", ""),
            "quantity": li["quantity"],
            "completed_qty": 0,
            "stage": "planning",
            "rejected_qty": 0,
            "delivery_date": doc.get("delivery_date", ""),
            "stage_entered_at": entered,
            "stage_deadline": deadline,
            "split_from_job_id": None,
            "split_history": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "history": [{"stage": "planning", "at": now_iso(), "by": u["email"], "notes": "Job created in planning"}],
        })
    if jobs:
        # Pre-populate component_specs and component_tracks for all created jobs
        style_ids = [j.get("style_id") for j in jobs if j.get("style_id")]
        style_codes = [j.get("style_code") for j in jobs if j.get("style_code")]
        style_query = []
        if style_ids:
            style_query.append({"_id": {"$in": [oid(sid) for sid in style_ids]}})
        if style_codes:
            style_query.append({"code": {"$in": style_codes}})
        styles_found = await db.styles.find({"$or": style_query}).to_list(100) if style_query else []
        styles_by_id = {str(s["_id"]): s for s in styles_found}
        styles_by_code = {str(s.get("code")).strip().upper(): s for s in styles_found if s.get("code")}

        all_mat_ids = []
        for s in styles_found:
            for b in (s.get("bom") or []):
                mid = b.get("material_id")
                if mid and mid not in all_mat_ids:
                    all_mat_ids.append(mid)
        mats_found = await db.materials.find({"_id": {"$in": [oid(m) for m in all_mat_ids]}}).to_list(500) if all_mat_ids else []
        materials_map = {str(m["_id"]): m for m in mats_found}

        for j in jobs:
            s_doc = styles_by_id.get(str(j.get("style_id"))) or styles_by_code.get(str(j.get("style_code")).strip().upper())
            specs = derive_component_specs(s_doc or {}, j.get("color"), materials_map)
            tracks = init_component_tracks(specs)
            j["component_specs"] = specs
            j["component_tracks"] = tracks
            j["components"] = {
                "upper_done": tracks.get("upper", {}).get("status") == "ready",
                "bottom_done": tracks.get("bottom", {}).get("status") == "ready",
                "sole_done": tracks.get("sole", {}).get("status") == "ready",
            }
            j["outside_labour"] = (s_doc or {}).get("outside_labour") or [
                l for l in (s_doc or {}).get("labor", []) if l.get("is_outside")
            ]

        await db.production_jobs.insert_many(jobs)

    await _sync_po_sku_mappings(doc.get("client_name"), doc.get("line_items", []), u.get("email", "system"), db=db)
    return doc


@pos_router.patch("/pos/{pid}")
async def update_po(pid: str, payload: POIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    await validate_po_styles(payload, db=db)
    po_num = payload.po_number.strip()
    if await db.pos.find_one({"po_number": {"$regex": f"^{re.escape(po_num)}$", "$options": "i"}, "_id": {"$ne": oid(pid)}}):
        raise HTTPException(status_code=409, detail=f"Purchase Order with PO number '{po_num}' already exists")
    payload.po_number = po_num
    update = payload.model_dump()
    update["updated_at"] = now_iso()
    await db.pos.update_one({"_id": oid(pid)}, {"$set": update})
    await _sync_po_sku_mappings(update.get("client_name"), update.get("line_items", []), u.get("email", "system"), db=db)
    return stringify(await db.pos.find_one({"_id": oid(pid)}))


@pos_router.delete("/pos/{pid}")
async def delete_po(pid: str, request: Request, force: bool = False):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = get_db()
    po = await db.pos.find_one({"_id": oid(pid)})
    if not po:
        raise HTTPException(404, "Purchase Order not found")
    po_num = po.get("po_number", "N/A")

    disp_count = await db.dispatch_records.count_documents({"$or": [{"po_id": pid}, {"po_ids": pid}]})
    inv_docs = await db.invoices.find({"$or": [{"po_id": pid}, {"po_ids": pid}]}).to_list(1000)
    inv_count = len(inv_docs)

    if (disp_count > 0 or inv_count > 0) and not force:
        inv_nos = ", ".join([i.get("invoice_no", "") for i in inv_docs if i.get("invoice_no")][:3])
        history_desc = []
        if disp_count > 0:
            history_desc.append(f"{disp_count} dispatch record(s)")
        if inv_count > 0:
            history_desc.append(f"{inv_count} invoice(s)" + (f" ({inv_nos})" if inv_nos else ""))

        raise HTTPException(
            409,
            f"Cannot delete PO — it has dispatch/invoice history: {', '.join(history_desc)}. "
            "To remove this PO and clean up its un-dispatched invoice(s), confirm Force Delete."
        )

    # If force is true and invoices exist, clean up linked invoices, payments, and cartons
    if inv_docs:
        from routes.invoice_packing import _get_max_invoice_seq
        for inv in inv_docs:
            inv_id_str = str(inv["_id"])
            await db.payments.delete_many({"invoice_id": inv_id_str})
            await db.dispatch_records.delete_many({"$or": [{"invoice_id": inv_id_str}, {"invoice_no": inv.get("invoice_no")}]})
            await db.packing_cartons.update_many(
                {"invoice_id": inv_id_str},
                {"$set": {"status": "packed", "invoice_id": None, "box_number": None}}
            )
            await db.invoices.delete_one({"_id": inv["_id"]})

        try:
            today = datetime.now(timezone.utc)
            yr = today.year
            fy_start = yr - 1 if today.month < 4 else yr
            fy_end = fy_start + 1
            fy_label = f"{str(fy_start)[-2:]}-{str(fy_end)[-2:]}"
            min_seq = 16 if fy_label == "26-27" else 1
            max_existing = await _get_max_invoice_seq(fy_label, db=db)
            target_seq = max(min_seq - 1, max_existing)
            await db.counters.update_one(
                {"_id": f"invoice_{fy_label}"},
                {"$set": {"seq": target_seq}},
                upsert=True,
            )
        except Exception as e:
            log.warning(f"Failed to resync invoice counter after PO force deletion: {e}")

    from routes.materials import _compute_material_inventory_summary

    jobs = await db.production_jobs.find({
        "$or": [
            {"po_id": pid},
            {"po_id": oid(pid)} if ObjectId.is_valid(pid) else {"po_id": pid},
            {"po_number": po_num},
        ]
    }).to_list(10000)

    job_id_strs = [str(j["_id"]) for j in jobs]
    job_oids = [j["_id"] for j in jobs]

    mov_query = {
        "$or": [
            {"job_id": {"$in": job_id_strs}},
            {"job_id": {"$in": job_oids}},
            {"po_id": pid},
        ]
    }
    existing_movements = await db.inventory_movements.find(mov_query).to_list(10000)

    reversal_movements = []
    materials_to_update = set()

    for m in existing_movements:
        if m.get("is_reversal"):
            continue
        mtype = m.get("type")
        qty = float(m.get("quantity", 0) or 0)
        mid = m.get("material_id")
        if not mid or (qty <= 0 and mtype != "adjustment"):
            continue

        materials_to_update.add(mid)

        if mtype == "out":
            rev_type = "in"
            rev_qty = qty
        elif mtype == "in":
            rev_type = "out"
            rev_qty = qty
        else:
            rev_type = "adjustment"
            rev_qty = -qty

        reversal_movements.append({
            "material_id": mid,
            "material_code": m.get("material_code", ""),
            "material_name": m.get("material_name", ""),
            "unit": m.get("unit", ""),
            "type": rev_type,
            "quantity": rev_qty,
            "rate": m.get("rate"),
            "party": f"Reversal (PO {po_num})",
            "job_id": m.get("job_id"),
            "po_id": pid,
            "notes": f"Compensating reversal of {mtype} movement ({str(m.get('_id', ''))}) due to deletion of PO {po_num}",
            "date": datetime.now(timezone.utc).date().isoformat(),
            "by": u["email"],
            "created_at": now_iso(),
            "is_reversal": True,
            "reversal_of": str(m.get("_id", "")),
        })

    if reversal_movements:
        await db.inventory_movements.insert_many(reversal_movements)

        for mid in materials_to_update:
            try:
                summary = await _compute_material_inventory_summary(mid, db=db)
                mat_doc = await db.materials.find_one({"_id": oid(mid)})
                fallback_rate = (mat_doc.get("rate") or 0.0) if mat_doc else 0.0
                await db.materials.update_one(
                    {"_id": oid(mid)},
                    {"$set": {
                        "balance": round(summary["balance"], 2),
                        "weighted_avg_rate": round(summary["weighted_avg_rate"], 2),
                        "last_purchase_rate": round(summary["last_rate"], 2) if summary["last_rate"] else fallback_rate,
                        "updated_at": now_iso(),
                    }}
                )
            except Exception as e:
                log.error(f"Error updating material {mid} during PO deletion reversal: {e}")

    if job_id_strs:
        comp_movs = await db.component_stock_movements.find({
            "$or": [
                {"reference_id": {"$in": job_id_strs}},
                {"reference_id": pid},
            ]
        }).to_list(10000)

        for cm in comp_movs:
            if cm.get("is_reversal"):
                continue
            cmtype = cm.get("movement_type")
            cqty = int(cm.get("quantity", 0) or 0)
            cid = cm.get("component_id")
            if not cid or cqty <= 0:
                continue

            comp = await db.component_master.find_one({"_id": oid(cid) if isinstance(cid, str) else cid})
            if comp:
                if cmtype == "production_reserve":
                    await db.component_master.update_one(
                        {"_id": comp["_id"]},
                        {"$inc": {"reserved_stock": -cqty}, "$set": {"updated_at": now_iso()}}
                    )
                elif cmtype == "production_issue":
                    await db.component_master.update_one(
                        {"_id": comp["_id"]},
                        {"$inc": {"current_stock": cqty}, "$set": {"updated_at": now_iso()}}
                    )

    rev_count = len(reversal_movements)
    await _log_activity(
        "DELETE",
        "po",
        f"Deleted PO {po_num} (ID: {pid}): deleted {len(jobs)} production jobs, posted {rev_count} compensating inventory reversal movements to restore stock",
        u["email"],
        db=db,
    )

    await db.production_jobs.delete_many({
        "$or": [
            {"po_id": pid},
            {"po_id": oid(pid)} if ObjectId.is_valid(pid) else {"po_id": pid},
            {"po_number": po_num},
        ]
    })
    await db.pos.delete_one({"_id": oid(pid)})
    return {"ok": True, "reversed_movements_count": rev_count}


@pos_router.post("/pos/extract", dependencies=[Depends(upload_rate_limiter)])
async def extract_po(file: UploadFile = File(...), force_ai: bool = False, request: Request = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    MAX_FILE_SIZE = 10 * 1024 * 1024
    content = await file.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File size exceeds the maximum limit of 10MB.")
    fname = (file.filename or "").lower()
    try:
        if fname.endswith(".pdf"):
            data = await extract_po_from_pdf(content, force_ai=force_ai)
        elif fname.endswith(".xlsx") or fname.endswith(".xls"):
            data = await extract_po_from_xlsx(content, force_ai=force_ai)
        else:
            raise HTTPException(400, "Only PDF or Excel (xlsx) files are supported")
        return data
    except HTTPException:
        raise
    except Exception as e:
        log.exception("PO extraction failed")
        raise HTTPException(500, f"Extraction failed: {e}")


# ── Goods Receipt Notes (GRN) ────────────────────────────────────────────────

@pos_router.post("/grns")
async def create_grn(payload: GRNIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    from routes.invoice_packing import _aggregate_grn_adjustments, _due_iso

    inv_id_raw = str(payload.invoice_id or "").strip()
    inv_queries = []
    if ObjectId.is_valid(inv_id_raw):
        try:
            inv_queries.append({"_id": oid(inv_id_raw)})
        except Exception:
            pass
    inv_queries.extend([{"_id": inv_id_raw}, {"invoice_no": inv_id_raw}])
    inv = await db.invoices.find_one({"$or": inv_queries})
    if not inv:
        raise HTTPException(404, "Invoice not found")

    inv_id_str = str(inv["_id"])
    inv_no_str = inv.get("invoice_no") or ""

    existing_grn = await db.grns.find_one({
        "$or": [
            {"invoice_id": inv_id_str},
            {"invoice_id": inv_id_raw},
            {"invoice_no": inv_no_str}
        ]
    })
    if existing_grn and existing_grn.get("grn_no"):
        grn_no = existing_grn["grn_no"]
    else:
        grn_no = await next_grn_no(db=db)

    lines = []
    total_disp = total_recv = total_acc = total_rej = 0
    for idx, li in enumerate(payload.line_items, 1):
        disp = int(li.dispatched_qty or 0)
        recv = int(li.received_qty if li.received_qty is not None else disp)
        rej = int(li.rejected_qty or 0)

        if recv > disp:
            line_desc = f"{li.style_code} ({li.color}/{li.size})" if (li.style_code or li.color or li.size) else f"Line #{idx}"
            raise HTTPException(
                status_code=400,
                detail=f"Received quantity ({recv}) cannot exceed dispatched quantity ({disp}) for {line_desc}."
            )

        if rej > recv:
            line_desc = f"{li.style_code} ({li.color}/{li.size})" if (li.style_code or li.color or li.size) else f"Line #{idx}"
            raise HTTPException(
                status_code=400,
                detail=f"Rejected quantity ({rej}) cannot exceed received quantity ({recv}) for {line_desc}."
            )

        acc = int(li.accepted_qty if li.accepted_qty is not None else (recv - rej))
        acc = max(0, min(recv - rej, disp))

        lines.append({
            "style_code": li.style_code, "description": li.description,
            "color": li.color, "size": li.size,
            "dispatched_qty": disp, "received_qty": recv,
            "accepted_qty": acc, "rejected_qty": rej,
            "rejection_reason": li.rejection_reason,
        })
        total_disp += disp; total_recv += recv; total_acc += acc; total_rej += rej

    doc = {
        "grn_no": grn_no,
        "grn_date": payload.grn_date,
        "received_date": payload.received_date or payload.grn_date,
        "invoice_id": inv_id_str,
        "invoice_no": inv_no_str,
        "po_id": inv.get("po_id"),
        "po_number": inv.get("po_number"),
        "client_name": inv.get("client_name"),
        "client_reference": payload.client_reference,
        "notes": payload.notes,
        "line_items": lines,
        "total_dispatched": total_disp,
        "total_received": total_recv,
        "total_accepted": total_acc,
        "total_rejected": total_rej,
        "by": u["email"],
        "updated_at": now_iso(),
    }

    if existing_grn:
        doc["created_at"] = existing_grn.get("created_at") or now_iso()
        await db.grns.update_one({"_id": existing_grn["_id"]}, {"$set": doc})
        doc["_id"] = existing_grn["_id"]
    else:
        doc["created_at"] = now_iso()
        res = await db.grns.insert_one(doc)
        doc["_id"] = res.inserted_id

    grn_map = await _aggregate_grn_adjustments([inv_id_str], db=db)
    grn_entry = grn_map.get(inv_id_str, {})
    grn_adj = round(float(grn_entry.get("adjustment", 0)), 2)
    grand = float(inv.get("grand_total") or 0)
    net_amount = max(0.0, round(grand - grn_adj, 2))

    credit_days = int(inv.get("payment_terms_days") or 45)
    due_date = _due_iso(payload.grn_date, credit_days)
    await db.invoices.update_one(
        {"_id": inv["_id"]},
        {
            "$set": {
                "grn_date": payload.grn_date,
                "grn_no": grn_no,
                "grn_recorded": True,
                "grn_adjustment": grn_adj,
                "net_amount": net_amount,
                "due_date": due_date,
                "updated_at": now_iso(),
            }
        }
    )
    return stringify(doc)


@pos_router.get("/grns")
async def list_grns(request: Request, invoice_id: Optional[str] = None,
                    client: Optional[str] = None, limit: int = 300):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    q: dict = {}
    if invoice_id:
        q["invoice_id"] = str(invoice_id)
    if client:
        q["client_name"] = {"$regex": re.escape(str(client)), "$options": "i"}
    docs = await db.grns.find(q).sort("grn_date", -1).to_list(limit)
    return [stringify(d) for d in docs]


@pos_router.get("/grns/{gid}")
async def get_grn(gid: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales", "production")(u)
    db = get_db()
    doc = await db.grns.find_one({"_id": oid(gid)})
    if not doc:
        raise HTTPException(404, "GRN not found")
    return stringify(doc)


@pos_router.delete("/grns/{gid}")
async def delete_grn(gid: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = get_db()
    from routes.invoice_packing import _aggregate_grn_adjustments, _due_iso

    grn_doc = await db.grns.find_one({"_id": oid(gid)})
    if not grn_doc:
        raise HTTPException(404, "GRN not found")
    invoice_id = grn_doc.get("invoice_id")
    r = await db.grns.delete_one({"_id": oid(gid)})
    if not r.deleted_count:
        raise HTTPException(404, "GRN not found")

    if invoice_id:
        remaining_grn = await db.grns.find_one({"invoice_id": invoice_id}, sort=[("grn_date", -1)])
        inv = await db.invoices.find_one({"_id": oid(invoice_id)})
        if inv:
            grn_map = await _aggregate_grn_adjustments([str(inv["_id"])], db=db)
            grn_entry = grn_map.get(str(inv["_id"]), {})
            grn_adj = round(float(grn_entry.get("adjustment", 0)), 2)
            grand = float(inv.get("grand_total") or 0)
            net_amount = max(0.0, round(grand - grn_adj, 2))

            if remaining_grn:
                credit_days = int(inv.get("payment_terms_days") or 45)
                due_date = _due_iso(remaining_grn["grn_date"], credit_days)
                await db.invoices.update_one(
                    {"_id": inv["_id"]},
                    {
                        "$set": {
                            "grn_date": remaining_grn["grn_date"],
                            "grn_no": remaining_grn.get("grn_no"),
                            "grn_recorded": True,
                            "grn_adjustment": grn_adj,
                            "net_amount": net_amount,
                            "due_date": due_date,
                            "updated_at": now_iso(),
                        }
                    }
                )
            else:
                await db.invoices.update_one(
                    {"_id": inv["_id"]},
                    {
                        "$set": {
                            "grn_date": None,
                            "grn_no": None,
                            "grn_recorded": False,
                            "grn_adjustment": 0.0,
                            "net_amount": grand,
                            "due_date": None,
                            "updated_at": now_iso(),
                        }
                    }
                )
    return {"ok": True}


# ── Client Payments ─────────────────────────────────────────────────────────

@pos_router.post("/payments")
async def create_payment(payload: PaymentIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    if payload.amount <= 0:
        raise HTTPException(400, "Amount must be positive")
    
    if payload.vendor_id:
        vendor = await db.vendors.find_one({"_id": oid(payload.vendor_id)})
        if not vendor:
            raise HTTPException(404, "Vendor not found")
        payment_no = await next_payment_no(db=db)
        account_type = payload.account_type or ("cash" if payload.mode == "Cash" else "bank")
        doc = {
            "payment_no": payment_no,
            "payment_date": payload.payment_date,
            "amount": round(float(payload.amount), 2),
            "mode": payload.mode,
            "reference": payload.reference,
            "bank": payload.bank,
            "bank_account_id": payload.bank_account_id,
            "cash_account_id": payload.cash_account_id,
            "account_type": account_type,
            "notes": payload.notes,
            "type": "vendor_payment",
            "vendor_id": str(vendor["_id"]),
            "vendor_name": vendor.get("name"),
            "vendor_po_id": payload.vendor_po_id or "",
            "by": u["email"],
            "created_at": now_iso(),
        }
        res = await db.payments.insert_one(doc)
        doc["_id"] = res.inserted_id

        # Live balance synchronization
        if payload.bank_account_id and account_type != "cash":
            try:
                from routes.banking import sync_bank_account_balance
                await sync_bank_account_balance(db, str(payload.bank_account_id))
            except Exception:
                pass
        if account_type == "cash" or payload.cash_account_id:
            try:
                from routes.banking import sync_cash_account_balance
                await sync_cash_account_balance(db, str(payload.cash_account_id or payload.bank_account_id))
            except Exception:
                pass

        if payload.vendor_po_id:
            try:
                from routes.vendors import recompute_vendor_po_financials
                await recompute_vendor_po_financials(db, payload.vendor_po_id)
            except Exception:
                pass

        # >>> SYNC VENDOR PAYMENT TO SUPABASE FINANCIAL CORE <<<
        try:
            import json
            from bson import json_util
            from services.supabase_vendor_bill_service import sync_vendor_payment_to_supabase
            
            clean_doc = json.loads(json_util.dumps(doc))
            clean_vendor = json.loads(json_util.dumps(vendor)) if vendor else None
            
            evt_res = await db.outbox_events.insert_one({
                "type": "vendor_payment_created",
                "collection": "payments",
                "doc_id": str(res.inserted_id),
                "payload": {
                    "payment_doc": clean_doc,
                    "vendor_doc": clean_vendor,
                },
                "status": "pending",
                "retries": 0,
                "created_at": now_iso(),
                "updated_at": now_iso()
            })

            sync_res = sync_vendor_payment_to_supabase(doc, vendor)
            if sync_res:
                await db.outbox_events.update_one(
                    {"_id": evt_res.inserted_id},
                    {"$set": {"status": "processed", "processed_at": now_iso(), "updated_at": now_iso()}}
                )
            else:
                raise RuntimeError("Supabase vendor payment sync returned no confirmation (service unavailable or failed)")
        except Exception as se:
            log.warning("Supabase vendor payment sync warning (queued in outbox): %s", se)
            try:
                from services.supabase_sync_failure_service import record_supabase_sync_failure
                await record_supabase_sync_failure(db, "payments", str(res.inserted_id), str(se))
            except Exception:
                pass

        await _log_activity("create_vendor_payment", "vendor_payments", f"Created Vendor Payment '{payment_no}' of ₹{payload.amount} for {vendor.get('name')}", u["email"], db=db)
        return stringify(doc)


    if not payload.invoice_ids:
        raise HTTPException(400, "At least one invoice required")
    invoices = await db.invoices.find({"_id": {"$in": [oid(i) for i in payload.invoice_ids]}}).to_list(50)
    if not invoices:
        raise HTTPException(404, "No invoices found")

    from routes.invoice_packing import _aggregate_payments_for_invoices, _aggregate_grn_adjustments

    invoices.sort(key=lambda d: (d.get("due_date") or "", d.get("invoice_date") or ""))
    inv_ids_str = [str(d["_id"]) for d in invoices]
    existing_paid = await _aggregate_payments_for_invoices(inv_ids_str, db=db)
    existing_grn = await _aggregate_grn_adjustments(inv_ids_str, db=db)
    remaining = float(payload.amount)
    allocations: dict[str, float] = {}
    for d in invoices:
        iid = str(d["_id"])
        grn_adj = float(existing_grn.get(iid, {}).get("adjustment", 0) if isinstance(existing_grn.get(iid), dict) else (existing_grn.get(iid) or 0))
        net = float(d.get("net_amount") if d.get("net_amount") is not None else max(0.0, float(d.get("grand_total") or 0) - grn_adj))
        outstanding = max(0.0, net - existing_paid.get(iid, 0))

        if outstanding <= 0:
            continue
        take = round(min(outstanding, remaining), 2)
        if take > 0:
            allocations[iid] = take
            remaining = round(remaining - take, 2)
        if remaining <= 0:
            break
    if not allocations:
        raise HTTPException(400, "Selected invoices are already fully paid")
    payment_no = await next_payment_no(db=db)
    account_type = payload.account_type or ("cash" if (payload.mode == "Cash" and not payload.bank_account_id) else "bank")
    cash_account_id = str(payload.cash_account_id) if payload.cash_account_id else None
    bank_account_id = str(payload.bank_account_id) if payload.bank_account_id else None
    account_name = payload.bank or ""

    if account_type == "cash" or cash_account_id:
        account_type = "cash"
        ca_doc = None
        if cash_account_id and hasattr(db, "cash_accounts") and db.cash_accounts is not None:
            try:
                ca_doc = await db.cash_accounts.find_one({"_id": oid(cash_account_id)})
            except Exception:
                pass
            if not ca_doc:
                try:
                    ca_doc = await db.cash_accounts.find_one({"_id": str(cash_account_id)})
                except Exception:
                    pass
        elif bank_account_id and hasattr(db, "cash_accounts") and db.cash_accounts is not None:
            try:
                ca_doc = await db.cash_accounts.find_one({"_id": oid(bank_account_id)})
            except Exception:
                pass
            if not ca_doc:
                try:
                    ca_doc = await db.cash_accounts.find_one({"source_bank_account_id": str(bank_account_id)})
                except Exception:
                    pass

        # Fallback to default/first cash account if none resolved yet
        if not ca_doc and hasattr(db, "cash_accounts") and db.cash_accounts is not None:
            try:
                ca_doc = await db.cash_accounts.find_one({})
            except Exception:
                pass

        if ca_doc:
            cash_account_id = str(ca_doc.get("_id") or ca_doc.get("id"))
            if not bank_account_id:
                bank_account_id = str(ca_doc.get("source_bank_account_id") or "")
            if not account_name:
                account_name = ca_doc.get("name") or "Cash Account"
        elif not account_name:
            account_name = "Cash in Hand"
    else:
        account_type = "bank"
        if bank_account_id and not account_name:
            try:
                ba = await db.bank_accounts.find_one({"_id": oid(bank_account_id)})
                if ba:
                    account_name = ba.get("name") or ba.get("bank_name") or ""
            except Exception:
                pass

    doc = {
        "payment_no": payment_no,
        "payment_date": payload.payment_date,
        "amount": round(float(payload.amount), 2),
        "advance_amount": round(remaining, 2) if remaining > 0 else 0,
        "mode": payload.mode,
        "reference": payload.reference,
        "bank": account_name,
        "account_name": account_name,
        "account_type": account_type,
        "bank_account_id": bank_account_id,
        "cash_account_id": cash_account_id,
        "notes": payload.notes,
        "invoice_ids": list(allocations.keys()),
        "allocations": allocations,
        "client_name": invoices[0].get("client_name"),
        "by": u["email"],
        "created_at": now_iso(),
    }
    res = await db.payments.insert_one(doc)
    doc["_id"] = res.inserted_id

    # Live balance synchronization
    if bank_account_id and account_type != "cash":
        try:
            from routes.banking import sync_bank_account_balance
            await sync_bank_account_balance(db, str(bank_account_id))
        except Exception as be:
            log.warning("Could not sync live bank balance for payment %s: %s", res.inserted_id, be)

    if account_type == "cash" or cash_account_id:
        try:
            from routes.banking import sync_cash_account_balance
            await sync_cash_account_balance(db, str(cash_account_id or bank_account_id))
        except Exception as ce:
            log.warning("Could not sync live cash balance for payment %s: %s", res.inserted_id, ce)

    # >>> Outbox pattern for Supabase Financial Core sync <<<
    try:
        import json
        from bson import json_util
        await db.outbox_events.insert_one({
            "type": "payment_received",
            "collection": "payments",
            "doc_id": str(res.inserted_id),
            "payload": {
                "payment_doc": json.loads(json_util.dumps(doc)),
                "invoice_docs": [json.loads(json_util.dumps(i)) for i in invoices]
            },
            "status": "pending",
            "retries": 0,
            "created_at": now_iso(),
            "updated_at": now_iso()
        })
    except Exception as se:
        log.warning("Failed to queue payment receipt for Supabase sync: %s", se)

    # Check for active investor advances tied to invoices' POs (Stage 4)
    investor_actions_prompt = []
    po_ids_set = set()
    for inv in invoices:
        pid = inv.get("po_id")
        if pid:
            po_ids_set.add(str(pid))
        pnum = inv.get("po_number")
        if pnum:
            po_ids_set.add(str(pnum))

    if po_ids_set and hasattr(db, "investor_advances") and db.investor_advances is not None:
        try:
            adv_cursor = db.investor_advances.find({
                "status": "active",
                "$or": [
                    {"po_id": {"$in": list(po_ids_set)}},
                    {"po_number": {"$in": list(po_ids_set)}}
                ]
            })
            adv_list = await adv_cursor.to_list(20)
            for adv in adv_list:
                pairs = int(adv.get("pairs") or 0)
                margin_rate = float(adv.get("margin_per_pair") or 10.0)
                principal = float(adv.get("amount") or 0.0)
                margin_amount = round(pairs * margin_rate, 2)
                total_payout = round(principal + margin_amount, 2)
                investor_actions_prompt.append({
                    "advance_id": str(adv["_id"]),
                    "investor_name": adv.get("investor_name", "Investor"),
                    "po_number": adv.get("po_number", ""),
                    "pairs": pairs,
                    "principal_amount": principal,
                    "margin_amount": margin_amount,
                    "total_payout": total_payout,
                    "prompt_actions": [
                        {"action": "repay_in_full", "label": f"Repay in Full (₹{total_payout})"},
                        {"action": "reinvest", "label": f"Pay Margin (₹{margin_amount}) & Reinvest Principal (₹{principal})"}
                    ]
                })
        except Exception as adv_e:
            log.warning("Could not check active investor advances for payment: %s", adv_e)

    ret_doc = dict(doc)
    if investor_actions_prompt:
        ret_doc["investor_actions_prompt"] = investor_actions_prompt

    return stringify(ret_doc)


@pos_router.get("/payments")
async def list_payments(request: Request, invoice_id: Optional[str] = None,
                        client: Optional[str] = None, bank_account_id: Optional[str] = None,
                        cash_account_id: Optional[str] = None, account_type: Optional[str] = None,
                        limit: int = 500):
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    q: dict = {}
    if invoice_id:
        q["invoice_ids"] = str(invoice_id)
    if client:
        q["client_name"] = {"$regex": re.escape(str(client)), "$options": "i"}
    if bank_account_id:
        q["bank_account_id"] = str(bank_account_id)
    if cash_account_id:
        q["cash_account_id"] = str(cash_account_id)
    if account_type:
        q["account_type"] = str(account_type)
    docs = await db.payments.find(q).sort("payment_date", -1).to_list(limit)
    return [stringify(d) for d in docs]


@pos_router.delete("/payments/{pid}")
async def delete_payment(pid: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = get_db()
    
    pay = await db.payments.find_one({"_id": oid(pid)})
    if not pay:
        raise HTTPException(404, "Payment not found")

    r = await db.payments.delete_one({"_id": oid(pid)})
    if not r.deleted_count:
        raise HTTPException(404, "Payment not found")

    # Reverse live balance and recompute
    b_acc_id = pay.get("bank_account_id")
    c_acc_id = pay.get("cash_account_id")
    acc_type = pay.get("account_type")

    if b_acc_id and acc_type != "cash":
        try:
            from routes.banking import sync_bank_account_balance
            await sync_bank_account_balance(db, str(b_acc_id))
        except Exception as be:
            log.warning("Could not sync live bank balance on payment deletion %s: %s", pid, be)

    if acc_type == "cash" or c_acc_id:
        try:
            from routes.banking import sync_cash_account_balance
            await sync_cash_account_balance(db, str(c_acc_id or b_acc_id))
        except Exception as ce:
            log.warning("Could not sync live cash balance on payment deletion %s: %s", pid, ce)

    if pay.get("vendor_po_id"):
        try:
            from routes.vendors import recompute_vendor_po_financials
            await recompute_vendor_po_financials(db, pay["vendor_po_id"])
        except Exception:
            pass
    elif pay.get("allocations") and isinstance(pay["allocations"], list):
        for a in pay["allocations"]:
            if isinstance(a, dict) and a.get("po_id"):
                try:
                    from routes.vendors import recompute_vendor_po_financials
                    await recompute_vendor_po_financials(db, a["po_id"])
                except Exception:
                    pass

    # Queue payment reversal into outbox and attempt immediate Supabase update
    now = now_iso()
    try:
        from services.supabase_invoice_service import reverse_payment_in_supabase
        await db.outbox_events.insert_one({
            "type": "payment_reversed",
            "collection": "payments",
            "doc_id": pid,
            "payload": {
                "payment_id": pid,
                "payment_no": pay.get("payment_no"),
                "by": u["email"],
                "reason": "Payment deleted"
            },
            "status": "pending",
            "retries": 0,
            "created_at": now,
            "updated_at": now
        })
        try:
            rev_res = reverse_payment_in_supabase(pid, reversed_by=u["email"], reason="Payment deleted")
            if rev_res:
                await db.outbox_events.update_one(
                    {"collection": "payments", "doc_id": pid, "type": "payment_reversed"},
                    {"$set": {"status": "processed", "processed_at": now, "updated_at": now}}
                )
        except Exception as pe:
            log.warning("Immediate Supabase payment reversal failed (will retry via outbox): %s", pe)
    except Exception as se:
        log.warning("Could not queue payment reversal event: %s", se)

    return {"ok": True}



# ── Clients Master & Directory ─────────────────────────────────────────────

@pos_router.get("/clients/master")
async def list_clients_master(request: Request, search: Optional[str] = None):
    """Return all clients saved in master directory."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    q: dict = {}
    if search:
        q["$or"] = [
            {"company_name": {"$regex": re.escape(search), "$options": "i"}},
            {"contact_person": {"$regex": re.escape(search), "$options": "i"}},
            {"gstin": {"$regex": re.escape(search), "$options": "i"}},
            {"phone": {"$regex": re.escape(search), "$options": "i"}},
        ]
    docs = await db.clients.find(q).sort("company_name", 1).to_list(1000)
    return [stringify(d) for d in docs]


@pos_router.post("/clients/master", status_code=201)
async def create_or_update_client_master(request: Request):
    """Create or update client master data."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    data = await request.json()

    company_name = (data.get("company_name") or data.get("name") or "").strip()
    if not company_name:
        raise HTTPException(400, "Company name is required")

    cid = data.get("id") or data.get("_id")
    client_gstin = (data.get("gstin") or data.get("client_gstin") or "").strip().upper()
    client_billing_address = (data.get("billing_address") or "").strip()
    client_state_code = extract_state_code(
        state_code=data.get("state_code"),
        gstin=client_gstin,
        place_of_supply=data.get("state"),
        address=client_billing_address,
        fallback="09",
    )
    client_state_name = INDIAN_STATES_MAP.get(client_state_code, (data.get("state") or "Uttar Pradesh").strip())

    client_doc = {
        "company_name": company_name,
        "name": company_name,
        "contact_person": (data.get("contact_person") or "").strip(),
        "phone": (data.get("phone") or "").strip(),
        "email": (data.get("email") or "").strip(),
        "gstin": client_gstin,
        "pan": (data.get("pan") or "").strip().upper(),
        "billing_address": client_billing_address,
        "shipping_address": (data.get("shipping_address") or client_billing_address).strip(),
        "state": client_state_name,
        "state_code": client_state_code,
        "payment_terms_days": int(data.get("payment_terms_days") or 30),
        "notes": (data.get("notes") or "").strip(),
        "is_active": bool(data.get("is_active", True)),
        "updated_at": now_iso(),
    }

    if cid:
        try:
            await db.clients.update_one({"_id": oid(cid)}, {"$set": client_doc})
            saved = await db.clients.find_one({"_id": oid(cid)})
        except Exception:
            client_doc["created_at"] = now_iso()
            res = await db.clients.insert_one(client_doc)
            saved = await db.clients.find_one({"_id": res.inserted_id})
    else:
        # Check if already exists by company name or GSTIN
        existing = None
        if client_doc["gstin"]:
            existing = await db.clients.find_one({"gstin": client_doc["gstin"]})
        if not existing:
            existing = await db.clients.find_one({"company_name": {"$regex": f"^{re.escape(company_name)}$", "$options": "i"}})
        
        if existing:
            await db.clients.update_one({"_id": existing["_id"]}, {"$set": client_doc})
            saved = await db.clients.find_one({"_id": existing["_id"]})
        else:
            client_doc["created_at"] = now_iso()
            res = await db.clients.insert_one(client_doc)
            saved = await db.clients.find_one({"_id": res.inserted_id})

    # Sync to Supabase financial_entities
    try:
        from services.supabase_invoice_service import ensure_client_entity, _get_coa_map
        from db.supabase_client import get_supabase_admin_client
        sb = get_supabase_admin_client()
        if sb:
            coa_map = _get_coa_map(sb)
            ensure_client_entity(sb, saved, coa_map)
    except Exception as se:
        log.warning("Supabase client entity sync warning: %s", se)

    return stringify(saved)


# ── Clients / AR Summary & Ledger ───────────────────────────────────────────

@pos_router.get("/clients")
async def list_clients(request: Request):
    """Return unique clients seen on invoices + their aggregate AR snapshot."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    from routes.invoice_packing import _aggregate_payments_for_invoices, _aggregate_grn_adjustments, _decorate_invoice

    docs = await db.invoices.find({}, {"file_b64": 0}).to_list(5000)
    if not docs:
        return []
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    decorated = [_decorate_invoice(d, pay_map, grn_map) for d in docs]
    summary: dict[str, dict] = {}
    for r in decorated:
        client = r.get("client_name") or "—"
        slot = summary.setdefault(client, {
            "client_name": client, "invoice_count": 0,
            "total_invoiced": 0.0, "total_received": 0.0,
            "outstanding": 0.0, "overdue_count": 0, "overdue_amount": 0.0,
        })
        slot["invoice_count"] += 1
        slot["total_invoiced"] += float(r.get("net_amount") or 0)
        slot["total_received"] += float(r.get("received_amount") or 0)
        slot["outstanding"] += float(r.get("outstanding") or 0)
        if r.get("status") == "overdue":
            slot["overdue_count"] += 1
            slot["overdue_amount"] += float(r.get("outstanding") or 0)
    out = list(summary.values())
    for s in out:
        for k in ("total_invoiced", "total_received", "outstanding", "overdue_amount"):
            s[k] = round(s[k], 2)
    out.sort(key=lambda s: -s["outstanding"])
    return out


@pos_router.get("/clients/export")
async def export_clients(request: Request, search: Optional[str] = None, format: str = "xlsx"):
    """Export all clients with AR summaries as Excel (.xlsx) or CSV (.csv)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    from routes.invoice_packing import _aggregate_payments_for_invoices, _aggregate_grn_adjustments, _decorate_invoice
    from services.export_service import build_export_response

    docs = await db.invoices.find({}, {"file_b64": 0}).to_list(5000)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    decorated = [_decorate_invoice(d, pay_map, grn_map) for d in docs]

    master_clients = await db.clients.find({}).to_list(1000)
    master_map = {}
    for m in master_clients:
        name = (m.get("company_name") or m.get("name") or "").strip().lower()
        if name:
            master_map[name] = m

    summary: dict[str, dict] = {}
    for r in decorated:
        client = r.get("client_name") or "—"
        slot = summary.setdefault(client, {
            "client_name": client, "invoice_count": 0,
            "total_invoiced": 0.0, "total_received": 0.0,
            "outstanding": 0.0, "overdue_count": 0, "overdue_amount": 0.0,
        })
        slot["invoice_count"] += 1
        slot["total_invoiced"] += float(r.get("net_amount") or 0)
        slot["total_received"] += float(r.get("received_amount") or 0)
        slot["outstanding"] += float(r.get("outstanding") or 0)
        if r.get("status") == "overdue":
            slot["overdue_count"] += 1
            slot["overdue_amount"] += float(r.get("outstanding") or 0)

    for m in master_clients:
        m_name = m.get("company_name") or m.get("name") or ""
        if m_name and m_name not in summary:
            summary[m_name] = {
                "client_name": m_name, "invoice_count": 0,
                "total_invoiced": 0.0, "total_received": 0.0,
                "outstanding": 0.0, "overdue_count": 0, "overdue_amount": 0.0,
            }

    clients_list = list(summary.values())
    if search:
        s_low = search.lower()
        clients_list = [c for c in clients_list if s_low in c["client_name"].lower()]

    clients_list.sort(key=lambda s: -s["outstanding"])

    tot_invoiced = sum(c["total_invoiced"] for c in clients_list)
    tot_received = sum(c["total_received"] for c in clients_list)
    tot_out = sum(c["outstanding"] for c in clients_list)
    tot_overdue = sum(c["overdue_amount"] for c in clients_list)

    summary_kpis = {
        "Total Clients": len(clients_list),
        "Total Invoiced (₹)": round(tot_invoiced, 2),
        "Total Received (₹)": round(tot_received, 2),
        "Total Outstanding (₹)": round(tot_out, 2),
        "Total Overdue AR (₹)": round(tot_overdue, 2),
    }

    headers = [
        "Client Name",
        "Contact Person",
        "Phone / Mobile",
        "GSTIN",
        "State",
        "Invoices Count",
        "Total Invoiced (₹)",
        "Total Received (₹)",
        "Outstanding Balance (₹)",
        "Overdue Invoices Count",
        "Overdue Balance (₹)",
    ]

    export_rows = []
    for c in clients_list:
        m_info = master_map.get(c["client_name"].strip().lower(), {})
        export_rows.append([
            c["client_name"],
            m_info.get("contact_person") or "—",
            m_info.get("phone") or "—",
            m_info.get("gstin") or "—",
            m_info.get("state") or "—",
            int(c["invoice_count"]),
            round(c["total_invoiced"], 2),
            round(c["total_received"], 2),
            round(c["outstanding"], 2),
            int(c["overdue_count"]),
            round(c["overdue_amount"], 2),
        ])

    return build_export_response(
        filename_base="SSK_Clients_Receivables",
        title="SSK Footcare - Clients & Accounts Receivable Directory",
        headers=headers,
        rows=export_rows,
        format=format,
        summary_kpis=summary_kpis,
        currency_col_indices=[7, 8, 9, 11],
        total_col_indices=[6, 7, 8, 9, 10, 11],
        sheet_name="Clients AR",
    )


@pos_router.get("/clients/ageing")
async def get_clients_ageing(request: Request):
    """Client aging summary across all clients."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    from routes.invoice_packing import _aggregate_payments_for_invoices, _aggregate_grn_adjustments, _decorate_invoice

    docs = await db.invoices.find({}, {"file_b64": 0}).to_list(5000)
    if not docs:
        return {
            "summary": {
                "total_clients": 0,
                "total_outstanding": 0.0,
                "total_current": 0.0,
                "total_days_1_30": 0.0,
                "total_days_31_60": 0.0,
                "total_days_60_plus": 0.0,
            },
            "clients": [],
        }
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    decorated = [_decorate_invoice(d, pay_map, grn_map) for d in docs]

    by_client: dict[str, list] = defaultdict(list)
    for inv in decorated:
        c_name = inv.get("client_name") or "—"
        by_client[c_name].append(inv)

    today = datetime.now(timezone.utc).date()
    records = []
    tot_out = 0.0
    tot_curr = 0.0
    tot_1_30 = 0.0
    tot_31_60 = 0.0
    tot_60_plus = 0.0

    for c_name, c_invs in by_client.items():
        c_out = sum(float(i.get("outstanding") or 0) for i in c_invs)
        curr = 0.0
        d_1_30 = 0.0
        d_31_60 = 0.0
        d_60_plus = 0.0

        for inv in c_invs:
            out = float(inv.get("outstanding") or 0)
            if out <= 0:
                continue
            due_str = inv.get("due_date") or inv.get("invoice_date")
            if not due_str:
                curr = round(curr + out, 2)
                continue
            try:
                due = datetime.strptime(str(due_str)[:10], "%Y-%m-%d").date()
                days_overdue = (today - due).days
            except Exception:
                days_overdue = 0

            if days_overdue <= 0:
                curr = round(curr + out, 2)
            elif 1 <= days_overdue <= 30:
                d_1_30 = round(d_1_30 + out, 2)
            elif 31 <= days_overdue <= 60:
                d_31_60 = round(d_31_60 + out, 2)
            else:
                d_60_plus = round(d_60_plus + out, 2)

        record = {
            "client_name": c_name,
            "outstanding_balance": round(c_out, 2),
            "current": curr,
            "days_1_30": d_1_30,
            "days_31_60": d_31_60,
            "days_60_plus": d_60_plus,
        }
        records.append(record)
        tot_out += c_out
        tot_curr += curr
        tot_1_30 += d_1_30
        tot_31_60 += d_31_60
        tot_60_plus += d_60_plus

    records.sort(key=lambda r: -r["outstanding_balance"])
    return {
        "summary": {
            "total_clients": len(records),
            "total_outstanding": round(tot_out, 2),
            "total_current": round(tot_curr, 2),
            "total_days_1_30": round(tot_1_30, 2),
            "total_days_31_60": round(tot_31_60, 2),
            "total_days_60_plus": round(tot_60_plus, 2),
        },
        "clients": records,
    }


@pos_router.get("/clients/{cid}/ledger")
async def client_ledger(cid: str, request: Request):
    """Client ledger and aging breakdown."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    return await _build_client_ledger(cid, db=db)


@pos_router.get("/clients/{cid}/ledger/export")
async def export_client_ledger(
    cid: str,
    request: Request,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    format: str = "xlsx",
):
    """Export single client ledger as Excel (.xlsx) or CSV (.csv)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = get_db()
    from services.export_service import build_export_response

    ledger_data = await _build_client_ledger(cid, db=db)
    client_name = ledger_data.get("client_name") or cid
    entries = ledger_data.get("entries") or []

    if from_date:
        entries = [e for e in entries if (e.get("date") or "")[:10] >= from_date]
    if to_date:
        entries = [e for e in entries if (e.get("date") or "")[:10] <= to_date]

    tot_debit = sum(float(e.get("debit") or 0) for e in entries)
    tot_credit = sum(float(e.get("credit") or 0) for e in entries)
    net_bal = tot_debit - tot_credit

    summary_kpis = {
        "Client Name": client_name,
        "Total Debit / Invoiced (₹)": round(tot_debit, 2),
        "Total Credit / Paid (₹)": round(tot_credit, 2),
        "Net Closing Balance (₹)": round(net_bal, 2),
    }

    headers = [
        "Date",
        "Voucher Type",
        "Voucher / Ref #",
        "Particulars",
        "Debit (₹)",
        "Credit (₹)",
        "Balance (₹)",
        "Dr / Cr",
        "Due Date",
    ]

    export_rows = []
    for e in entries:
        export_rows.append([
            e.get("date") or "—",
            e.get("vch_type") or "—",
            e.get("vch_no") or e.get("ref_id") or "—",
            e.get("particulars") or "—",
            round(float(e.get("debit") or 0.0), 2),
            round(float(e.get("credit") or 0.0), 2),
            round(float(e.get("balance") or 0.0), 2),
            e.get("balance_type") or ("Dr" if float(e.get("balance") or 0) >= 0 else "Cr"),
            e.get("due_date") or "—",
        ])

    safe_name = re.sub(r"[^\w\-]", "_", client_name)
    return build_export_response(
        filename_base=f"SSK_Ledger_{safe_name}",
        title=f"SSK Footcare - Client Ledger: {client_name}",
        headers=headers,
        rows=export_rows,
        format=format,
        summary_kpis=summary_kpis,
        currency_col_indices=[5, 6, 7],
        total_col_indices=[5, 6],
        sheet_name="Client Ledger",
    )


# ── Production Reports ──────────────────────────────────────────────────────

@pos_router.get("/reports/cost-variance")
async def report_cost_variance(request: Request, from_date: Optional[str] = None, to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production", "sales")(u)
    db = get_db()
    import server

    styles = await db.styles.find({}).to_list(1000)
    style_costs = {}
    for s in styles:
        s_obj = stringify(s)
        c = server.compute_style_costing(s_obj) if hasattr(server, "compute_style_costing") else {}
        style_costs[s["code"]] = {
            "name": s.get("name"),
            "computed_cost": c.get("total_cost", 0),
            "selling_price": c.get("selling_price", 0)
        }
        
    po_query = {}
    if from_date or to_date:
        date_q = {}
        if from_date:
            date_q["$gte"] = from_date
        if to_date:
            date_q["$lte"] = to_date
        po_query["po_date"] = date_q
        
    pos = await db.pos.find(po_query).to_list(1000)
    rows = []
    for p in pos:
        for li in p.get("line_items", []):
            code = li.get("style_code", "")
            sc = style_costs.get(code, {})
            cost = sc.get("computed_cost", 0)
            sell = li.get("unit_price", 0)
            variance = sell - cost
            margin_pct = (variance / cost * 100) if cost else 0
            rows.append({
                "po_number": p.get("po_number"), "client": p.get("client_name"),
                "style_code": code, "style_name": sc.get("name", "—"),
                "computed_cost": round(cost, 2), "po_unit_price": round(sell, 2),
                "variance": round(variance, 2), "margin_pct": round(margin_pct, 2),
                "quantity": li.get("quantity", 0),
                "total_variance": round(variance * li.get("quantity", 0), 2),
            })
    rows.sort(key=lambda r: r["margin_pct"])
    return rows


@pos_router.get("/reports/stage-cycle-time")
async def report_stage_cycle_time(request: Request, from_date: Optional[str] = None, to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    
    job_query = {}
    if from_date or to_date:
        date_q = {}
        if from_date:
            date_q["$gte"] = from_date
        if to_date:
            date_q["$lte"] = to_date + "T23:59:59.999Z"
        job_query["created_at"] = date_q
        
    jobs = await db.production_jobs.find(job_query).to_list(5000)
    from collections import defaultdict
    durations = defaultdict(list)
    for j in jobs:
        hist = sorted(j.get("history", []), key=lambda h: h.get("at", ""))
        for i in range(1, len(hist)):
            prev, cur = hist[i - 1], hist[i]
            try:
                t_prev = datetime.fromisoformat(prev["at"])
                t_cur = datetime.fromisoformat(cur["at"])
                hours = (t_cur - t_prev).total_seconds() / 3600
                if hours >= 0:
                    durations[(prev["stage"], cur["stage"])].append(hours)
            except Exception:
                continue
    out = []
    for (frm, to), vals in durations.items():
        out.append({
            "from_stage": frm, "to_stage": to, "samples": len(vals),
            "avg_hours": round(sum(vals) / len(vals), 2),
            "min_hours": round(min(vals), 2), "max_hours": round(max(vals), 2),
        })
    out.sort(key=lambda r: r["avg_hours"], reverse=True)
    return out


@pos_router.get("/reports/defect-rate")
async def report_defect_rate(request: Request, from_date: Optional[str] = None, to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    
    defect_query = {}
    job_query = {}
    if from_date or to_date:
        date_q = {}
        if from_date:
            date_q["$gte"] = from_date
        if to_date:
            date_q["$lte"] = to_date + "T23:59:59.999Z"
        defect_query["created_at"] = date_q
        job_query["created_at"] = date_q
        
    defects = await db.defects.find(defect_query).to_list(2000)
    jobs = await db.production_jobs.find(job_query).to_list(5000)
    from collections import defaultdict
    stage_qty = defaultdict(int)
    for j in jobs:
        for h in j.get("history", []):
            stage_qty[h.get("stage", "")] += j.get("quantity", 0)
    by_stage = defaultdict(lambda: {"defective": 0, "rework": 0, "rejected": 0, "cost": 0.0, "incidents": 0})
    by_type = defaultdict(lambda: {"defective": 0, "cost": 0.0, "incidents": 0})
    total_defective = 0
    total_cost = 0.0
    for d in defects:
        s = d.get("stage", "unknown")
        by_stage[s]["defective"] += d.get("defective_qty", 0)
        by_stage[s]["rework"] += d.get("rework_qty", 0)
        by_stage[s]["rejected"] += d.get("final_rejection_qty", 0)
        by_stage[s]["cost"] += d.get("cost", 0) or 0
        by_stage[s]["incidents"] += 1
        t = d.get("defect_type", "unknown")
        by_type[t]["defective"] += d.get("defective_qty", 0)
        by_type[t]["cost"] += d.get("cost", 0) or 0
        by_type[t]["incidents"] += 1
        total_defective += d.get("defective_qty", 0)
        total_cost += d.get("cost", 0) or 0
    stages_out = []
    for stage, v in by_stage.items():
        produced = stage_qty.get(stage, 0)
        rate = (v["defective"] / produced * 100) if produced else 0
        stages_out.append({
            "stage": stage, "produced_qty": produced,
            "defective_qty": v["defective"], "rework_qty": v["rework"],
            "rejected_qty": v["rejected"], "cost": round(v["cost"], 2),
            "incidents": v["incidents"], "defect_rate_pct": round(rate, 2),
        })
    stages_out.sort(key=lambda r: r["defect_rate_pct"], reverse=True)
    types_out = [{"type": k, **v, "cost": round(v["cost"], 2)} for k, v in by_type.items()]
    types_out.sort(key=lambda r: r["defective"], reverse=True)
    return {
        "by_stage": stages_out, "by_type": types_out,
        "totals": {"total_defective": total_defective, "total_cost": round(total_cost, 2), "total_incidents": len(defects)},
    }


@pos_router.get("/dashboard/overdue")
async def overdue_jobs(request: Request):
    """Returns active jobs whose stage_deadline has passed (excluding dispatched)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    jobs = await db.production_jobs.find(
        {"stage": {"$ne": "dispatched"}},
        projection={
            "_id": 1, "id": 1, "job_card_no": 1, "po_number": 1, "style_code": 1,
            "color": 1, "quantity": 1, "stage": 1, "stage_deadline": 1,
            "stage_entered_at": 1, "updated_at": 1, "created_at": 1, "target_date": 1, "source_type": 1,
        }
    ).to_list(5000)
    out = []
    durations = await _get_stage_durations(db=db)
    for j in jobs:
        dl = j.get("stage_deadline")
        if not dl:
            entered = j.get("stage_entered_at") or j.get("updated_at") or j.get("created_at")
            if entered:
                dl = _compute_deadline(entered, durations.get(j.get("stage", "procurement"), 24))
        hrs_over = _overdue_hours(dl)
        if hrs_over > 0:
            s = stringify(j)
            s["stage_deadline"] = dl
            s["overdue_hours"] = hrs_over
            out.append(s)
    out.sort(key=lambda r: -r["overdue_hours"])
    return out


@pos_router.get("/production/unmatched-styles")
async def unmatched_styles(request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    jobs = await db.production_jobs.find({
        "archived": {"$ne": True},
        "stage": {"$ne": "dispatched"},
        "$or": [
            {"style_match_status": "unmatched"},
            {"inventory_consume_error": {"$regex": "style", "$options": "i"}},
        ],
    }).to_list(2000)

    groups: dict[str, dict] = {}
    for j in jobs:
        code = j.get("style_code") or "(blank)"
        if code not in groups:
            groups[code] = {"style_code": code, "job_count": 0, "jobs": []}
        groups[code]["job_count"] += 1
        groups[code]["jobs"].append({
            "id": str(j["_id"]),
            "po_number": j.get("po_number"),
            "color": j.get("color"),
            "size": j.get("size"),
            "quantity": j.get("quantity"),
            "stage": j.get("stage"),
            "style_match_status": j.get("style_match_status"),
            "inventory_consume_error": j.get("inventory_consume_error"),
            "created_at": j.get("created_at"),
        })

    result = list(groups.values())
    result.sort(key=lambda g: -g["job_count"])
    return result


@pos_router.get("/reports/monthly-production")
async def report_monthly_production(request: Request, from_date: Optional[str] = None, to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    
    job_query = {}
    if from_date or to_date:
        date_q = {}
        if from_date:
            date_q["$gte"] = from_date
        if to_date:
            date_q["$lte"] = to_date + "T23:59:59.999Z"
        job_query["created_at"] = date_q
        
    jobs = await db.production_jobs.find(job_query).to_list(10000)
    from collections import defaultdict
    monthly = defaultdict(lambda: {"started": 0, "dispatched": 0})
    for j in jobs:
        created = (j.get("created_at") or "")[:7]
        if created:
            monthly[created]["started"] += j.get("quantity", 0) or 0
        if j.get("stage") == "dispatched":
            disp_at = (j.get("updated_at") or "")[:7]
            if disp_at:
                monthly[disp_at]["dispatched"] += j.get("quantity", 0) or 0
    rows = [{"month": m, **v} for m, v in sorted(monthly.items())]
    if from_date or to_date:
        return rows
    return rows[-12:]


@pos_router.get("/reports/karigar-output")
async def report_karigar_output(request: Request,
                                from_date: Optional[str] = None, to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    if not from_date:
        from_date = datetime.now(timezone.utc).strftime("%Y-%m-01")
    if not to_date:
        to_date = datetime.now(timezone.utc).date().isoformat()
    payroll = await report_payroll(request, from_date=from_date, to_date=to_date)
    rows = [{
        "worker_id": r["worker_id"], "name": r["name"], "skill": r["skill"],
        "pairs": r["total_pairs"], "earnings": r["total_earning"], "bonus": r.get("total_bonus", 0),
    } for r in payroll["rows"]]
    rows.sort(key=lambda r: -r["pairs"])
    return rows


# ── Production Jobs Endpoints ───────────────────────────────────────────────

async def _enrich_jobs(docs: list, db) -> list:
    if not docs:
        return docs

    all_po_nums = list({d.get("po_number") for d in docs if d.get("po_number")})
    if all_po_nums:
        po_docs = await db.pos.find(
            {"po_number": {"$in": all_po_nums}},
            {"po_number": 1, "po_date": 1, "delivery_date": 1, "expected_delivery_date": 1, "client_name": 1, "line_items": 1}
        ).to_list(len(all_po_nums) + 50)
        po_map = {p.get("po_number"): p for p in po_docs if p.get("po_number")}

        for d in docs:
            po_doc = po_map.get(d.get("po_number"))
            if po_doc:
                if not d.get("po_date") and po_doc.get("po_date"):
                    d["po_date"] = po_doc.get("po_date")
                if not d.get("delivery_date"):
                    d["delivery_date"] = po_doc.get("delivery_date") or po_doc.get("expected_delivery_date")
                if not d.get("client_name") and po_doc.get("client_name"):
                    d["client_name"] = po_doc.get("client_name")

                if not d.get("po_style_code") and not d.get("mapped_from_sku") and not d.get("external_sku"):
                    if po_doc.get("line_items"):
                        for li in po_doc["line_items"]:
                            if li.get("style_code") == d.get("style_code") and (
                                not d.get("color") or not li.get("color") or str(li.get("color")).strip().lower() == str(d.get("color")).strip().lower()
                            ):
                                ext = (
                                    li.get("external_sku") or
                                    li.get("mapped_from_sku") or
                                    li.get("customer_style_code") or
                                    li.get("raw_style_code") or
                                    li.get("po_style_code")
                                )
                                if ext:
                                    d["po_style_code"] = ext
                                    break

    for d in docs:
        if not d.get("created_at"):
            if "_id" in d and hasattr(d["_id"], "generation_time"):
                d["created_at"] = d["_id"].generation_time.isoformat()
            elif d.get("stage_entered_at"):
                d["created_at"] = d["stage_entered_at"]

    # Enrich jobs missing invoice_id or invoice_no from db.invoices
    missing_inv_jids = [str(d["_id"]) for d in docs if ("_id" in d and (not d.get("invoice_id") or not d.get("invoice_no")))]
    if missing_inv_jids and hasattr(db, "invoices"):
        try:
            inv_cursor = db.invoices.find(
                {"job_ids": {"$in": missing_inv_jids}},
                {"_id": 1, "invoice_no": 1, "job_ids": 1}
            )
            inv_docs = await inv_cursor.to_list(1000) if hasattr(inv_cursor, "to_list") else []
            job_to_inv = {}
            for inv in inv_docs:
                for jid in inv.get("job_ids", []):
                    job_to_inv[str(jid)] = (str(inv["_id"]), inv.get("invoice_no"))
            for d in docs:
                jid_str = str(d.get("_id") or d.get("id"))
                if jid_str in job_to_inv:
                    i_id, i_no = job_to_inv[jid_str]
                    if not d.get("invoice_id"):
                        d["invoice_id"] = i_id
                    if not d.get("invoice_no"):
                        d["invoice_no"] = i_no
        except Exception as e:
            log.warning("Job invoice enrichment warning: %s", e)

    return docs


@pos_router.get("/production/jobs")
async def list_jobs(request: Request, include_archived: bool = False, source_type: Optional[str] = "b2b_client", po_id: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    q: dict = {}
    if not include_archived:
        q = {"archived": {"$ne": True}}
    if po_id:
        q["po_id"] = str(po_id)
    if source_type and source_type != "all":
        if source_type == "b2b_client":
            q["source_type"] = {"$in": ["b2b_client", None]}
        else:
            q["source_type"] = str(source_type)
    docs = await db.production_jobs.find(q).sort("created_at", -1).to_list(2000)
    await _enrich_jobs(docs, db)
    return [stringify(d) for d in docs]


@pos_router.get("/production/archive")
async def list_archive(
    request: Request,
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    style_code: Optional[str] = Query(None),
    po_number: Optional[str] = Query(None),
    karigar_name: Optional[str] = Query(None),
    color: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()

    q: dict = {"archived": True}

    # Date range filter on archived_at
    if (from_date and isinstance(from_date, str)) or (to_date and isinstance(to_date, str)):
        date_filter = {}
        if from_date and isinstance(from_date, str):
            date_filter["$gte"] = from_date
        if to_date and isinstance(to_date, str):
            date_filter["$lte"] = to_date + "T23:59:59"
        q["$or"] = [
            {"archived_at": date_filter},
            {"dispatched_at": date_filter},
            {"invoice_generated_at": date_filter},
            {"updated_at": date_filter},
        ]

    # Filters matching both archive_summary and top-level job fields
    and_clauses = []
    if style_code and isinstance(style_code, str):
        rx = {"$regex": re.escape(style_code.strip()), "$options": "i"}
        and_clauses.append({"$or": [{"archive_summary.style_code": rx}, {"style_code": rx}]})
    if po_number and isinstance(po_number, str):
        rx = {"$regex": re.escape(po_number.strip()), "$options": "i"}
        and_clauses.append({"$or": [{"archive_summary.po_number": rx}, {"po_number": rx}]})
    if color and isinstance(color, str):
        rx = {"$regex": re.escape(color.strip()), "$options": "i"}
        and_clauses.append({"$or": [{"archive_summary.color": rx}, {"color": rx}]})
    if karigar_name and isinstance(karigar_name, str):
        rx = {"$regex": re.escape(karigar_name.strip()), "$options": "i"}
        and_clauses.append({"$or": [
            {"archive_summary.karigars_involved": rx},
            {"history.worker_name": rx},
            {"assignments.cutting.worker_name": rx},
            {"assignments.stitching.worker_name": rx},
            {"assignments.lasting.worker_name": rx},
            {"assignments.sole_pasting.worker_name": rx},
            {"assignments.finishing.worker_name": rx},
            {"assignments.qc_pack.worker_name": rx},
        ]})

    if and_clauses:
        if "$and" in q:
            q["$and"].extend(and_clauses)
        elif "$or" in q:
            or_date = q.pop("$or")
            q["$and"] = [{"$or": or_date}] + and_clauses
        else:
            q["$and"] = and_clauses

    p_num = page if isinstance(page, int) else 1
    p_size = page_size if isinstance(page_size, int) else 50
    skip = (p_num - 1) * p_size
    projection = {
        "_id": 1,
        "archive_summary": 1,
        "archived_at": 1,
        "po_number": 1,
        "po_id": 1,
        "style_code": 1,
        "style_id": 1,
        "color": 1,
        "size": 1,
        "quantity": 1,
        "completed_qty": 1,
        "rejected_qty": 1,
        "client_name": 1,
        "description": 1,
        "invoice_id": 1,
        "invoice_no": 1,
        "dispatched_at": 1,
        "invoice_generated_at": 1,
        "packing_generated_at": 1,
        "stage": 1,
        "delivery_date": 1,
        "created_at": 1,
        "history": 1,
        "assignments": 1,
        "total_pairs": 1,
        "component_specs": 1,
        "component_tracks": 1,
        "components": 1,
    }

    cursor = db.production_jobs.find(q, projection).sort("archived_at", -1)
    if hasattr(cursor, "skip"):
        cursor = cursor.skip(skip)
    if hasattr(cursor, "limit"):
        cursor = cursor.limit(p_size)
    docs = await cursor.to_list(p_size)
    total = await db.production_jobs.count_documents(q)

    results = []
    for d in docs:
        summary = d.get("archive_summary")
        if not summary or not summary.get("style_code"):
            summary = compute_archive_summary(d)

        item = {
            "id": str(d["_id"]),
            "archived_at": d.get("archived_at") or d.get("dispatched_at") or d.get("invoice_generated_at"),
            "po_number": d.get("po_number") or summary.get("po_number") or "",
            "po_id": str(d["po_id"]) if d.get("po_id") else None,
            "style_code": d.get("style_code") or summary.get("style_code") or "",
            "style_id": str(d["style_id"]) if d.get("style_id") else None,
            "color": d.get("color") or summary.get("color") or "",
            "size": str(d.get("size") or ""),
            "quantity": d.get("quantity") or summary.get("total_pairs") or 0,
            "completed_qty": d.get("completed_qty") or d.get("quantity") or summary.get("total_pairs") or 0,
            "rejected_qty": d.get("rejected_qty") or 0,
            "client_name": d.get("client_name") or summary.get("client_name") or "",
            "description": d.get("description") or "",
            "invoice_id": str(d["invoice_id"]) if d.get("invoice_id") else (summary.get("invoice_id") or None),
            "invoice_no": d.get("invoice_no") or "",
            "dispatched_at": d.get("dispatched_at") or summary.get("dispatched_at") or d.get("archived_at") or "",
            "stage": d.get("stage") or "dispatched",
            "delivery_date": d.get("delivery_date") or "",
            "created_at": d.get("created_at") or "",
            "archived": True,
        }
        item.update(summary)
        item["id"] = str(d["_id"])
        item["_id"] = str(d["_id"])
        item["archived"] = True
        if not item.get("total_pairs"):
            item["total_pairs"] = item.get("quantity") or 0
        if not item.get("quantity"):
            item["quantity"] = item.get("total_pairs") or 0
        if not item.get("size"):
            item["size"] = str(d.get("size") or "")
        if not item.get("po_number"):
            item["po_number"] = d.get("po_number") or ""
        if not item.get("style_code"):
            item["style_code"] = d.get("style_code") or ""
        if not item.get("color"):
            item["color"] = d.get("color") or ""
        if not item.get("client_name"):
            item["client_name"] = d.get("client_name") or ""
        if d.get("po_id"):
            item["po_id"] = str(d["po_id"])
        if d.get("style_id"):
            item["style_id"] = str(d["style_id"])
        if d.get("invoice_id"):
            item["invoice_id"] = str(d["invoice_id"])
        if d.get("invoice_no"):
            item["invoice_no"] = d.get("invoice_no")

        results.append(item)

    return {
        "items": results,
        "total": total,
        "page": p_num,
        "page_size": p_size,
        "pages": max(1, (total + p_size - 1) // p_size),
    }


@pos_router.get("/production/archive/{jid}")
async def get_archive_detail(jid: str, request: Request):
    """Return the full job document for a single archived job (lazy-loaded by expand)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    doc = await db.production_jobs.find_one({"_id": oid(jid), "archived": True})
    if not doc:
        raise HTTPException(404, "Archived job not found")
    await _enrich_jobs([doc], db)
    return stringify(doc)



@pos_router.post("/production/jobs/archive")
async def archive_jobs(payload: ArchiveJobsRequest, request: Request):
    """Verify and move production jobs to archive.
    If any job has an invoice_id or belongs to a merged dispatch, automatically includes all
    sibling constituent jobs so that all merged production cards are moved to archive together."""
    u = await _get_user(request)
    require_roles("admin", "manager", "production", "sales")(u)
    db = get_db()

    if not payload.job_ids:
        raise HTTPException(400, "job_ids required")

    target_oids = []
    for jid in payload.job_ids:
        try:
            target_oids.append(oid(jid))
        except HTTPException:
            continue

    if not target_oids:
        raise HTTPException(400, "No valid job IDs provided")

    jobs = await db.production_jobs.find({"_id": {"$in": target_oids}}).to_list(1000)
    if not jobs:
        raise HTTPException(404, "No matching production jobs found")

    # If any job belongs to a merged dispatch (shared invoice_id), include all sibling jobs
    all_job_oids = set(target_oids)
    invoice_ids = [j.get("invoice_id") for j in jobs if j.get("invoice_id")]
    if invoice_ids:
        siblings = await db.production_jobs.find({"invoice_id": {"$in": invoice_ids}}).to_list(1000)
        for s in siblings:
            all_job_oids.add(s["_id"])

    now = now_iso()
    all_oids_list = list(all_job_oids)

    await db.production_jobs.update_many(
        {"_id": {"$in": all_oids_list}},
        {"$set": {
            "archived": True,
            "archived_at": now,
            "stage": "dispatched",
            "invoice_generated_at": now,
            "packing_generated_at": now,
        }}
    )

    # Fetch updated docs to compute per-job archive_summary from real field data
    all_docs_after = await db.production_jobs.find({"_id": {"$in": all_oids_list}}).to_list(1000)
    for doc in all_docs_after:
        doc_copy = dict(doc)
        doc_copy.setdefault("archived_at", now)
        doc_copy.setdefault("invoice_generated_at", now)
        doc_copy.setdefault("packing_generated_at", now)
        summary = compute_archive_summary(doc_copy)
        await db.production_jobs.update_one(
            {"_id": doc["_id"]},
            {"$set": {"archive_summary": summary}, "$push": {"history": {
                "stage": "archived",
                "at": now,
                "by": u.get("email", "system"),
                "notes": "Verified and moved to archive",
            }}}
        )

    return {
        "status": "success",
        "message": f"Successfully moved {len(all_oids_list)} card(s) to archive",
        "archived_count": len(all_oids_list),
        "job_ids": [str(o) for o in all_oids_list],
    }


@pos_router.patch("/production/jobs/{jid}")
async def update_job(jid: str, payload: ProductionStageUpdate, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = getattr(request.app, "mongodb", None) or get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Not found")
    
    from routes.materials import _auto_consume_inventory

    # Material requirement gate before moving OUT of procurement stage
    if payload.stage is not None and job.get("stage") == "procurement" and payload.stage != "procurement":
        style = None
        if job.get("style_id") and ObjectId.is_valid(str(job["style_id"])):
            style = await db.styles.find_one({"_id": oid(job["style_id"])})
        if not style:
            style = await db.styles.find_one({"code": job.get("style_code")})
        if not style or not style.get("bom"):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot move out of Procurement: Style '{job.get('style_code')}' has no BOM defined in Style Master. Please configure BOM in Styles Master first."
            )
        
        if not job.get("inventory_consumed"):
            try:
                consumed = await _auto_consume_inventory(job, u["email"], db=db)
                refreshed_job = await db.production_jobs.find_one({"_id": oid(jid)})
                if refreshed_job and refreshed_job.get("inventory_consume_error"):
                    err = refreshed_job.get("inventory_consume_error")
                    raise HTTPException(
                        status_code=400,
                        detail=f"Cannot move out of Procurement: Material requirement / inventory consumption failed — {err}"
                    )
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot move out of Procurement: Material requirement failed — {str(e)}"
                )

    # Generalized parallel-completion merge gates (lasting, sole_pasting)
    if payload.stage:
        allowed, gate_err = check_merge_gates(
            target_stage=payload.stage,
            component_tracks=job.get("component_tracks"),
            component_specs=job.get("component_specs"),
            fallback_components=job.get("components"),
        )
        if not allowed:
            raise HTTPException(status_code=400, detail=gate_err)

    update = {"updated_at": now_iso()}
    if getattr(payload, "planning_notes", None) is not None:
        update["planning_notes"] = payload.planning_notes
    if getattr(payload, "material_vendor_allocations", None) is not None:
        update["material_vendor_allocations"] = payload.material_vendor_allocations
    if getattr(payload, "outside_labour", None) is not None:
        update["outside_labour"] = payload.outside_labour

    if payload.stage is not None and job.get("stage") != payload.stage:
        try:
            curr_idx = PRODUCTION_STAGES.index(job.get("stage", "procurement"))
            target_idx = PRODUCTION_STAGES.index(payload.stage)
        except ValueError:
            curr_idx = 0
            target_idx = 0
            
        user_roles = u.get("roles", [u.get("role")] if u.get("role") else [])
        is_production_only = "production" in user_roles and not any(r in user_roles for r in ["admin", "manager"])
        if is_production_only and abs(target_idx - curr_idx) > 1 and not getattr(payload, "confirm_skip", False):
            raise HTTPException(
                status_code=400,
                detail="Skipping stages requires explicit confirmation. Please confirm stage skip."
            )
            
        durations = await _get_stage_durations(db=db)
        entered = now_iso()
        hours = float(durations.get(payload.stage, 24))
        prev_stage = job.get("stage")
        if prev_stage and prev_stage != payload.stage:
            update[f"assignments.{prev_stage}.status"] = "completed"
            if not (job.get("assignments") or {}).get(prev_stage, {}).get("completed_at"):
                update[f"assignments.{prev_stage}.completed_at"] = entered
        update["stage"] = payload.stage
        update["stage_entered_at"] = entered
        update["stage_deadline"] = _compute_deadline(entered, hours) if payload.stage != "dispatched" else None
        
    if payload.completed_qty is not None:
        update["completed_qty"] = payload.completed_qty
        curr_stage = payload.stage if payload.stage else job.get("stage")
        asgn = (job.get("assignments") or {}).get(curr_stage) or {}
        if asgn.get("worker_id"):
            w_rate = asgn.get("rate_per_pair")
            if w_rate is None:
                w_doc = await db.workers.find_one({"_id": oid(asgn["worker_id"])})
                w_rate = float(w_doc.get("rate_per_pair", 0) or 0) if w_doc else 0.0
            else:
                w_rate = float(w_rate or 0)
            completed_by = {
                "worker_id": str(asgn["worker_id"]),
                "worker_name": asgn.get("worker_name", ""),
                "rate_per_pair": w_rate,
                "at": now_iso(),
            }
            update["completed_by"] = completed_by
            update[f"assignments.{curr_stage}.completed_by"] = completed_by
            update[f"assignments.{curr_stage}.completed_qty"] = payload.completed_qty
            update[f"assignments.{curr_stage}.completed_at"] = now_iso()
            if payload.completed_qty >= int(job.get("quantity") or 0) or payload.qc_pass:
                update[f"assignments.{curr_stage}.status"] = "completed"
        elif payload.completed_qty >= int(job.get("quantity") or 0) or payload.qc_pass:
            if curr_stage:
                update[f"assignments.{curr_stage}.status"] = "completed"
                update[f"assignments.{curr_stage}.completed_at"] = now_iso()
    if payload.rejected_qty is not None:
        update["rejected_qty"] = payload.rejected_qty
    if payload.qc_pass is not None:
        update["qc_pass"] = payload.qc_pass
    history_entry = {
        "stage": payload.stage or job.get("stage"), "at": now_iso(), "by": u["email"],
        "notes": payload.notes or ("Updated planning notes" if getattr(payload, "planning_notes", None) is not None else ""),
        "qc_pass": payload.qc_pass, "rejected_qty": payload.rejected_qty,
        "completed_qty": payload.completed_qty,
        "completed_by": update.get("completed_by"),
    }
    mongo_update: dict = {"$set": update, "$push": {"history": history_entry}}
    if payload.stage is not None and job.get("stage") != payload.stage:
        mongo_update["$unset"] = {"ready_for_pickup": ""}
    await db.production_jobs.update_one({"_id": oid(jid)}, mongo_update)
    return stringify(await db.production_jobs.find_one({"_id": oid(jid)}))


@pos_router.patch("/production/jobs/{jid}/components")
async def update_job_components(jid: str, payload: ComponentUpdate, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Not found")
    comps = job.get("components") or {"upper_done": False, "bottom_done": False, "sole_done": False}
    assignments = job.get("assignments") or {}
    outside_items = job.get("outside_labour") or []

    def _has_karigar_for_comp(c_key: str) -> bool:
        if (assignments.get(c_key) or {}).get("worker_id"):
            return True
        if any(
            k.startswith(f"{c_key}.") and (v or {}).get("worker_id")
            for k, v in assignments.items()
        ):
            return True
        if any((ol or {}).get("component") == c_key and (ol or {}).get("vendor_id") for ol in outside_items):
            return True
        return False

    for k in ("upper_done", "bottom_done", "sole_done"):
        v = getattr(payload, k)
        if v is not None:
            comp_name = k.replace("_done", "")
            if bool(v) and comp_name in ("upper", "bottom") and not _has_karigar_for_comp(comp_name):
                raise HTTPException(
                    400,
                    f"Cannot mark {comp_name.title()} as Ready without assigning a Karigar first.",
                )
            comps[k] = bool(v)

    tracks = dict(job.get("component_tracks") or {})
    specs_comps = (job.get("component_specs") or {}).get("components") or {}

    if "upper_done" in comps:
        if "upper" in tracks:
            if comps["upper_done"]:
                tracks["upper"]["status"] = "ready"
                tracks["upper"]["current_stage"] = "ready"
            else:
                stages = specs_comps.get("upper", {}).get("stages") or ["cutting"]
                tracks["upper"]["status"] = "in_progress"
                tracks["upper"]["current_stage"] = stages[0]
                tracks["upper"]["stages_completed"] = []
    if "bottom_done" in comps:
        if "bottom" in tracks:
            if comps["bottom_done"]:
                tracks["bottom"]["status"] = "ready"
                tracks["bottom"]["current_stage"] = "ready"
            else:
                stages = specs_comps.get("bottom", {}).get("stages") or ["cutting"]
                tracks["bottom"]["status"] = "in_progress"
                tracks["bottom"]["current_stage"] = stages[0]
                tracks["bottom"]["stages_completed"] = []
    if "sole_done" in comps:
        if "sole" in tracks:
            if comps["sole_done"]:
                tracks["sole"]["status"] = "ready"
                tracks["sole"]["current_stage"] = "ready"
            else:
                stages = specs_comps.get("sole", {}).get("stages") or []
                tracks["sole"]["status"] = "ready" if not stages else "in_progress"
                tracks["sole"]["current_stage"] = "ready" if not stages else stages[0]
                tracks["sole"]["stages_completed"] = []

    update_doc = {"components": comps, "updated_at": now_iso()}
    if tracks:
        update_doc["component_tracks"] = tracks

    await db.production_jobs.update_one(
        {"_id": oid(jid)},
        {"$set": update_doc,
         "$push": {"history": {"event": "component_update", "components": comps,
                               "at": now_iso(), "by": u["email"], "notes": payload.notes or ""}}}
    )
    return stringify(await db.production_jobs.find_one({"_id": oid(jid)}))


@pos_router.patch("/production/jobs/{jid}/component-stage")
async def update_job_component_stage(jid: str, payload: ComponentStageUpdate, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Not found")

    comp = payload.component
    stage = payload.stage
    composite_stage = f"{comp}.{stage}"

    specs = job.get("component_specs")
    tracks = job.get("component_tracks")
    
    if not specs or not tracks:
        style_doc = None
        if job.get("style_id"):
            style_doc = await db.styles.find_one({"_id": oid(job["style_id"])})
        elif job.get("style_code"):
            style_doc = await db.styles.find_one({"code": job["style_code"]})
        specs = derive_component_specs(style_doc or {}, job.get("color"))
        tracks = init_component_tracks(specs)

    comp_spec = (specs.get("components") or {}).get(comp)
    if not comp_spec:
        raise HTTPException(400, f"Component '{comp}' is not active for this job")

    stages_list = comp_spec.get("stages") or []
    if stage not in stages_list and stage != "ready":
        raise HTTPException(400, f"Stage '{stage}' is not a valid stage for component '{comp}'. Valid stages: {stages_list}")

    track = tracks.get(comp) or {"current_stage": stage, "status": "in_progress", "stages_completed": []}
    completed_stages = list(track.get("stages_completed") or [])
    if stage not in completed_stages:
        completed_stages.append(stage)
    track["stages_completed"] = completed_stages

    stage_idx = stages_list.index(stage) if stage in stages_list else -1
    if stage_idx >= 0 and stage_idx + 1 < len(stages_list):
        track["current_stage"] = stages_list[stage_idx + 1]
        track["status"] = "in_progress"
    else:
        # Marking component Ready: require karigar assignment for upper/bottom
        if comp in ("upper", "bottom"):
            asgns = job.get("assignments") or {}
            ols = job.get("outside_labour") or []
            has_worker = bool(
                (asgns.get(comp) or {}).get("worker_id")
                or any(k.startswith(f"{comp}.") and (v or {}).get("worker_id") for k, v in asgns.items())
                or any((ol or {}).get("component") == comp and (ol or {}).get("vendor_id") for ol in ols)
                or payload.worker_id
            )
            if not has_worker:
                raise HTTPException(
                    400,
                    f"Cannot mark {comp.title()} as Ready without assigning a Karigar first.",
                )
        track["current_stage"] = "ready"
        track["status"] = "ready"
    tracks[comp] = track

    legacy_comps = dict(job.get("components") or {})
    if comp == "upper":
        legacy_comps["upper_done"] = (track["status"] == "ready")
    elif comp == "bottom":
        legacy_comps["bottom_done"] = (track["status"] == "ready")
    elif comp == "sole":
        legacy_comps["sole_done"] = (track["status"] == "ready")

    completed_qty = payload.completed_qty if payload.completed_qty is not None else int(job.get("quantity") or 0)
    asgn = (job.get("assignments") or {}).get(composite_stage) or (job.get("assignments") or {}).get(stage) or {}
    wid = payload.worker_id or asgn.get("worker_id")
    completed_by = None
    update_dict = {
        "component_tracks": tracks,
        "component_specs": specs,
        "components": legacy_comps,
        "updated_at": now_iso(),
    }

    if wid:
        w_doc = await db.workers.find_one({"_id": oid(wid)})
        w_name = w_doc.get("name", "") if w_doc else asgn.get("worker_name", "")
        w_rate = asgn.get("rate_per_pair")
        if w_rate is None and w_doc:
            w_rate = float(w_doc.get("rate_per_pair", 0) or 0)
        else:
            w_rate = float(w_rate or 0)

        completed_by = {
            "worker_id": str(wid),
            "worker_name": w_name,
            "rate_per_pair": w_rate,
            "at": now_iso(),
        }
        assignments = dict(job.get("assignments") or {})
        assignments[composite_stage] = {
            "worker_id": str(wid),
            "worker_name": w_name,
            "rate_per_pair": w_rate,
            "completed_by": completed_by,
            "completed_qty": completed_qty,
            "completed_at": now_iso(),
        }
        update_dict["assignments"] = assignments

    history_entry = {
        "stage": composite_stage,
        "component": comp,
        "component_stage": stage,
        "at": now_iso(),
        "by": u["email"],
        "notes": payload.notes or f"Completed {comp} stage {stage}",
        "completed_qty": completed_qty,
        "completed_by": completed_by,
    }

    await db.production_jobs.update_one(
        {"_id": oid(jid)},
        {"$set": update_dict, "$push": {"history": history_entry}}
    )

    return stringify(await db.production_jobs.find_one({"_id": oid(jid)}))


@pos_router.patch("/production/jobs/{jid}/assignment")
async def update_job_assignment(jid: str, payload: AssignmentUpdate, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Not found")
    assignments = job.get("assignments") or {}
    prev_asgn = assignments.get(payload.role) or {}
    if payload.worker_id:
        worker = await db.workers.find_one({"_id": oid(payload.worker_id)})
        if not worker:
            raise HTTPException(404, "Worker not found")
        rate = payload.rate_per_pair if payload.rate_per_pair is not None else worker.get("rate_per_pair", 0)
        new_asgn = {
            "worker_id": payload.worker_id,
            "worker_name": worker.get("name", ""),
            "rate_per_pair": float(rate or 0),
        }
        if prev_asgn.get("completed_by"):
            new_asgn["completed_by"] = prev_asgn["completed_by"]
        if prev_asgn.get("completed_qty") is not None:
            new_asgn["completed_qty"] = prev_asgn["completed_qty"]
        if prev_asgn.get("completed_at"):
            new_asgn["completed_at"] = prev_asgn["completed_at"]
        assignments[payload.role] = new_asgn
    else:
        assignments.pop(payload.role, None)
    await db.production_jobs.update_one(
        {"_id": oid(jid)},
        {"$set": {"assignments": assignments, "updated_at": now_iso()},
         "$push": {"history": {"event": "assignment_update", "role": payload.role,
                               "worker_id": payload.worker_id,
                               "worker_name": assignments.get(payload.role, {}).get("worker_name", ""),
                               "rate_per_pair": assignments.get(payload.role, {}).get("rate_per_pair"),
                               "at": now_iso(), "by": u["email"]}}}
    )
    return stringify(await db.production_jobs.find_one({"_id": oid(jid)}))
 
 
@pos_router.patch("/production/jobs/{jid}/sub-task-assignment")
async def update_sub_task_assignment(jid: str, payload: SubTaskAssignment, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Job not found")

    job_ids = payload.job_ids if payload.job_ids else [jid]
    comp = payload.component
    substage = payload.substage
    role_key = f"{comp}.{substage}"

    if comp == "sole":
        specs = job.get("component_specs") or {}
        style_doc = None
        if job.get("style_id"):
            style_doc = await db.styles.find_one({"_id": oid(job["style_id"])})
        elif job.get("style_code"):
            style_doc = await db.styles.find_one({"code": job["style_code"]})
        if not specs or "sole" not in (specs.get("components") or {}):
            specs = derive_component_specs(style_doc or {}, job.get("color"))
        sole_spec = (specs.get("components") or {}).get("sole") or {}
        is_ready = (
            sole_spec.get("is_ready_to_use") or
            (style_doc and bool(style_doc.get("sole_ready_to_use") or style_doc.get("ready_to_use_sole") or style_doc.get("sole_type") == "ready_to_use")) or
            (len(sole_spec.get("stages") or []) == 0 and sole_spec.get("ready_if_empty", True))
        )
        if is_ready:
            raise HTTPException(400, "Sub-task assignment is disabled for ready-to-use sole")

    worker_name = ""
    worker_rate = payload.rate_per_pair
    if payload.worker_id:
        w_doc = await db.workers.find_one({"_id": oid(payload.worker_id)})
        if not w_doc:
            raise HTTPException(404, "Worker not found")
        worker_name = w_doc.get("name", "")
        if worker_rate is None:
            worker_rate = float(w_doc.get("rate_per_pair", 0) or 0)
        else:
            worker_rate = float(worker_rate or 0)

    for target_jid in job_ids:
        j_doc = await db.production_jobs.find_one({"_id": oid(target_jid)})
        if not j_doc:
            continue
        assignments = dict(j_doc.get("assignments") or {})
        prev_asgn = assignments.get(role_key) or {}
        if payload.worker_id:
            assignments[role_key] = {
                "worker_id": str(payload.worker_id),
                "worker_name": worker_name,
                "rate_per_pair": worker_rate,
                "assigned_at": now_iso(),
                "completed_qty": prev_asgn.get("completed_qty"),
                "completed_by": prev_asgn.get("completed_by"),
                "completed_at": prev_asgn.get("completed_at"),
            }
        else:
            assignments.pop(role_key, None)

        history_entry = {
            "stage": role_key,
            "role": role_key,
            "component": comp,
            "substage": substage,
            "event": "subtask_assignment",
            "worker_id": str(payload.worker_id) if payload.worker_id else None,
            "worker_name": worker_name,
            "rate_per_pair": worker_rate,
            "at": now_iso(),
            "by": u.get("email", ""),
        }
        await db.production_jobs.update_one(
            {"_id": oid(target_jid)},
            {"$set": {"assignments": assignments, "updated_at": now_iso()},
             "$push": {"history": history_entry}}
        )

    updated_job = await db.production_jobs.find_one({"_id": oid(jid)})
    return stringify(updated_job)


@pos_router.post("/production/jobs/{jid}/components/{component}/bulk-assign")
async def bulk_assign_component(jid: str, component: str, payload: ComponentBulkAssign, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Job not found")

    if component == "sole":
        specs = job.get("component_specs") or {}
        style_doc = None
        if job.get("style_id"):
            style_doc = await db.styles.find_one({"_id": oid(job["style_id"])})
        elif job.get("style_code"):
            style_doc = await db.styles.find_one({"code": job["style_code"]})
        if not specs or "sole" not in (specs.get("components") or {}):
            specs = derive_component_specs(style_doc or {}, job.get("color"))
        sole_spec = (specs.get("components") or {}).get("sole") or {}
        is_ready = (
            sole_spec.get("is_ready_to_use") or
            (style_doc and bool(style_doc.get("sole_ready_to_use") or style_doc.get("ready_to_use_sole") or style_doc.get("sole_type") == "ready_to_use")) or
            (len(sole_spec.get("stages") or []) == 0 and sole_spec.get("ready_if_empty", True))
        )
        if is_ready:
            raise HTTPException(400, "Sub-task assignment is disabled for ready-to-use sole")

    w_doc = await db.workers.find_one({"_id": oid(payload.worker_id)})
    if not w_doc:
        raise HTTPException(404, "Worker not found")
    worker_name = w_doc.get("name", "")
    worker_rate = payload.rate_per_pair
    if worker_rate is None:
        worker_rate = float(w_doc.get("rate_per_pair", 0) or 0)
    else:
        worker_rate = float(worker_rate or 0)

    job_ids = payload.job_ids if payload.job_ids else [jid]

    for target_jid in job_ids:
        j_doc = await db.production_jobs.find_one({"_id": oid(target_jid)})
        if not j_doc:
            continue
        assignments = dict(j_doc.get("assignments") or {})
        assignments[component] = {
            "worker_id": str(payload.worker_id),
            "worker_name": worker_name,
            "rate_per_pair": worker_rate,
            "assigned_at": now_iso(),
        }

        specs = j_doc.get("component_specs")
        if not specs:
            style_doc = None
            if j_doc.get("style_id"):
                style_doc = await db.styles.find_one({"_id": oid(j_doc["style_id"])})
            elif j_doc.get("style_code"):
                style_doc = await db.styles.find_one({"code": j_doc["style_code"]})
            specs = derive_component_specs(style_doc or {}, j_doc.get("color"))

        comp_spec = (specs.get("components") or {}).get(component) or {}
        if "stages" in comp_spec and comp_spec["stages"] is not None:
            stages_list = comp_spec["stages"]
        elif component == "upper":
            stages_list = ["cutting", "stitching", "folding", "attachment"]
        elif component == "bottom":
            stages_list = ["cutting", "stitching", "stamping"]
        else:
            stages_list = []

        if getattr(payload, "apply_to_subtasks", False):
            for st in stages_list:
                role_key = f"{component}.{st}"
                prev_asgn = assignments.get(role_key) or {}
                if payload.overwrite or not prev_asgn.get("worker_id"):
                    assignments[role_key] = {
                        "worker_id": str(payload.worker_id),
                        "worker_name": worker_name,
                        "rate_per_pair": worker_rate,
                        "assigned_at": now_iso(),
                        "completed_qty": prev_asgn.get("completed_qty"),
                        "completed_by": prev_asgn.get("completed_by"),
                        "completed_at": prev_asgn.get("completed_at"),
                    }

        history_entry = {
            "stage": component,
            "role": component,
            "component": component,
            "event": "component_bulk_assignment",
            "worker_id": str(payload.worker_id),
            "worker_name": worker_name,
            "rate_per_pair": worker_rate,
            "overwrite": payload.overwrite,
            "at": now_iso(),
            "by": u.get("email", ""),
        }
        await db.production_jobs.update_one(
            {"_id": oid(target_jid)},
            {"$set": {"assignments": assignments, "updated_at": now_iso()},
             "$push": {"history": history_entry}}
        )

    updated_job = await db.production_jobs.find_one({"_id": oid(jid)})
    return stringify(updated_job)


@pos_router.patch("/production/jobs/{jid}/outside-labour")
async def update_job_outside_labour(jid: str, payload: Dict[str, Any], request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    items = payload.get("outside_labour", [])

    # Validate vendors
    import uuid
    validated_items = []
    for it in items:
        it_dict = dict(it)
        if not it_dict.get("id"):
            it_dict["id"] = uuid.uuid4().hex[:12]
        vid = it_dict.get("vendor_id")
        vname = it_dict.get("vendor") or it_dict.get("vendor_name")
        vendor = None
        if vid:
            try:
                vendor = await db.vendors.find_one({"_id": oid(vid)})
            except Exception:
                pass
        if not vendor and vname:
            vendor = await db.vendors.find_one({"name": vname.strip()})

        if not vendor and (vid or vname):
            raise HTTPException(400, f"Vendor '{vname or vid}' not registered in Vendor Master. Please select an existing vendor.")

        if vendor:
            it_dict["vendor_id"] = str(vendor["_id"])
            it_dict["vendor_name"] = vendor.get("name", "")
            it_dict["vendor"] = vendor.get("name", "")
        validated_items.append(it_dict)

    await db.production_jobs.update_one(
        {"_id": oid(jid)},
        {"$set": {"outside_labour": validated_items, "updated_at": now_iso()}}
    )
    return {"status": "ok", "outside_labour": validated_items}


@pos_router.post("/production/job-groups/outside-labour")
async def update_group_outside_labour(payload: Dict[str, Any], request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job_ids = payload.get("job_ids", [])
    items = payload.get("outside_labour", [])

    import uuid
    validated_items = []
    for it in items:
        it_dict = dict(it)
        if not it_dict.get("id"):
            it_dict["id"] = uuid.uuid4().hex[:12]
        vid = it_dict.get("vendor_id")
        vname = it_dict.get("vendor") or it_dict.get("vendor_name")
        vendor = None
        if vid:
            try:
                vendor = await db.vendors.find_one({"_id": oid(vid)})
            except Exception:
                pass
        if not vendor and vname:
            vendor = await db.vendors.find_one({"name": vname.strip()})

        if not vendor and (vid or vname):
            raise HTTPException(400, f"Vendor '{vname or vid}' not registered in Vendor Master. Please select an existing vendor.")

        if vendor:
            it_dict["vendor_id"] = str(vendor["_id"])
            it_dict["vendor_name"] = vendor.get("name", "")
            it_dict["vendor"] = vendor.get("name", "")
        validated_items.append(it_dict)

    if job_ids:
        await db.production_jobs.update_many(
            {"_id": {"$in": [oid(jid) for jid in job_ids]}},
            {"$set": {"outside_labour": validated_items, "updated_at": now_iso()}}
        )
    return {"status": "ok", "count": len(job_ids), "outside_labour": validated_items}


@pos_router.post("/production/jobs/{jid}/outside-labour/{item_id}/complete")
async def complete_job_outside_labour(jid: str, item_id: str, payload: Dict[str, Any], request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Job not found")

    items = list(job.get("outside_labour") or [])
    target_idx = None
    for idx, it in enumerate(items):
        if str(it.get("id")) == str(item_id) or str(it.get("name")) == str(item_id):
            target_idx = idx
            break

    if target_idx is None:
        raise HTTPException(404, "Outside labour item not found")

    target_item = dict(items[target_idx])
    if target_item.get("completed"):
        return {"status": "ok", "message": "Already completed", "outside_labour": items}

    vendor = None
    if target_item.get("vendor_id"):
        try:
            vendor = await db.vendors.find_one({"_id": oid(target_item["vendor_id"])})
        except Exception:
            pass
    if not vendor and target_item.get("vendor"):
        vendor = await db.vendors.find_one({"name": target_item["vendor"]})

    if not vendor:
        raise HTTPException(400, "Vendor not found in vendor master. Cannot complete outside work without a registered vendor.")

    rate = float(target_item.get("rate") or 0)
    qty = float(payload.get("completed_qty") or target_item.get("qty") or job.get("quantity") or 0)
    total_amount = round(rate * qty, 2)

    bill_no = f"VPO-OUTSIDE-{datetime.now().strftime('%Y%m%d%H%M%S')}-{item_id[:6]}"
    bill_doc = {
        "bill_no": bill_no,
        "po_number": bill_no,
        "vendor_id": str(vendor["_id"]),
        "vendor_name": vendor.get("name", ""),
        "bill_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "total_amount": total_amount,
        "amount": total_amount,
        "subtotal": total_amount,
        "status": "pending",
        "paid_amount": 0.0,
        "type": "outside_labour",
        "description": f"Outside Labour: {target_item.get('name') or target_item.get('substage')} for {job.get('po_number')} ({job.get('style_code')})",
        "source_job_id": jid,
        "component": target_item.get("component"),
        "substage": target_item.get("substage"),
        "rate": rate,
        "created_at": now_iso(),
        "line_items": [{
            "material_id": f"outside_{target_item.get('component')}_{target_item.get('substage') or 'work'}",
            "material_name": f"Outside Labour: {target_item.get('name') or target_item.get('substage')}",
            "quantity": qty,
            "rate": rate,
            "amount": total_amount,
            "received_quantity": qty,
        }],
    }
    bill_res = await db.vendor_purchase_orders.insert_one(bill_doc)
    bill_doc["_id"] = bill_res.inserted_id
    try:
        await db.vendor_pos.insert_one(dict(bill_doc))
    except Exception:
        pass

    # Sync to Supabase AP vendor bills (resilient with outbox)
    try:
        import json
        from bson import json_util
        from services.supabase_vendor_bill_service import sync_vendor_po_to_supabase
        
        clean_bill = json.loads(json_util.dumps(bill_doc))
        clean_vendor = json.loads(json_util.dumps(vendor)) if vendor else None
        
        evt_res = await db.outbox_events.insert_one({
            "type": "vendor_bill_created",
            "collection": "vendor_purchase_orders",
            "doc_id": str(bill_res.inserted_id),
            "payload": {
                "po_doc": clean_bill,
                "vendor_doc": clean_vendor,
            },
            "status": "pending",
            "retries": 0,
            "created_at": now_iso(),
            "updated_at": now_iso()
        })
        
        sync_res = sync_vendor_po_to_supabase(bill_doc, vendor)
        if sync_res:
            await db.outbox_events.update_one(
                {"_id": evt_res.inserted_id},
                {"$set": {"status": "processed", "processed_at": now_iso(), "updated_at": now_iso()}}
            )
    except Exception as e:
        log.warning("Supabase AP vendor bill sync failed (queued in outbox): %s", e)


    target_item["completed"] = True
    target_item["completed_at"] = now_iso()
    target_item["completed_qty"] = qty
    target_item["vendor_bill_id"] = str(bill_res.inserted_id)
    target_item["vendor_bill_no"] = bill_no
    items[target_idx] = target_item

    await db.production_jobs.update_one(
        {"_id": oid(jid)},
        {"$set": {"outside_labour": items, "updated_at": now_iso()}}
    )
    return {"status": "ok", "completed_item": target_item, "outside_labour": items, "vendor_bill_id": str(bill_res.inserted_id)}


@pos_router.patch("/production/jobs/{jid}/quantity")
async def update_job_quantity(jid: str, payload: QuantityUpdate, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job = await db.production_jobs.find_one({"_id": oid(jid)})
    if not job:
        raise HTTPException(404, "Not found")
    update = {"updated_at": now_iso()}
    old_qty = job.get("quantity", 0)
    if payload.quantity is not None:
        update["quantity"] = int(payload.quantity)
    if payload.completed_qty is not None:
        update["completed_qty"] = int(payload.completed_qty)
        curr_stage = job.get("stage")
        asgn = (job.get("assignments") or {}).get(curr_stage) or {}
        if asgn.get("worker_id"):
            w_rate = asgn.get("rate_per_pair")
            if w_rate is None:
                w_doc = await db.workers.find_one({"_id": oid(asgn["worker_id"])})
                w_rate = float(w_doc.get("rate_per_pair", 0) or 0) if w_doc else 0.0
            else:
                w_rate = float(w_rate or 0)
            completed_by = {
                "worker_id": str(asgn["worker_id"]),
                "worker_name": asgn.get("worker_name", ""),
                "rate_per_pair": w_rate,
                "at": now_iso(),
            }
            update["completed_by"] = completed_by
            update[f"assignments.{curr_stage}.completed_by"] = completed_by
            update[f"assignments.{curr_stage}.completed_qty"] = int(payload.completed_qty)
            update[f"assignments.{curr_stage}.completed_at"] = now_iso()
    if payload.rejected_qty is not None:
        update["rejected_qty"] = int(payload.rejected_qty)
    history_entry = {
        "event": "quantity_update", "old_quantity": old_qty,
        "new_quantity": update.get("quantity", old_qty),
        "completed_qty": update.get("completed_qty"),
        "rejected_qty": update.get("rejected_qty"),
        "completed_by": update.get("completed_by"),
        "reason": payload.reason or "",
        "at": now_iso(), "by": u["email"],
    }
    await db.production_jobs.update_one(
        {"_id": oid(jid)}, {"$set": update, "$push": {"history": history_entry}}
    )
    return stringify(await db.production_jobs.find_one({"_id": oid(jid)}))


@pos_router.post("/production/bulk-assign")
async def bulk_assign(payload: BulkAssign, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    if not payload.job_ids:
        raise HTTPException(400, "job_ids required")
    worker_name = ""
    rate = float(payload.rate_per_pair or 0)
    if payload.worker_id:
        w = await db.workers.find_one({"_id": oid(payload.worker_id)})
        if not w:
            raise HTTPException(404, "Worker not found")
        worker_name = w.get("name", "")
        if payload.rate_per_pair is None:
            rate = float(w.get("rate_per_pair", 0) or 0)

    obj_ids = []
    for jid in payload.job_ids:
        try:
            obj_ids.append(oid(jid))
        except HTTPException:
            continue
    jobs = await db.production_jobs.find({"_id": {"$in": obj_ids}}).to_list(2000)
    affected = 0
    for j in jobs:
        assignments = j.get("assignments") or {}
        prev_asgn = assignments.get(payload.role) or {}
        if payload.worker_id:
            new_asgn = {
                "worker_id": payload.worker_id,
                "worker_name": worker_name,
                "rate_per_pair": rate,
            }
            if prev_asgn.get("completed_by"):
                new_asgn["completed_by"] = prev_asgn["completed_by"]
            if prev_asgn.get("completed_qty") is not None:
                new_asgn["completed_qty"] = prev_asgn["completed_qty"]
            if prev_asgn.get("completed_at"):
                new_asgn["completed_at"] = prev_asgn["completed_at"]
            assignments[payload.role] = new_asgn
        else:
            assignments.pop(payload.role, None)
        await db.production_jobs.update_one(
            {"_id": j["_id"]},
            {"$set": {"assignments": assignments, "updated_at": now_iso()},
             "$push": {"history": {"event": "bulk_assignment", "role": payload.role,
                                   "worker_id": payload.worker_id, "worker_name": worker_name,
                                   "rate_per_pair": rate,
                                   "at": now_iso(), "by": u["email"]}}}
        )
        affected += 1
    return {"affected": affected, "role": payload.role, "worker_id": payload.worker_id, "worker_name": worker_name, "rate_per_pair": rate}


def extract_role_completions(j: dict, role: str, worker_map: dict) -> list[dict]:
    """
    Extracts all completion slices for a specific role on a job `j`.
    Attributes each slice of completed work to the worker who actually did it at that moment.
    If multiple completions/reassignments occurred, splits earnings proportionally across historical assignees.
    Falls back to current assignment attribution for legacy records without completed_by data.
    """
    hist = j.get("history") or []
    role_milestones = []
    for h in hist:
        if not isinstance(h, dict):
            continue
        h_role = h.get("role") or (h.get("stage") if h.get("stage") not in ("dispatched", "completed", "procurement") else None)
        if h_role != role:
            continue

        c_qty = h.get("completed_qty")
        if c_qty is None or int(c_qty) <= 0:
            continue

        c_by = h.get("completed_by")
        if not c_by or not isinstance(c_by, dict) or not c_by.get("worker_id"):
            if h.get("worker_id"):
                c_by = {
                    "worker_id": str(h["worker_id"]),
                    "worker_name": h.get("worker_name", ""),
                    "rate_per_pair": h.get("rate_per_pair"),
                    "at": h.get("at", ""),
                }

        if c_by and isinstance(c_by, dict) and c_by.get("worker_id"):
            role_milestones.append({
                "qty": int(c_qty),
                "completed_by": c_by,
                "at": h.get("at") or "",
            })

    # Sort milestones chronologically
    role_milestones.sort(key=lambda m: (m["at"], m["qty"]))

    completions = []
    prev_qty = 0
    if role_milestones:
        for m in role_milestones:
            q = m["qty"]
            delta = q - prev_qty
            if delta > 0:
                c_by = m["completed_by"]
                wid = str(c_by["worker_id"])
                if c_by.get("rate_per_pair") is not None:
                    rate = float(c_by["rate_per_pair"] or 0)
                else:
                    rate = float(worker_map.get(wid, {}).get("rate_per_pair", 0) or 0)
                completions.append({
                    "worker_id": wid,
                    "pairs": delta,
                    "rate": rate,
                    "at": m["at"],
                })
                prev_qty = q

        # Check if total completed_qty recorded on assignments/job exceeds the milestones
        a = (j.get("assignments") or {}).get(role) or {}
        if isinstance(a, str):
            a = {"worker_id": a}
        elif not isinstance(a, dict):
            a = {}
        rfp = j.get("ready_for_pickup") or {}

        target_qty = prev_qty
        if a.get("completed_qty") is not None and int(a.get("completed_qty", 0) or 0) > prev_qty:
            target_qty = int(a["completed_qty"])
        elif rfp.get("role") == role and int(rfp.get("completed_qty", 0) or 0) > prev_qty:
            target_qty = int(rfp["completed_qty"])
        elif j.get("stage") == role and int(j.get("completed_qty", 0) or 0) > prev_qty:
            target_qty = int(j["completed_qty"])
        elif j.get("stage") == "dispatched" and int(j.get("quantity", 0) or 0) > prev_qty:
            target_qty = int(j["quantity"])

        if target_qty > prev_qty:
            delta = target_qty - prev_qty
            curr_c_by = a.get("completed_by")
            if not curr_c_by and rfp.get("role") == role and rfp.get("completed_by"):
                curr_c_by = rfp.get("completed_by")
            if not curr_c_by and j.get("stage") == role and isinstance(j.get("completed_by"), dict):
                curr_c_by = j.get("completed_by")

            wid = str(curr_c_by.get("worker_id")) if (curr_c_by and curr_c_by.get("worker_id")) else (str(a.get("worker_id")) if a.get("worker_id") else None)
            if wid:
                if curr_c_by and curr_c_by.get("rate_per_pair") is not None:
                    rate = float(curr_c_by["rate_per_pair"] or 0)
                elif a.get("rate_per_pair") is not None:
                    rate = float(a.get("rate_per_pair") or 0)
                else:
                    rate = float(worker_map.get(wid, {}).get("rate_per_pair", 0) or 0)
                at_val = (curr_c_by.get("at") if curr_c_by else (j.get("updated_at") or j.get("created_at") or ""))
                completions.append({
                    "worker_id": wid,
                    "pairs": delta,
                    "rate": rate,
                    "at": at_val,
                })
        return completions

    # Fallback when no history completion milestones exist (e.g. single snapshot or legacy jobs)
    a = (j.get("assignments") or {}).get(role) or {}
    if isinstance(a, str):
        a = {"worker_id": a}
    elif not isinstance(a, dict):
        a = {}
    rfp = j.get("ready_for_pickup") or {}
    c_by = a.get("completed_by")
    if not c_by and rfp.get("role") == role and rfp.get("completed_by"):
        c_by = rfp.get("completed_by")
    if not c_by and j.get("stage") == role and isinstance(j.get("completed_by"), dict):
        c_by = j.get("completed_by")

    wid = str(c_by.get("worker_id")) if (c_by and c_by.get("worker_id")) else (str(a.get("worker_id")) if a.get("worker_id") else None)
    if not wid:
        return []

    role_comp = a.get("completed_qty")
    if role_comp is None or role_comp == 0:
        if rfp.get("worker_id") == wid and rfp.get("role") == role:
            role_comp = rfp.get("completed_qty", 0) or 0
        elif j.get("stage") == role:
            role_comp = j.get("completed_qty", 0) or 0
        elif j.get("stage") == "dispatched":
            role_comp = j.get("quantity", 0)
        else:
            role_comp = j.get("completed_qty", 0) or 0

    if not role_comp or int(role_comp) <= 0:
        return []

    if c_by and c_by.get("rate_per_pair") is not None:
        rate = float(c_by.get("rate_per_pair") or 0)
    elif a.get("rate_per_pair") is not None:
        rate = float(a.get("rate_per_pair") or 0)
    else:
        rate = float(worker_map.get(wid, {}).get("rate_per_pair", 0) or 0)

    at_val = (c_by.get("at") if c_by else (j.get("updated_at") or j.get("created_at") or ""))
    return [{
        "worker_id": wid,
        "pairs": int(role_comp),
        "rate": rate,
        "at": at_val,
    }]


# ── Payroll & Wage Slip Endpoints ───────────────────────────────────────────

async def compute_payroll(db=None, from_date: Optional[str] = None, to_date: Optional[str] = None) -> dict:
    db = db if db is not None else get_db()
    workers = await db.workers.find({}).to_list(500)
    worker_map = {str(w["_id"]): w for w in workers}

    job_q = {}
    if to_date:
        job_q["updated_at"] = {"$lte": to_date + "T23:59:59Z"}
    try:
        jobs = await db.production_jobs.find(job_q).to_list(10000)
    except Exception:
        jobs = await db.production_jobs.find({}).to_list(10000)

    styles = await db.styles.find({}).to_list(1000)
    styles_cache = {str(s.get("code")).strip().upper(): stringify(s) for s in styles if s.get("code")}

    # Per-worker tracking
    worker_data = {}
    for wid, w in worker_map.items():
        worker_data[wid] = {
            "worker_id": wid,
            "name": w.get("name", ""),
            "skill": w.get("skill", ""),
            "phone": w.get("phone", ""),
            "default_rate": float(w.get("rate_per_pair", 0) or 0),
            "bonus_pct": float(w.get("bonus_pct", 0) or 0),
            "target_cycle_days": float(w.get("target_cycle_days", 0) or 0),
            "base_opening_balance": float(w.get("opening_balance", 0.0) or 0.0),
            # Prior to from_date
            "prior_earning": 0.0,
            "prior_bonus": 0.0,
            "prior_advances_open": 0.0,
            "prior_advances_taken": 0.0,
            "prior_payments": 0.0,
            "prior_adjustments": 0.0,
            # Current period (from_date to to_date)
            "opening_balance": 0.0,
            "total_pairs": 0,
            "total_earning": 0.0,
            "total_bonus": 0.0,
            "advances_taken": 0.0,
            "advances_open": 0.0,
            "payments_paid": 0.0,
            "net_payable": 0.0,
            "by_role": {},
            "jobs": [],
        }

    raw_jobs_by_worker = {}

    for j in jobs:
        roles_to_check = set()
        for r in (j.get("assignments") or {}).keys():
            roles_to_check.add(r)
        for h in j.get("history") or []:
            if h.get("role"):
                roles_to_check.add(h["role"])
            if h.get("stage") and h.get("stage") not in ("dispatched", "completed", "procurement"):
                roles_to_check.add(h["stage"])
        if j.get("stage") and j.get("stage") not in ("dispatched", "completed", "procurement"):
            roles_to_check.add(j["stage"])

        for role in roles_to_check:
            slices = extract_role_completions(j, role, worker_map)
            for s in slices:
                wid = s["worker_id"]
                w = worker_map.get(wid)
                if not w:
                    continue
                if wid not in worker_data:
                    continue

                role_comp = s["pairs"]
                rate = s["rate"]
                earn = round(rate * role_comp, 2)
                comp_date = (s.get("at") or j.get("updated_at") or j.get("created_at") or "")[:10]

                if to_date and comp_date and comp_date > to_date:
                    continue

                is_prior = bool(from_date and comp_date and comp_date < from_date)

                # Productivity bonus check
                bonus_amt = 0.0
                bp = float(w.get("bonus_pct", 0) or 0)
                td = float(w.get("target_cycle_days", 0) or 0)
                if bp > 0 and td > 0:
                    hist = j.get("history") or []
                    assign_at = None
                    done_at = None
                    for h in hist:
                        if h.get("event") in ("assignment_update", "bulk_assignment") and h.get("role") == role and h.get("worker_id") == wid:
                            assign_at = h.get("at")
                        if h.get("stage") == "dispatched":
                            done_at = h.get("at")
                    if not done_at and s.get("at"):
                        done_at = s.get("at")
                    if assign_at and done_at:
                        try:
                            delta_days = (datetime.fromisoformat(done_at) - datetime.fromisoformat(assign_at)).total_seconds() / 86400
                            if 0 <= delta_days <= td:
                                bonus_amt = round(earn * bp / 100, 2)
                        except Exception:
                            pass

                if is_prior:
                    worker_data[wid]["prior_earning"] = round(worker_data[wid]["prior_earning"] + earn, 2)
                    worker_data[wid]["prior_bonus"] = round(worker_data[wid]["prior_bonus"] + bonus_amt, 2)
                else:
                    worker_data[wid]["total_pairs"] += role_comp
                    worker_data[wid]["total_earning"] = round(worker_data[wid]["total_earning"] + earn, 2)
                    worker_data[wid]["total_bonus"] = round(worker_data[wid]["total_bonus"] + bonus_amt, 2)
                    worker_data[wid]["by_role"][role] = worker_data[wid]["by_role"].get(role, 0) + role_comp

                    raw_jobs_by_worker.setdefault(wid, []).append({
                        "job_id": str(j["_id"]),
                        "po_number": j.get("po_number"),
                        "style_code": j.get("style_code"),
                        "color": j.get("color"),
                        "size": j.get("size"),
                        "role": role,
                        "pairs": role_comp,
                        "rate": rate,
                        "earning": earn,
                        "bonus": bonus_amt,
                    })

        # Process Contract / Outside Labour assigned to Karigars
        for ol in (j.get("outside_labour") or []):
            wid = ol.get("worker_id")
            if not wid and ol.get("vendor"):
                v_clean = str(ol.get("vendor")).strip().lower()
                for w_cand_id, w_cand in worker_map.items():
                    if str(w_cand.get("name", "")).strip().lower() == v_clean:
                        wid = w_cand_id
                        break
            if not wid or str(wid) not in worker_data:
                continue

            wid = str(wid)
            rate = float(ol.get("rate") or 0.0)
            if rate <= 0:
                continue

            comp = str(ol.get("component") or "upper").lower()
            comp_done = bool(
                (j.get("components") or {}).get(f"{comp}_done")
                or (j.get("component_tracks") or {}).get(comp, {}).get("status") == "ready"
                or j.get("stage") in ("lasting", "sole_pasting", "finishing", "qc_pack", "dispatched", "completed")
            )
            completed_qty = j.get("completed_qty", 0) or 0
            total_qty = j.get("quantity", 0) or 0
            role_comp = int(completed_qty) if completed_qty > 0 else (int(total_qty) if comp_done else 0)
            if role_comp <= 0:
                continue

            earn = round(rate * role_comp, 2)
            comp_date = (j.get("updated_at") or j.get("created_at") or "")[:10]
            if to_date and comp_date and comp_date > to_date:
                continue

            is_prior = bool(from_date and comp_date and comp_date < from_date)
            role_label = f"Contract: {ol.get('name') or comp.capitalize()}"

            if is_prior:
                worker_data[wid]["prior_earning"] = round(worker_data[wid]["prior_earning"] + earn, 2)
            else:
                worker_data[wid]["total_pairs"] += role_comp
                worker_data[wid]["total_earning"] = round(worker_data[wid]["total_earning"] + earn, 2)
                worker_data[wid]["by_role"][role_label] = worker_data[wid]["by_role"].get(role_label, 0) + role_comp

                raw_jobs_by_worker.setdefault(wid, []).append({
                    "job_id": str(j["_id"]),
                    "po_number": j.get("po_number"),
                    "style_code": j.get("style_code"),
                    "color": j.get("color"),
                    "size": j.get("size"),
                    "role": role_label,
                    "pairs": role_comp,
                    "rate": rate,
                    "earning": earn,
                    "bonus": 0.0,
                })

    # Group job cards for current period
    for wid, raw_list in raw_jobs_by_worker.items():
        grouped_cards = {}
        for item in raw_list:
            po_num = str(item.get("po_number") or "").strip()
            style_code = str(item.get("style_code") or "").strip()
            color = str(item.get("color") or "").strip()
            role = str(item.get("role") or "").strip()
            if po_num and po_num != "—":
                ckey = f"{po_num}_{style_code}_{color}_{role}"
            else:
                ckey = f"single_{item['job_id']}_{role}"

            if ckey not in grouped_cards:
                st_info = styles_cache.get(style_code.upper(), {})
                img = st_info.get("image_url") or st_info.get("image_thumbnail_url") or st_info.get("photo_link") or ""
                grouped_cards[ckey] = {
                    "id": item["job_id"],
                    "job_id": item["job_id"],
                    "po_number": po_num or "—",
                    "style_code": style_code,
                    "color": color,
                    "role": role,
                    "stage": "dispatched" if item.get("stage") == "dispatched" else role,
                    "rate_per_pair": item["rate"],
                    "rate": item["rate"],
                    "total_quantity": 0,
                    "quantity": 0,
                    "completed_qty": 0,
                    "pairs": 0,
                    "total_earning": 0.0,
                    "earning": 0.0,
                    "bonus": 0.0,
                    "image_url": img,
                    "image_thumbnail_url": img,
                    "article_name": st_info.get("name", ""),
                    "is_completed": True,
                    "sizes": [],
                    "size_map": {},
                }
            gc = grouped_cards[ckey]
            gc["total_quantity"] += item["pairs"]
            gc["quantity"] += item["pairs"]
            gc["completed_qty"] += item["pairs"]
            gc["pairs"] += item["pairs"]
            gc["total_earning"] = round(gc["total_earning"] + item["earning"], 2)
            gc["earning"] = gc["total_earning"]
            gc["bonus"] = round(gc["bonus"] + item["bonus"], 2)

            sz_str = str(item.get("size", "—"))
            if sz_str not in gc["size_map"]:
                gc["size_map"][sz_str] = {
                    "job_id": item["job_id"],
                    "size": sz_str,
                    "ordered_qty": item["pairs"],
                    "completed_qty": item["pairs"],
                    "pairs": item["pairs"],
                }
            else:
                gc["size_map"][sz_str]["ordered_qty"] += item["pairs"]
                gc["size_map"][sz_str]["completed_qty"] += item["pairs"]
                gc["size_map"][sz_str]["pairs"] += item["pairs"]

        for gc in grouped_cards.values():
            def parse_sz(s_item):
                s = str(s_item.get("size", 999))
                return float(s) if s.replace('.', '', 1).isdigit() else 999
            gc["sizes"] = sorted(list(gc.pop("size_map").values()), key=parse_sz)

        worker_data[wid]["jobs"] = list(grouped_cards.values())

    # Process advances & payments
    adv_q = {}
    if to_date:
        adv_q["date"] = {"$lte": to_date}
    try:
        advances = await db.advances.find(adv_q).to_list(10000)
    except Exception:
        advances = await db.advances.find({}).to_list(10000)

    for a in advances:
        wid = str(a.get("worker_id") or "")
        if not wid or wid not in worker_data:
            continue
        amt = float(a.get("amount", 0) or 0)
        ttype = a.get("txn_type") or "advance"
        adv_date = (a.get("date") or a.get("created_at") or "")[:10]

        if to_date and adv_date and adv_date > to_date:
            continue

        is_prior = bool(from_date and adv_date and adv_date < from_date)

        if is_prior:
            if ttype == "advance":
                worker_data[wid]["prior_advances_taken"] = round(worker_data[wid]["prior_advances_taken"] + amt, 2)
                if not a.get("settled"):
                    worker_data[wid]["prior_advances_open"] = round(worker_data[wid]["prior_advances_open"] + amt, 2)
            elif ttype == "payment":
                worker_data[wid]["prior_payments"] = round(worker_data[wid]["prior_payments"] + amt, 2)
            elif ttype == "bonus":
                worker_data[wid]["prior_bonus"] = round(worker_data[wid]["prior_bonus"] + amt, 2)
            elif ttype == "adjustment":
                worker_data[wid]["prior_adjustments"] = round(worker_data[wid]["prior_adjustments"] + amt, 2)
        else:
            if ttype == "advance":
                worker_data[wid]["advances_taken"] = round(worker_data[wid]["advances_taken"] + amt, 2)
                if not a.get("settled"):
                    worker_data[wid]["advances_open"] = round(worker_data[wid]["advances_open"] + amt, 2)
            elif ttype == "payment":
                worker_data[wid]["payments_paid"] = round(worker_data[wid]["payments_paid"] + amt, 2)
            elif ttype == "bonus":
                worker_data[wid]["total_bonus"] = round(worker_data[wid]["total_bonus"] + amt, 2)
            elif ttype == "adjustment":
                pass

    # Query wage payment records for actual disbursements against this period
    wp_by_worker = {}
    if hasattr(db, "wage_payments") and db.wage_payments is not None:
        try:
            cursor = db.wage_payments.find({})
            if hasattr(cursor, "to_list"):
                res = cursor.to_list(10000)
                if hasattr(res, "__await__"):
                    wage_payments_list = await res
                elif isinstance(res, list):
                    wage_payments_list = res
                else:
                    wage_payments_list = []
            else:
                wage_payments_list = []
        except Exception:
            wage_payments_list = []

        existing_adv_exp_ids = {a.get("linked_expense_id") for a in advances if a.get("linked_expense_id")}

        for wp in wage_payments_list:
            wid_key = str(wp.get("worker_id"))
            if wid_key not in worker_data:
                continue
            wp_date = (wp.get("date") or wp.get("created_at") or "")[:10]
            wp_from = wp.get("period_from")
            wp_to = wp.get("period_to")
            p_amt = float(wp.get("amount") or 0.0)

            # Check if this wage payment matches the queried period
            matches_period = True
            if from_date and wp_from and wp_from != from_date:
                matches_period = False
            if to_date and wp_to and wp_to != to_date:
                matches_period = False
            if not wp_from and not wp_to:
                if from_date and wp_date and wp_date < from_date:
                    matches_period = False
                if to_date and wp_date and wp_date > to_date:
                    matches_period = False

            if matches_period:
                wp_by_worker.setdefault(wid_key, []).append(wp)
            elif from_date and wp_date and wp_date < from_date:
                if not (wp.get("linked_expense_id") and wp["linked_expense_id"] in existing_adv_exp_ids):
                    worker_data[wid_key]["prior_payments"] = round(worker_data[wid_key]["prior_payments"] + p_amt, 2)

    # Compute opening balance and net payable for each worker
    rows = []
    for wid, acc in worker_data.items():
        base_op = acc["base_opening_balance"]
        prior_credits = acc["prior_earning"] + acc["prior_bonus"] + acc["prior_adjustments"]
        prior_debits = acc["prior_advances_open"] + acc["prior_payments"]
        opening_bal = round(base_op + prior_credits - prior_debits, 2) if from_date else round(base_op, 2)
        acc["opening_balance"] = opening_bal

        gross = acc["total_earning"] + acc["total_bonus"]
        net_payable = round(opening_bal + gross - acc["advances_open"] - acc["payments_paid"], 2)
        acc["net_payable"] = net_payable

        w_payments = wp_by_worker.get(wid, [])
        disbursed = round(sum(float(p.get("amount") or 0.0) for p in w_payments), 2)
        remaining_balance = round(net_payable - disbursed, 2)

        override_reasons = [str(p["override_reason"]).strip() for p in w_payments if p.get("override_reason")]

        acc["computed_owed"] = net_payable
        acc["actual_paid"] = disbursed
        acc["disbursed_amount"] = disbursed
        acc["remaining_owed"] = remaining_balance
        acc["balance_owed"] = remaining_balance
        acc["is_overpaid"] = disbursed > net_payable + 0.01
        acc["override_reasons"] = override_reasons
        acc["override_reason"] = ", ".join(override_reasons) if override_reasons else None
        acc["payment_status"] = (
            "overpaid" if disbursed > net_payable + 0.01
            else "paid" if (disbursed >= net_payable and net_payable > 0)
            else "partially_paid" if disbursed > 0
            else "unpaid"
        )
        acc["wage_payments"] = [stringify(p) for p in w_payments]

        has_activity = (
            abs(opening_bal) > 0.001
            or acc["total_pairs"] > 0
            or acc["total_earning"] > 0
            or acc["total_bonus"] > 0
            or acc["advances_taken"] > 0
            or acc["payments_paid"] > 0
            or disbursed > 0
        )
        if has_activity:
            rows.append(acc)

    rows.sort(key=lambda r: r["net_payable"], reverse=True)
    grand_opening = round(sum(r["opening_balance"] for r in rows), 2)
    grand = round(sum(r["total_earning"] for r in rows), 2)
    grand_bonus = round(sum(r["total_bonus"] for r in rows), 2)
    grand_advances = round(sum(r["advances_open"] for r in rows), 2)
    grand_payments = round(sum(r["payments_paid"] for r in rows), 2)
    grand_disbursed = round(sum(r.get("disbursed_amount", 0.0) for r in rows), 2)
    grand_balance_owed = round(sum(r.get("balance_owed", 0.0) for r in rows), 2)

    return {
        "rows": rows,
        "grand_opening_balance": grand_opening,
        "grand_total": grand,
        "grand_bonus": grand_bonus,
        "grand_advances_open": grand_advances,
        "grand_payments": grand_payments,
        "grand_net_payable": round(grand_opening + grand + grand_bonus - grand_advances - grand_payments, 2),
        "grand_disbursed": grand_disbursed,
        "grand_actual_paid": grand_disbursed,
        "grand_balance_owed": grand_balance_owed,
        "grand_remaining_owed": grand_balance_owed,
        "worker_count": len(rows),
        "from_date": from_date, "to_date": to_date,
    }



@pos_router.get("/reports/payroll")
async def report_payroll(request: Request, from_date: Optional[str] = None, to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    return await compute_payroll(from_date=from_date, to_date=to_date)


@pos_router.get("/reports/payroll/export")
async def export_payroll(
    request: Request,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    department: Optional[str] = None,
    format: str = "xlsx",
):
    """Export Karigar payroll & piece-rate statement as Excel (.xlsx) or CSV (.csv)."""
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    from services.export_service import build_export_response

    payroll_data = await compute_payroll(from_date=from_date, to_date=to_date)
    rows = payroll_data.get("rows") or []

    if department and department.lower() != "all":
        rows = [r for r in rows if (r.get("department") or "").lower() == department.lower()]

    summary_kpis = {
        "Total Karigars": len(rows),
        "Total Piece Earning (₹)": payroll_data.get("grand_total", 0.0),
        "Total Bonus (₹)": payroll_data.get("grand_bonus", 0.0),
        "Total Advances Deducted (₹)": payroll_data.get("grand_payments", 0.0),
        "Net Payable (₹)": payroll_data.get("grand_net_payable", 0.0),
        "Disbursed Amount (₹)": payroll_data.get("grand_disbursed", 0.0),
        "Remaining Balance Owed (₹)": payroll_data.get("grand_balance_owed", 0.0),
    }

    headers = [
        "Karigar Name",
        "Department",
        "Payment Mode",
        "Opening Bal (₹)",
        "Pairs Made",
        "Piece Earnings (₹)",
        "Bonus (₹)",
        "Advances Taken (₹)",
        "Advance Deductions (₹)",
        "Net Payable (₹)",
        "Disbursed / Paid (₹)",
        "Balance Owed (₹)",
        "Status",
    ]

    export_rows = []
    for r in rows:
        export_rows.append([
            r.get("worker_name") or "—",
            (r.get("department") or "—").capitalize(),
            (r.get("payment_mode") or "cash").upper(),
            round(float(r.get("opening_balance") or 0.0), 2),
            int(r.get("total_pairs") or 0),
            round(float(r.get("total_earning") or 0.0), 2),
            round(float(r.get("total_bonus") or 0.0), 2),
            round(float(r.get("advances_taken") or 0.0), 2),
            round(float(r.get("payments_paid") or 0.0), 2),
            round(float(r.get("net_payable") or 0.0), 2),
            round(float(r.get("disbursed_amount") or 0.0), 2),
            round(float(r.get("balance_owed") or 0.0), 2),
            (r.get("payment_status") or "unpaid").upper(),
        ])

    date_tag = f"{from_date or 'start'}_to_{to_date or 'end'}"
    return build_export_response(
        filename_base=f"SSK_Karigar_Payroll_{date_tag}",
        title="SSK Footcare - Karigar Payroll & Wages Statement",
        headers=headers,
        rows=export_rows,
        format=format,
        summary_kpis=summary_kpis,
        currency_col_indices=[4, 6, 7, 8, 9, 10, 11, 12],
        total_col_indices=[5, 6, 7, 8, 9, 10, 11, 12],
        sheet_name="Payroll Statement",
    )


@pos_router.get("/reports/payroll.pdf")
async def report_payroll_pdf(request: Request,
                             from_date: Optional[str] = None,
                             to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    data = await report_payroll(request, from_date, to_date)
    from pdf_payroll import build_payroll_summary
    pdf_bytes = build_payroll_summary(data)
    return StreamingResponse(
        BytesIO(pdf_bytes), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="payroll-{from_date or ""}-{to_date or ""}.pdf"'},
    )


@pos_router.get("/reports/payroll/{worker_id}.pdf")
async def report_wage_slip_pdf(worker_id: str, request: Request,
                               from_date: Optional[str] = None,
                               to_date: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = get_db()
    data = await report_payroll(request, from_date, to_date)
    row = next((r for r in data["rows"] if r["worker_id"] == worker_id), None)
    if not row:
        raise HTTPException(404, "No payroll data for this karigar in the period")
    advances = await db.advances.find({"worker_id": worker_id}).sort("date", -1).to_list(500)
    advances_list = [stringify(a) for a in advances]
    from pdf_payroll import build_wage_slip
    pdf_bytes = build_wage_slip(row, advances_list, data["from_date"], data["to_date"])
    return StreamingResponse(
        BytesIO(pdf_bytes), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="wage-slip-{row["name"].replace(" ", "_")}.pdf"'},
    )


# ── Production Cards ────────────────────────────────────────────────────────

@pos_router.post("/production/card.pdf", dependencies=[Depends(pdf_rate_limiter)])
async def production_card_pdf(payload: dict, request: Request, variant: str = Query("single")):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    job_ids = payload.get("job_ids", [])
    if not job_ids:
        raise HTTPException(400, "job_ids required")
    obj_ids = []
    for jid in job_ids:
        try:
            obj_ids.append(oid(jid))
        except HTTPException:
            continue
    jobs = await db.production_jobs.find({"_id": {"$in": obj_ids}}).to_list(500)
    if not jobs:
        raise HTTPException(404, "Jobs not found")
    j0 = jobs[0]
    sizes = []
    seen = set()
    for j in sorted(jobs, key=lambda x: (float(x.get("size", 999)) if str(x.get("size", "")).replace('.', '', 1).isdigit() else 999)):
        sz = str(j.get("size", "—"))
        if sz in seen:
            continue
        seen.add(sz)
        sizes.append({"size": sz, "quantity": j.get("quantity") or 0})
    total_qty = sum((j.get("quantity") or 0) for j in jobs)
    comp = {
        "upper_done": all((j.get("components") or {}).get("upper_done") for j in jobs),
        "bottom_done": all((j.get("components") or {}).get("bottom_done") for j in jobs),
        "sole_done": all((j.get("components") or {}).get("sole_done") for j in jobs),
    }
    po_style_code = next(
        (
            j.get("po_style_code") or j.get("mapped_from_sku") or j.get("external_sku") or j.get("customer_style_code")
            for j in jobs
            if (j.get("po_style_code") or j.get("mapped_from_sku") or j.get("external_sku") or j.get("customer_style_code"))
        ),
        ""
    )
    if not po_style_code and j0.get("po_number"):
        po_doc = await db.pos.find_one({"po_number": j0.get("po_number")}, {"line_items": 1})
        if po_doc and po_doc.get("line_items"):
            for li in po_doc["line_items"]:
                if li.get("style_code") == j0.get("style_code") and (
                    not j0.get("color") or not li.get("color") or str(li.get("color")).strip().lower() == str(j0.get("color")).strip().lower()
                ):
                    po_style_code = li.get("external_sku") or li.get("mapped_from_sku") or li.get("customer_style_code") or li.get("raw_style_code") or li.get("po_style_code") or ""
                    if po_style_code:
                        break
            if not po_style_code:
                for li in po_doc["line_items"]:
                    if li.get("style_code") == j0.get("style_code"):
                        po_style_code = li.get("external_sku") or li.get("mapped_from_sku") or li.get("customer_style_code") or li.get("raw_style_code") or li.get("po_style_code") or ""
                        if po_style_code:
                            break

    created_at = j0.get("created_at") or (
        j0.get("_id").generation_time.isoformat() if hasattr(j0.get("_id"), "generation_time") else ""
    ) or j0.get("stage_entered_at") or ""

    style = await db.styles.find_one({"code": j0.get("style_code")})
    style_d = stringify(style) if style else None

    merged_assignments = {}
    for j in jobs:
        for k, v in (j.get("assignments") or {}).items():
            if v and (k not in merged_assignments or not merged_assignments[k].get("worker_name")):
                merged_assignments[k] = v

    outside_labour = j0.get("outside_labour") or []
    if not outside_labour and style and style.get("outside_labour"):
        outside_labour = style.get("outside_labour") or []

    group = {
        "po_number": j0.get("po_number", ""),
        "client_name": j0.get("client_name", ""),
        "style_code": j0.get("style_code", ""),
        "po_style_code": po_style_code,
        "created_at": created_at,
        "color": j0.get("color", ""),
        "description": j0.get("description", ""),
        "delivery_date": j0.get("delivery_date", ""),
        "sizes": sizes,
        "total_qty": total_qty,
        "components": comp,
        "component_tracks": j0.get("component_tracks") or {},
        "component_specs": j0.get("component_specs") or (style.get("component_specs") if style else {}),
        "footwear_type": j0.get("footwear_type") or (style.get("footwear_type") if style else "flat"),
        "sole_ready_to_use": j0.get("sole_ready_to_use") or (style.get("sole_ready_to_use") if style else False),
        "outside_labour": outside_labour,
        "assignments": merged_assignments or j0.get("assignments") or {},
    }
    is_dual = variant == "dual" or payload.get("variant") == "dual" or payload.get("dual") is True
    if is_dual:
        pdf_bytes = build_production_card_dual_a4(group, style_d)
    else:
        pdf_bytes = build_production_card(group, style_d)
    import re as _re
    safe_fn = _re.sub(r"[^A-Za-z0-9._-]+", "-", f"card-{group['po_number']}-{group['style_code']}-{group['color']}").strip("-")
    return StreamingResponse(
        BytesIO(pdf_bytes), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{safe_fn or "production-card"}.pdf"'},
    )


# ── Defects Tracking ────────────────────────────────────────────────────────

@pos_router.get("/defects")
async def list_defects(request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    docs = await db.defects.find({}).sort("created_at", -1).to_list(2000)
    return [stringify(d) for d in docs]


@pos_router.get("/defects/export")
async def export_defects(
    request: Request,
    stage: Optional[str] = None,
    format: str = "xlsx",
):
    """Export Quality Control defects and rework log as Excel (.xlsx) or CSV (.csv)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    from services.export_service import build_export_response

    q = {}
    if stage and stage.lower() != "all":
        q["stage"] = stage

    docs = await db.defects.find(q).sort("created_at", -1).to_list(3000)

    total_defect_qty = sum(int(d.get("quantity") or 0) for d in docs)
    summary_kpis = {
        "Total Defect Incidents": len(docs),
        "Total Defective Pairs": total_defect_qty,
    }

    headers = [
        "Logged Date",
        "PO Number",
        "Style Code",
        "Stage",
        "Defect Type",
        "Quantity (Pairs)",
        "Action Taken",
        "Status",
        "Notes / Remarks",
    ]

    export_rows = []
    for d in docs:
        export_rows.append([
            str(d.get("created_at") or "")[:10] or "—",
            d.get("po_number") or "—",
            d.get("style_code") or "—",
            (d.get("stage") or "—").capitalize(),
            d.get("defect_type") or "—",
            int(d.get("quantity") or 0),
            d.get("action") or "—",
            (d.get("status") or "open").upper(),
            d.get("notes") or "",
        ])

    return build_export_response(
        filename_base="SSK_QC_Defects_Log",
        title="SSK Footcare - Quality Control & Defects Register",
        headers=headers,
        rows=export_rows,
        format=format,
        summary_kpis=summary_kpis,
        currency_col_indices=[],
        total_col_indices=[6],
        sheet_name="QC Defects",
    )


@pos_router.post("/defects")
async def create_defect(payload: DefectIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    doc = payload.model_dump()
    doc["reported_by"] = u["email"]
    doc["created_at"] = now_iso()
    doc["updated_at"] = now_iso()
    res = await db.defects.insert_one(doc)
    doc.pop("_id", None)
    doc["id"] = str(res.inserted_id)
    return doc


@pos_router.patch("/defects/{did}")
async def update_defect(did: str, payload: DefectIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()
    update = payload.model_dump()
    update["updated_at"] = now_iso()
    if update["status"] == "closed":
        update["closed_at"] = now_iso()
    await db.defects.update_one({"_id": oid(did)}, {"$set": update})
    return stringify(await db.defects.find_one({"_id": oid(did)}))


@pos_router.delete("/defects/{did}")
async def delete_defect(did: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = get_db()
    await db.defects.delete_one({"_id": oid(did)})
    return {"ok": True}


# ============================================================================
# Multi-PO & Multi-Style Production Budget Planning & Alignment
# ============================================================================

class MultiBudgetSelectionItem(BaseModel):
    po_id: str
    po_number: Optional[str] = ""
    client_name: Optional[str] = ""
    style_code: str
    description: Optional[str] = ""
    color: Optional[str] = ""
    size: Optional[str] = ""
    quantity: int = 0
    unit_price: float = 0.0
    line_index: Optional[int] = None
    image_url: Optional[str] = ""

class MultiBudgetCalcPayload(BaseModel):
    items: List[MultiBudgetSelectionItem] = []
    po_ids: Optional[List[str]] = []

class MultiBudgetAlignPayload(BaseModel):
    items: List[MultiBudgetSelectionItem] = []
    po_ids: List[str] = []
    notes: Optional[str] = ""


@pos_router.post("/pos/multi-budget/calculate")
async def calculate_multi_po_budget(payload: MultiBudgetCalcPayload, request: Request):
    """
    Calculate aggregated production budget & profitability rollup for any combination
    of styles selected across multiple Purchase Orders from the planning stage.
    """
    u = await _get_user(request)
    require_roles("admin", "manager", "production", "sales")(u)
    db = get_db()

    items = payload.items
    # If no explicit line items passed but po_ids provided, pull all line items from those POs
    if not items and payload.po_ids:
        pos_list = await db.pos.find({
            "$or": [
                {"_id": {"$in": [oid(pid) for pid in payload.po_ids if ObjectId.is_valid(pid)]}},
                {"po_number": {"$in": payload.po_ids}},
            ]
        }).to_list(100)
        await _attach_po_profitability(pos_list, db)
        items = []
        for p in pos_list:
            p_id = str(p.get("_id") or "")
            p_num = p.get("po_number", "")
            c_name = p.get("client_name", "")
            for idx, li in enumerate(p.get("line_items") or []):
                items.append(MultiBudgetSelectionItem(
                    po_id=p_id,
                    po_number=p_num,
                    client_name=c_name,
                    style_code=li.get("style_code", ""),
                    description=li.get("description", ""),
                    color=li.get("color", ""),
                    size=str(li.get("size", "")),
                    quantity=int(li.get("quantity") or 0),
                    unit_price=float(li.get("unit_price") or 0),
                    line_index=idx,
                    image_url=li.get("image_thumbnail_url") or li.get("image_url") or "",
                ))

    # Fetch unique styles
    style_codes = list({it.style_code.strip() for it in items if it.style_code})
    styles_list = await db.styles.find({"code": {"$in": style_codes}}).to_list(1000)
    styles_map = {s["code"].strip().upper(): s for s in styles_list if s.get("code")}

    # Fetch planning jobs for labor rates
    po_ids_set = list({it.po_id for it in items if it.po_id})
    job_query = []
    for pid in po_ids_set:
        job_query.append({"po_id": pid})
        if ObjectId.is_valid(pid):
            job_query.append({"po_id": oid(pid)})
    jobs = []
    if job_query:
        jobs = await db.production_jobs.find({"$or": job_query}).to_list(2000)

    from routes.styles import compute_style_costing_from_jobs

    lines_out = []
    tot_qty = 0
    tot_revenue = 0.0
    tot_bom = 0.0
    tot_labor = 0.0
    tot_packing = 0.0
    tot_outside = 0.0
    has_estimated_labor = False
    has_actual_labor = False

    for it in items:
        qty = int(it.quantity or 0)
        u_price = float(it.unit_price or 0)
        rev = round(u_price * qty, 2)
        tot_qty += qty
        tot_revenue += rev

        code_up = it.style_code.strip().upper()
        style_doc = styles_map.get(code_up)

        matched_jobs = [
            j for j in jobs
            if (str(j.get("po_id")) == it.po_id or j.get("po_number") == it.po_number)
            and (str(j.get("style_code", "")).strip().upper() == code_up)
            and (not it.color or not j.get("color") or str(j.get("color")).lower() == str(it.color).lower())
        ]

        if style_doc:
            costing = compute_style_costing_from_jobs(style_doc, matched_jobs, color=it.color)
            bom_cost = float(costing.get("materials_cost", 0))
            packing_cost = float(costing.get("packing_cost", 0) or style_doc.get("packing_cost", 0) or 0)
            labor_cost = float(costing.get("labor_cost", 0))
            labor_source = costing.get("labor_source", "estimated")
            outside_cost = float(costing.get("outside_cost", 0))
            outside_source = costing.get("outside_source", "estimated")
            img_url = it.image_url or style_doc.get("image_thumbnail_url") or style_doc.get("image_url") or style_doc.get("image_display_url") or ""

            # Fallback if style has no granular BOM/Labor yet but has transfer_price or base cost
            if bom_cost == 0 and labor_cost == 0 and outside_cost == 0:
                base_cost = float(style_doc.get("transfer_price") or style_doc.get("cost") or style_doc.get("total_cost") or 0)
                if base_cost > 0:
                    bom_cost = base_cost
        else:
            bom_cost = 0.0
            packing_cost = 0.0
            labor_cost = 0.0
            labor_source = "estimated"
            outside_cost = 0.0
            outside_source = "estimated"
            img_url = it.image_url or ""

        if labor_source == "actual":
            has_actual_labor = True
        else:
            has_estimated_labor = True

        unit_cost = round(bom_cost + labor_cost + outside_cost + packing_cost, 2)
        line_cost = round(unit_cost * qty, 2)
        line_profit = round(rev - line_cost, 2)
        line_profit_pct = round((line_profit / rev * 100), 1) if rev > 0 else 0.0

        tot_bom += round(bom_cost * qty, 2)
        tot_labor += round(labor_cost * qty, 2)
        tot_packing += round(packing_cost * qty, 2)
        tot_outside += round(outside_cost * qty, 2)

        lines_out.append({
            "po_id": it.po_id,
            "po_number": it.po_number,
            "client_name": it.client_name,
            "style_code": it.style_code,
            "description": it.description,
            "color": it.color,
            "size": it.size,
            "quantity": qty,
            "unit_price": u_price,
            "revenue": rev,
            "image_url": img_url,
            "bom_cost": bom_cost,
            "labor_cost": labor_cost,
            "labor_source": labor_source,
            "is_labor_estimated": labor_source == "estimated",
            "packing_cost": packing_cost,
            "outside_cost": outside_cost,
            "unit_cost": unit_cost,
            "total_cost": line_cost,
            "profit": line_profit,
            "profit_pct": line_profit_pct,
        })

    tot_production_budget = round(tot_bom + tot_labor + tot_packing + tot_outside, 2)
    tot_profit = round(tot_revenue - tot_production_budget, 2)
    tot_profit_pct = round((tot_profit / tot_revenue * 100), 1) if tot_revenue > 0 else 0.0

    return {
        "total_quantity": tot_qty,
        "total_revenue": round(tot_revenue, 2),
        "total_bom_cost": round(tot_bom, 2),
        "total_labor_cost": round(tot_labor, 2),
        "total_packing_cost": round(tot_packing, 2),
        "total_outside_cost": round(tot_outside, 2),
        "total_cost": tot_production_budget,
        "total_production_budget": tot_production_budget,
        "total_profit": tot_profit,
        "profit_pct": tot_profit_pct,
        "is_labor_estimated": has_estimated_labor or not has_actual_labor,
        "is_fully_allocated": has_actual_labor and not has_estimated_labor,
        "line_items": lines_out,
        "count": len(lines_out),
    }


@pos_router.post("/pos/multi-budget/align")
async def align_multi_po_budget(payload: MultiBudgetAlignPayload, request: Request):
    """
    Save an official aligned production budget snapshot for selected POs & styles.
    """
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = get_db()

    calc_res = await calculate_multi_po_budget(
        MultiBudgetCalcPayload(items=payload.items, po_ids=payload.po_ids),
        request
    )

    doc = {
        "po_ids": payload.po_ids,
        "notes": payload.notes or "Aligned from PO Planning Stage",
        "aligned_by": u.get("email", "system"),
        "aligned_at": now_iso(),
        "summary": {
            "total_quantity": calc_res["total_quantity"],
            "total_revenue": calc_res["total_revenue"],
            "total_bom_cost": calc_res["total_bom_cost"],
            "total_labor_cost": calc_res["total_labor_cost"],
            "total_packing_cost": calc_res["total_packing_cost"],
            "total_outside_cost": calc_res["total_outside_cost"],
            "total_production_budget": calc_res["total_production_budget"],
            "total_profit": calc_res["total_profit"],
            "profit_pct": calc_res["profit_pct"],
        },
        "selected_styles_count": len(calc_res["line_items"]),
        "line_items": calc_res["line_items"],
    }

    res = await db.production_budget_alignments.insert_one(doc)
    doc["id"] = str(res.inserted_id)
    doc.pop("_id", None)
    return doc

