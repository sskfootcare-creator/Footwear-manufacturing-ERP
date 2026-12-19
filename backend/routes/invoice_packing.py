"""Invoicing, Packing Lists, Carton Labels & Unified Dispatch Router."""

import io
import re
import asyncio
import zipfile
import base64
import logging
import inspect
from io import BytesIO
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict

from fastapi import APIRouter, Request, HTTPException, Depends, UploadFile, File, Query
from fastapi.responses import StreamingResponse, JSONResponse
from bson import ObjectId
from pymongo import ReturnDocument
from pydantic import BaseModel, Field

from auth import require_roles
from rate_limiter import pdf_rate_limiter, upload_rate_limiter
from pdf_docs import generate_dispatch_challan_pdf, build_invoice
from eway_bill import generate_eway_bill_bytes
from packing_list import (
    build_default_packing_list,
    build_from_template,
    build_dispatch_packing_list,
    build_carton_list_xlsx,
    build_packing_list_pdf,
    _resolve_sizes,
    _carton_po_style,
    VENDOR,
    DEFAULT_SIZES,
)
from pdf_carton_label import build_carton_labels
from models.invoice_packing import (
    InvoiceGenerate,
    DispatchCreate,
    PackingListGenerate,
    MergedPackingListGenerate,
    PackingTemplateIn,
)
from models.clients import (
    DirectInvoiceIn,
    INDIAN_STATES_MAP,
    extract_state_code,
    determine_tax_mode,
)


log = logging.getLogger("erp")

invoice_packing_router = APIRouter(prefix="/api", tags=["Invoice & Packing List"])

DEFAULT_CREDIT_DAYS = 45
DEFAULT_STAGE_HOURS = {
    "procurement": 24, "cutting": 24, "folding": 8, "attachment": 8,
    "stitching": 48, "lasting": 24, "sole_pasting": 12, "finishing": 12,
    "qc_pack": 12, "dispatched": 0,
}


# ── Local helpers ──────────────────────────────────────────────────────────
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def oid(val):
    if isinstance(val, ObjectId):
        return val
    try:
        return ObjectId(str(val))
    except Exception:
        raise HTTPException(400, f"Invalid ObjectId: {val}")


def stringify(doc):
    if not doc:
        return doc
    d = dict(doc)
    if "_id" in d:
        d["id"] = str(d.pop("_id"))
    for k, v in list(d.items()):
        if isinstance(v, ObjectId):
            d[k] = str(v)
        elif isinstance(v, dict):
            d[k] = stringify(v)
        elif isinstance(v, list):
            d[k] = [stringify(i) if isinstance(i, dict) else (str(i) if isinstance(i, ObjectId) else i) for i in v]
    return d


def _get_db(request=None):
    if request is not None:
        app = getattr(request, "app", None)
        if app is not None:
            db = getattr(app, "mongodb", None)
            if db:
                return db
    return getattr(__import__("server"), "db")


async def _get_user(request: Request) -> dict:
    app = getattr(request, "app", None)
    getter = getattr(getattr(app, "state", None), "get_current_user", None)
    if getter:
        return await getter(request)
    from server import get_current_user
    return await get_current_user(request)


async def log_activity(action: str, category: str, details: str, user_email: str, db=None) -> None:
    if db is None:
        db = getattr(__import__("server"), "db")
    try:
        await db.audit_logs.insert_one({
            "action": action,
            "category": category,
            "details": details,
            "user": user_email,
            "created_at": now_iso(),
        })
    except Exception as e:
        log.warning(f"Failed to log activity {action}: {e}")


async def _get_stage_durations(db=None) -> Dict[str, float]:
    if db is None:
        db = getattr(__import__("server"), "db")
    doc = await db.settings.find_one({"_id": "stage_durations"})
    out = dict(DEFAULT_STAGE_HOURS)
    if doc and isinstance(doc.get("hours"), dict):
        out.update({k: float(v) for k, v in doc["hours"].items() if isinstance(v, (int, float))})
    return out


def _compute_deadline(entered_iso: str, hours: float) -> str:
    try:
        s = entered_iso.replace("Z", "+00:00") if entered_iso.endswith("Z") else entered_iso
        t = datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
    except Exception:
        t = datetime.now(timezone.utc)
    return (t + timedelta(hours=float(hours or 0))).isoformat()


# ── Domain Models ─────────────────────────────────────────────────────────
class CartonIn(BaseModel):
    job_id: str
    size: str
    qty: int = Field(..., gt=0, description="Quantity must be strictly greater than 0")


class EanCodeSimple(BaseModel):
    size: str
    ean_code: str


class CartonRowSimple(BaseModel):
    size: str
    qty: int = Field(..., gt=0, description="Quantity must be strictly greater than 0")


class QcPackConfirmIn(BaseModel):
    job_ids: List[str]
    eans: List[EanCodeSimple]
    cartons: List[CartonRowSimple]


class EanCodeIn(BaseModel):
    style_id: str
    color: str
    size: str
    ean_code: str


# ── Invoicing Sequence and AR Helpers ─────────────────────────────────────
def _extract_idempotency_key(payload, request: Request) -> Optional[str]:
    """Safely extract string idempotency key from payload or request headers, guarding against MagicMocks."""
    raw_key = getattr(payload, "idempotency_key", None)
    if isinstance(raw_key, str) and raw_key.strip():
        return raw_key.strip()
    if request is not None and hasattr(request, "headers") and hasattr(request.headers, "get"):
        header_fn = getattr(request.headers, "get", None)
        if callable(header_fn):
            for h in ("Idempotency-Key", "X-Idempotency-Key"):
                val = header_fn(h)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


async def _maybe_await(res):
    """Safely await if res is an awaitable / coroutine; otherwise return directly."""
    if inspect.isawaitable(res):
        return await res
    return res


async def _safe_find_one(collection, query: dict) -> Optional[dict]:
    """Find one document safely, supporting Motor async cursors, AsyncMock, and MagicMock fallbacks."""
    if collection is None:
        return None
    try:
        fn = getattr(collection, "find_one", None)
        if not fn or not callable(fn):
            return None
        res = fn(query)
        res = await _maybe_await(res)
        if isinstance(res, dict):
            return res
        return None
    except Exception as e:
        log.warning(f"Error querying {collection}: {e}")
        return None


async def _get_max_invoice_seq(fy_label: str, db=None) -> int:
    """Find the highest sequence number across db.invoices and db.dispatch_records for given FY."""
    if db is None:
        db = getattr(__import__("server"), "db")
    prefix = f"SSK{fy_label}-"
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    max_seq = 0

    async def _scan(coll):
        nonlocal max_seq
        if coll is None:
            return
        try:
            find_fn = getattr(coll, "find", None)
            if not find_fn or not callable(find_fn):
                return
            cursor = find_fn(
                {"invoice_no": {"$regex": rf"^{re.escape(prefix)}"}},
                {"invoice_no": 1}
            )
            if hasattr(cursor, "to_list"):
                docs = await _maybe_await(cursor.to_list(10000))
            elif inspect.isawaitable(cursor):
                docs = await cursor
            else:
                docs = cursor
            if isinstance(docs, (list, tuple)):
                for doc in docs:
                    if isinstance(doc, dict):
                        ino = str(doc.get("invoice_no") or "")
                        m = pattern.match(ino)
                        if m:
                            try:
                                max_seq = max(max_seq, int(m.group(1)))
                            except ValueError:
                                pass
        except Exception as e:
            log.warning(f"Error scanning sequence on {coll}: {e}")

    await _scan(getattr(db, "invoices", None))
    await _scan(getattr(db, "dispatch_records", None))
    return max_seq


async def _get_active_invoice_seqs(fy_label: str, db=None) -> set[int]:
    """Collect all currently active (non-voided) invoice sequence numbers for the FY."""
    prefix = f"SSK{fy_label}-"
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)")
    used: set[int] = set()

    async def _scan(coll, active_filter: dict):
        if coll is None:
            return
        try:
            find_fn = getattr(coll, "find", None)
            if not find_fn:
                return
            q = {"invoice_no": {"$regex": rf"^{re.escape(prefix)}"}, **active_filter}
            cursor = find_fn(q, {"invoice_no": 1})
            if hasattr(cursor, "to_list"):
                docs = await _maybe_await(cursor.to_list(10000))
            elif inspect.isawaitable(cursor):
                docs = await cursor
            else:
                docs = list(cursor) if cursor else []
            if isinstance(docs, list):
                for doc in docs:
                    if isinstance(doc, dict):
                        ino = str(doc.get("invoice_no") or "")
                        m = pattern.match(ino)
                        if m:
                            try:
                                used.add(int(m.group(1)))
                            except ValueError:
                                pass
        except Exception as e:
            log.warning(f"Error scanning active sequence on {coll}: {e}")

    await _scan(getattr(db, "invoices", None), {"status": {"$ne": "voided"}, "active": {"$ne": False}})
    await _scan(getattr(db, "dispatch_records", None), {"status": {"$ne": "cancelled"}})
    return used


_INVOICE_SEQ_LOCK = asyncio.Lock()
_ACTIVE_DISPATCH_LOCKS: set[str] = set()


def _is_active_invoice(doc: Optional[dict]) -> bool:
    if not isinstance(doc, dict):
        return False
    if doc.get("status") in ("voided", "cancelled"):
        return False
    if doc.get("active") is False:
        return False
    return True


def _is_active_dispatch(doc: Optional[dict]) -> bool:
    if not isinstance(doc, dict):
        return False
    return doc.get("status") != "cancelled"


async def _find_active_invoices_for_jobs(db, job_ids: list) -> list[dict]:
    """Return active non-voided invoice documents whose job_ids intersect `job_ids`."""
    if not job_ids or getattr(db, "invoices", None) is None:
        return []
    jid_set = {str(j) for j in job_ids if j}
    if not jid_set:
        return []
    docs = []
    try:
        cursor = db.invoices.find({"job_ids": {"$in": list(jid_set)}})
        if hasattr(cursor, "to_list"):
            docs = await _maybe_await(cursor.to_list(10000))
        elif inspect.isawaitable(cursor):
            docs = await cursor
    except Exception as e:
        log.warning(f"Failed scanning invoices for jobs: {e}")
    return [
        d for d in (docs or [])
        if _is_active_invoice(d) and (jid_set & {str(x) for x in (d.get("job_ids") or [])})
    ]


async def _find_active_dispatches_for_jobs(db, job_ids: list) -> list[dict]:
    """Return active dispatch records whose job_ids intersect `job_ids`."""
    if not job_ids or getattr(db, "dispatch_records", None) is None:
        return []
    jid_set = {str(j) for j in job_ids if j}
    if not jid_set:
        return []
    docs = []
    try:
        cursor = db.dispatch_records.find({"job_ids": {"$in": list(jid_set)}})
        if hasattr(cursor, "to_list"):
            docs = await _maybe_await(cursor.to_list(10000))
        elif inspect.isawaitable(cursor):
            docs = await cursor
    except Exception as e:
        log.warning(f"Failed scanning dispatch_records for jobs: {e}")
    return [
        d for d in (docs or [])
        if _is_active_dispatch(d) and (jid_set & {str(x) for x in (d.get("job_ids") or [])})
    ]


async def next_invoice_no(db=None) -> str:
    """Generate strictly-serial unique SSK<FY>-XXX format (e.g. SSK26-27-020).
    Protected by an async lock + active collision check to prevent duplicate
    invoice numbers under concurrent requests or double-clicks.
    """
    if db is None:
        db = getattr(__import__("server"), "db")

    async with _INVOICE_SEQ_LOCK:
        today = datetime.now(timezone.utc)
        yr = today.year
        fy_start = yr - 1 if today.month < 4 else yr
        fy_end = fy_start + 1
        fy_label = f"{str(fy_start)[-2:]}-{str(fy_end)[-2:]}"

        min_seq = 16 if fy_label == "26-27" else 1
        counter_id = f"invoice_{fy_label}"

        used_seqs = await _get_active_invoice_seqs(fy_label, db=db)
        seq = max(used_seqs) + 1 if used_seqs else min_seq
        if seq < min_seq:
            seq = min_seq

        counters_coll = getattr(db, "counters", None)
        if counters_coll is not None and hasattr(counters_coll, "find_one"):
            try:
                c_doc = await _maybe_await(counters_coll.find_one({"_id": counter_id}))
                if isinstance(c_doc, dict) and isinstance(c_doc.get("seq"), int):
                    seq = max(seq, c_doc["seq"] + 1)
            except Exception:
                pass

        # Ensure candidate sequence is not present on any active invoice/dispatch record
        while seq in used_seqs:
            seq += 1

        candidate = f"SSK{fy_label}-{seq:03d}"
        for _ in range(50):
            inv_coll = getattr(db, "invoices", None)
            hit = None
            if inv_coll is not None and hasattr(inv_coll, "find_one"):
                probe = await _maybe_await(inv_coll.find_one({"invoice_no": candidate}))
                if _is_active_invoice(probe) and probe.get("invoice_no") == candidate:
                    hit = probe
            if not hit:
                break
            seq += 1
            candidate = f"SSK{fy_label}-{seq:03d}"

        if counters_coll is not None and hasattr(counters_coll, "update_one"):
            try:
                res = counters_coll.update_one(
                    {"_id": counter_id},
                    {"$set": {"seq": seq}},
                    upsert=True,
                )
                await _maybe_await(res)
            except Exception as e:
                log.warning(f"Counter sync error on {counter_id}: {e}")

        return candidate


def _extract_credit_days(payment_terms_text: str | None) -> int:
    """Pull credit days from a free-text payment-terms field. Falls back to DEFAULT_CREDIT_DAYS."""
    if not payment_terms_text:
        return DEFAULT_CREDIT_DAYS
    m = re.search(r"(\d{1,3})\s*(?:days|d)?\b", str(payment_terms_text), flags=re.I)
    if m:
        n = int(m.group(1))
        if 0 < n < 365:
            return n
    return DEFAULT_CREDIT_DAYS


def _due_iso(invoice_date_str: str, credit_days: int) -> str:
    """Convert an invoice_date (DD/MM/YYYY) + credit_days into YYYY-MM-DD."""
    try:
        if "/" in invoice_date_str:
            base = datetime.strptime(invoice_date_str, "%d/%m/%Y")
        else:
            base = datetime.strptime(invoice_date_str[:10], "%Y-%m-%d")
    except Exception:
        base = datetime.now()
    return (base + timedelta(days=int(credit_days))).date().isoformat()


def _compute_invoice_totals(po: dict, line_items: list[dict]) -> dict:
    """Subtotal + CGST/SGST/IGST + grand_total + net_amount from line items, using PO rates."""
    subtotal = sum(float(li.get("amount") or 0) for li in line_items)
    qty = sum(int(li.get("quantity") or 0) for li in line_items)
    cgst_rate = float(po.get("cgst_rate") or 0)
    sgst_rate = float(po.get("sgst_rate") or 0)
    igst_rate = float(po.get("igst_rate") or 0)
    cgst_amt = round(subtotal * cgst_rate / 100, 2)
    sgst_amt = round(subtotal * sgst_rate / 100, 2)
    igst_amt = round(subtotal * igst_rate / 100, 2)
    grand = round(subtotal + cgst_amt + sgst_amt + igst_amt, 2)
    return {
        "subtotal": round(subtotal, 2),
        "total_quantity": qty,
        "cgst_amount": cgst_amt, "sgst_amount": sgst_amt, "igst_amount": igst_amt,
        "cgst_rate": cgst_rate, "sgst_rate": sgst_rate, "igst_rate": igst_rate,
        "grand_total": grand,
        "net_amount": grand,
        "grn_adjustment": 0.0,
    }


def _invoice_iso_date(d: str) -> str:
    """Normalise an invoice_date (DD/MM/YYYY) to YYYY-MM-DD for consistent sorting."""
    try:
        if "/" in d:
            return datetime.strptime(d, "%d/%m/%Y").date().isoformat()
        return datetime.strptime(d[:10], "%Y-%m-%d").date().isoformat()
    except Exception:
        return datetime.now().date().isoformat()


def _decorate_invoice(doc: dict, payments_map: dict | None = None, grns_map: dict | None = None) -> dict:
    """Compute live status + outstanding from saved invoice doc + payments/grns aggregates."""
    inv = stringify(doc)
    iid = inv.get("id")
    paid = float((payments_map or {}).get(iid, 0))
    
    grn_entry = (grns_map or {}).get(iid, 0)
    if isinstance(grn_entry, dict):
        grn_adj = float(grn_entry.get("adjustment", 0))
        grn_date = grn_entry.get("grn_date") or inv.get("grn_date")
        grn_no = grn_entry.get("grn_no") or inv.get("grn_no")
    else:
        grn_adj = float(grn_entry or 0)
        grn_date = inv.get("grn_date")
        grn_no = inv.get("grn_no")

    grand = float(inv.get("grand_total") or 0)
    if grn_adj == 0.0 and inv.get("grn_adjustment"):
        grn_adj = float(inv.get("grn_adjustment") or 0.0)
    cn_total = float(inv.get("credit_note_total") or 0.0)

    net_after_grn = max(0.0, round(grand - grn_adj - cn_total, 2))
    outstanding = max(0.0, round(net_after_grn - paid, 2))
    inv["received_amount"] = round(paid, 2)
    inv["grn_adjustment"] = round(grn_adj, 2)
    inv["credit_note_total"] = round(cn_total, 2)
    inv["credit_notes_count"] = int(inv.get("credit_notes_count") or 0)
    inv["sales_return_recorded"] = cn_total > 0 or bool(inv.get("sales_return_recorded"))
    inv["net_amount"] = net_after_grn
    inv["outstanding"] = outstanding
    inv["grn_date"] = grn_date
    inv["grn_no"] = grn_no
    inv["grn_recorded"] = bool(grn_date)

    credit_days = int(inv.get("payment_terms_days") or 45)
    if grn_date:
        due = _due_iso(grn_date, credit_days)
        inv["due_date"] = due
    elif inv.get("is_direct_invoice") or inv.get("due_date"):
        due = inv.get("due_date")
        if not due and inv.get("invoice_iso_date"):
            due = _due_iso(inv.get("invoice_iso_date"), credit_days)
        elif not due and inv.get("invoice_date"):
            inv_iso = _invoice_iso_date(inv.get("invoice_date"))
            due = _due_iso(inv_iso, credit_days)
        inv["due_date"] = due
    else:
        due = None
        inv["due_date"] = None

    today_iso = datetime.now().date().isoformat()
    if inv.get("status") == "voided" or inv.get("active") is False:
        inv["status"] = "voided"
        inv["outstanding"] = 0.0
    elif outstanding <= 0.01:
        inv["status"] = "paid"
    elif paid > 0.01:
        inv["status"] = "partial"
    elif due and due < today_iso:
        inv["status"] = "overdue"
    else:
        inv["status"] = "pending"

    if due:
        try:
            days = (datetime.fromisoformat(due).date() - datetime.now().date()).days
            inv["days_to_due"] = days
        except Exception:
            inv["days_to_due"] = None
    else:
        inv["days_to_due"] = None

    snap = inv.get("line_items_snapshot") or inv.get("line_items") or []
    tot_q = inv.get("total_quantity") or inv.get("total_pairs") or 0
    if snap:
        computed_tot = 0
        for li in snap:
            q = int(li.get("quantity") if li.get("quantity") is not None else (li.get("qty") or 0))
            li["quantity"] = q
            li["qty"] = q
            computed_tot += q
        if not tot_q:
            tot_q = computed_tot
        if not inv.get("line_items_snapshot"):
            inv["line_items_snapshot"] = snap
    inv["total_quantity"] = tot_q
    inv["total_pairs"] = tot_q
    inv["quantity"] = tot_q

    return inv


async def _aggregate_payments_for_invoices(invoice_ids: list[str], db=None) -> dict[str, float]:
    """Returns invoice_id -> total received (across all payments)."""
    if not invoice_ids:
        return {}
    if db is None:
        db = getattr(__import__("server"), "db")
    payments = await db.payments.find({"invoice_ids": {"$in": invoice_ids}}).to_list(5000)
    out: dict[str, float] = {iid: 0.0 for iid in invoice_ids}
    for p in payments:
        allocs = p.get("allocations") or {}
        if allocs:
            for iid, amt in allocs.items():
                if iid in out:
                    out[iid] += float(amt or 0)
        else:
            amt = float(p.get("amount") or 0)
            ids = [i for i in (p.get("invoice_ids") or []) if i in out]
            if ids:
                share = amt / len(ids)
                for iid in ids:
                    out[iid] += share
    return out


async def _aggregate_grn_adjustments(invoice_ids: list[str], db=None) -> dict[str, dict]:
    """Returns invoice_id -> {adjustment: float, base_adjustment: float, tax_adjustment: float, grn_date: str, grn_no: str, short_pcs: int} across all GRNs.
    Adjustment is gross (inclusive of GST) so that:
        net_amount = grand_total - adjustment
    exactly matches the payment received for accepted quantity without leaving any GST discrepancy.
    """
    if not invoice_ids:
        return {}
    if db is None:
        db = getattr(__import__("server"), "db")

    str_ids = [str(i) for i in invoice_ids if i]
    query_oids = []
    for i in str_ids:
        if ObjectId.is_valid(i):
            try:
                query_oids.append(oid(i))
            except Exception:
                pass
        query_oids.append(i)

    invoices = await db.invoices.find({"_id": {"$in": query_oids}}).to_list(5000)
    inv_by_id: dict[str, dict] = {}
    inv_nos_map: dict[str, str] = {}
    for d in invoices:
        sid = str(d["_id"])
        inv_by_id[sid] = d
        if d.get("invoice_no"):
            inv_nos_map[d["invoice_no"]] = sid

    grn_search_ids = list(inv_by_id.keys()) + list(inv_nos_map.keys()) + str_ids
    grn_or = [{"invoice_id": {"$in": grn_search_ids}}]
    if inv_nos_map:
        grn_or.append({"invoice_no": {"$in": list(inv_nos_map.keys())}})

    grns = await db.grns.find({"$or": grn_or}).sort("created_at", 1).to_list(5000)

    # Retain the most recent GRN per normalized invoice id to avoid duplicate accumulation
    latest_grn_by_iid: dict[str, dict] = {}
    for g in grns:
        raw_iid = str(g.get("invoice_id") or "")
        inv_no = g.get("invoice_no")
        norm_iid = raw_iid if raw_iid in inv_by_id else inv_nos_map.get(inv_no, raw_iid)
        latest_grn_by_iid[norm_iid] = g

    out: dict[str, dict] = {
        iid: {
            "adjustment": 0.0,
            "base_adjustment": 0.0,
            "tax_adjustment": 0.0,
            "grn_date": None,
            "grn_no": None,
            "short_pcs": 0,
        }
        for iid in str_ids
    }

    for iid, g in latest_grn_by_iid.items():
        if iid in out:
            if g.get("grn_date"):
                out[iid]["grn_date"] = g.get("grn_date")
            if g.get("grn_no"):
                out[iid]["grn_no"] = g.get("grn_no")

        inv = inv_by_id.get(iid)
        if not inv:
            continue

        inv_subtotal = float(inv.get("subtotal") or 0.0)
        inv_grand = float(inv.get("grand_total") or 0.0)
        inv_tax_ratio = (inv_grand / inv_subtotal) if (inv_subtotal > 0 and inv_grand > 0) else 1.0

        inv_tax_pct = float(inv.get("cgst_rate") or 0.0) + float(inv.get("sgst_rate") or 0.0) + float(inv.get("igst_rate") or 0.0)
        if inv_tax_pct > 0:
            inv_tax_mult = 1.0 + (inv_tax_pct / 100.0)
        else:
            inv_tax_mult = inv_tax_ratio

        snapshot = inv.get("line_items_snapshot") or inv.get("line_items") or []
        by_exact: dict[tuple, dict] = {}
        by_sc_color: dict[tuple, dict] = {}
        by_sc: dict[str, dict] = {}

        for li in snapshot:
            sc = str(li.get("style_code") or "").strip().upper()
            color = str(li.get("color") or "").strip().upper()
            size = str(li.get("size") or "").strip()

            if sc and color and size:
                by_exact[(sc, color, size)] = li
            if sc and color:
                by_sc_color[(sc, color)] = li
            if sc:
                by_sc[sc] = li

        total_short_base = 0.0
        total_short_gross = 0.0
        total_short_pcs = 0

        for idx, ln in enumerate(g.get("line_items", [])):
            disp = int(ln.get("dispatched_qty", 0) or 0)
            recv = int(ln.get("received_qty") if ln.get("received_qty") is not None else disp)
            rej = int(ln.get("rejected_qty", 0) or 0)
            acc = int(ln.get("accepted_qty") if ln.get("accepted_qty") is not None else (recv - rej))
            short = max(0, disp - acc)

            if short <= 0:
                continue

            total_short_pcs += short

            sc = str(ln.get("style_code") or "").strip().upper()
            color = str(ln.get("color") or "").strip().upper()
            size = str(ln.get("size") or "").strip()

            matched_li = by_exact.get((sc, color, size)) or by_sc_color.get((sc, color)) or by_sc.get(sc)
            if not matched_li and idx < len(snapshot):
                matched_li = snapshot[idx]

            unit_price = float((matched_li or {}).get("unit_price") or (matched_li or {}).get("rate") or 0.0)

            li_tax_pct = (
                float((matched_li or {}).get("cgst_rate") or 0.0)
                + float((matched_li or {}).get("sgst_rate") or 0.0)
                + float((matched_li or {}).get("igst_rate") or 0.0)
            )
            if li_tax_pct > 0:
                tax_mult = 1.0 + (li_tax_pct / 100.0)
            else:
                tax_mult = inv_tax_mult

            line_base_short = short * unit_price
            line_gross_short = line_base_short * tax_mult

            total_short_base += line_base_short
            total_short_gross += line_gross_short

        if iid in out:
            out[iid]["base_adjustment"] = round(total_short_base, 2)
            out[iid]["adjustment"] = round(total_short_gross, 2)
            out[iid]["tax_adjustment"] = round(total_short_gross - total_short_base, 2)
            out[iid]["short_pcs"] = total_short_pcs

    return out


async def _generate_invoice_payload(po: dict, job_ids: list[str] | None, db=None) -> tuple[dict, list[dict]]:
    """Returns (po-augmented, line_items) for invoice generation, grouped by (style_code, color)."""
    if db is None:
        db = getattr(__import__("server"), "db")
    po_items = po.get("line_items", [])
    po_price_idx = {}
    for li in po_items:
        key = (li.get("style_code"), li.get("color"), str(li.get("size", "")))
        po_price_idx[key] = li

    raw_items = []
    if job_ids:
        obj_ids = []
        for jid in job_ids:
            try:
                obj_ids.append(oid(jid))
            except HTTPException:
                continue
        jobs = await db.production_jobs.find({"_id": {"$in": obj_ids}}).to_list(2000)
        for j in jobs:
            key = (j.get("style_code"), j.get("color"), str(j.get("size", "")))
            li_src = po_price_idx.get(key, {})
            comp = j.get("completed_qty")
            billing_mode = po.get("billing_mode")
            if billing_mode == "ordered_qty":
                qty = int(j.get("quantity", 0) or 0)
            elif comp is not None:
                qty = int(comp)
            else:
                stage = j.get("stage")
                qty = int(j.get("quantity", 0) or 0) if stage in ("qc_pack", "dispatched") else 0
            unit_price = li_src.get("unit_price") or j.get("unit_price") or 0
            raw_items.append({
                "style_code": j.get("style_code", ""),
                "description": j.get("description") or li_src.get("description", ""),
                "color": j.get("color", ""),
                "size": str(j.get("size", "")),
                "hsn_code": li_src.get("hsn_code", "") or "64029990",
                "quantity": qty,
                "unit_price": unit_price,
                "amount": round(qty * unit_price, 2),
                "mrp": li_src.get("mrp", ""),
            })
    else:
        pid = str(po.get("_id") or po.get("id") or "")
        jobs = []
        if pid:
            try:
                jobs = await db.production_jobs.find({"po_id": pid}).to_list(5000)
            except Exception:
                jobs = []
        if jobs:
            for j in jobs:
                key = (j.get("style_code"), j.get("color"), str(j.get("size", "")))
                li_src = po_price_idx.get(key, {})
                comp = j.get("completed_qty")
                billing_mode = po.get("billing_mode")
                if billing_mode == "ordered_qty":
                    qty = int(j.get("quantity", 0) or 0)
                elif comp is not None:
                    qty = int(comp)
                else:
                    stage = j.get("stage")
                    qty = int(j.get("quantity", 0) or 0) if stage in ("qc_pack", "dispatched") else 0
                unit_price = li_src.get("unit_price") or j.get("unit_price") or 0
                raw_items.append({
                    "style_code": j.get("style_code", ""),
                    "description": j.get("description") or li_src.get("description", ""),
                    "color": j.get("color", ""),
                    "size": str(j.get("size", "")),
                    "hsn_code": li_src.get("hsn_code", "") or "64029990",
                    "quantity": qty,
                    "unit_price": unit_price,
                    "amount": round(qty * unit_price, 2),
                    "mrp": li_src.get("mrp", ""),
                })
        else:
            billing_mode = po.get("billing_mode")
            for li in po_items:
                comp = li.get("completed_qty")
                if billing_mode == "ordered_qty":
                    qty = int(li.get("quantity", 0) or 0)
                elif comp is not None:
                    qty = int(comp)
                else:
                    qty = int(li.get("quantity", 0) or 0)
                unit_price = li.get("unit_price", 0)
                raw_items.append({
                    "style_code": li.get("style_code", ""),
                    "description": li.get("description", ""),
                    "color": li.get("color", ""),
                    "size": str(li.get("size", "")),
                    "hsn_code": li.get("hsn_code", "") or "64029990",
                    "quantity": qty,
                    "unit_price": unit_price,
                    "amount": round(qty * unit_price, 2),
                    "mrp": li.get("mrp", ""),
                })

    # Group by (style_code, color) — 1 row per single style single color
    grouped: dict = {}
    for item in raw_items:
        sc = (item.get("style_code") or "").strip()
        color = (item.get("color") or "").strip()
        g_key = (sc, color)

        desc = (item.get("description") or "").strip()
        clean_desc = re.sub(r'(\s+\d+|\s*/?\s*Sz\s*\d+)+$', '', desc, flags=re.IGNORECASE).strip()

        if g_key not in grouped:
            grouped[g_key] = {
                "style_code": sc,
                "description": clean_desc,
                "color": color,
                "hsn_code": item.get("hsn_code", "") or "64029990",
                "quantity": 0,
                "unit_price": float(item.get("unit_price") or 0),
                "mrp": item.get("mrp", ""),
            }
        grouped[g_key]["quantity"] += int(item.get("quantity", 0) or 0)
        if clean_desc and not grouped[g_key]["description"]:
            grouped[g_key]["description"] = clean_desc

    line_items = []
    for g in grouped.values():
        qty = g["quantity"]
        unit_price = float(g["unit_price"] or 0)
        line_items.append({
            "style_code": g["style_code"],
            "description": g["description"],
            "color": g["color"],
            "hsn_code": g["hsn_code"],
            "quantity": qty,
            "unit_price": unit_price,
            "amount": round(qty * unit_price, 2),
            "mrp": g["mrp"],
        })

    return po, line_items


async def _enrich_cartons_with_mapped_sku(cartons: list[dict], db=None) -> list[dict]:
    """Enrich carton dicts with mapped_from_sku / external_sku if available from jobs/pos/sku_map."""
    if not cartons:
        return cartons
    if db is None:
        db = getattr(__import__("server"), "db")

    job_ids = list({str(c["job_id"]) for c in cartons if c.get("job_id")})
    job_docs = []
    if job_ids:
        valid_oids = [oid(j) for j in job_ids if ObjectId.is_valid(j)]
        if valid_oids:
            job_docs = await db.production_jobs.find({"_id": {"$in": valid_oids}}).to_list(10000)
    job_map = {str(j["_id"]): j for j in job_docs}

    po_ids = list(
        {str(j.get("po_id")) for j in job_docs if j.get("po_id")} |
        {str(c.get("po_id")) for c in cartons if c.get("po_id")}
    )
    po_docs = []
    if po_ids:
        valid_poids = [oid(p) for p in po_ids if ObjectId.is_valid(p)]
        if valid_poids:
            po_docs = await db.pos.find({"_id": {"$in": valid_poids}}).to_list(1000)
    po_map = {str(p["_id"]): p for p in po_docs}

    style_ids = list(
        {str(j.get("style_id")) for j in job_docs if j.get("style_id")} |
        {str(c.get("style_id")) for c in cartons if c.get("style_id")}
    )
    sku_mappings = []
    if style_ids:
        sku_mappings = await db.sku_map.find(
            {"style_id": {"$in": [s for s in style_ids if s]}}
        ).to_list(10000)
    sku_map_by_style_id = {str(m.get("style_id")): m.get("external_sku") for m in sku_mappings if m.get("external_sku")}

    for c in cartons:
        c_style = str(c.get("style_code") or "").strip()
        existing = (
            c.get("mapped_from_sku") or
            c.get("external_sku") or
            (c.get("po_style_code") if str(c.get("po_style_code") or "").strip() != c_style else None) or
            (c.get("customer_style_code") if str(c.get("customer_style_code") or "").strip() != c_style else None) or
            (c.get("buyer_style_code") if str(c.get("buyer_style_code") or "").strip() != c_style else None)
        )
        if existing and str(existing).strip():
            c["po_style_code"] = str(existing).strip()
            c["mapped_from_sku"] = str(existing).strip()
            c["external_sku"] = str(existing).strip()
            continue

        job = job_map.get(str(c.get("job_id")))
        if job:
            j_style = str(job.get("style_code") or "").strip()
            mapped_sku = (
                job.get("mapped_from_sku") or
                job.get("external_sku") or
                (job.get("po_style_code") if str(job.get("po_style_code") or "").strip() != j_style else None) or
                job.get("buyer_style")
            )
            if mapped_sku and str(mapped_sku).strip():
                c["po_style_code"] = str(mapped_sku).strip()
                c["mapped_from_sku"] = str(mapped_sku).strip()
                c["external_sku"] = str(mapped_sku).strip()
                continue

        po = po_map.get(str((job.get("po_id") if job else None) or c.get("po_id")))
        po_items = (po.get("original_line_items") or po.get("line_items")) if po else []
        if po and po_items:
            c_color = str(c.get("color") or "").strip().upper()
            c_size = str(c.get("size", "")).strip()

            def _extract_li(li):
                for attr in ("external_sku", "mapped_from_sku", "customer_style_code", "buyer_style_code", "raw_style_code", "external_code", "po_style_code"):
                    v = li.get(attr)
                    if v and str(v).strip() and str(v).strip() != c_style:
                        return str(v).strip()
                return None

            mapped_sku = None
            # Pass 1: exact match with size
            for li in po_items:
                if (str(li.get("style_code") or "").strip() == c_style and
                    str(li.get("color") or "").strip().upper() == c_color and
                    str(li.get("size", "")).strip() == c_size):
                    mapped_sku = _extract_li(li)
                    if mapped_sku:
                        break

            # Pass 2: match style and color
            if not mapped_sku:
                for li in po_items:
                    if (str(li.get("style_code") or "").strip() == c_style and
                        str(li.get("color") or "").strip().upper() == c_color):
                        mapped_sku = _extract_li(li)
                        if mapped_sku:
                            break

            # Pass 3: match style only
            if not mapped_sku:
                for li in po_items:
                    if str(li.get("style_code") or "").strip() == c_style:
                        mapped_sku = _extract_li(li)
                        if mapped_sku:
                            break

            if mapped_sku:
                c["po_style_code"] = mapped_sku
                c["mapped_from_sku"] = mapped_sku
                c["external_sku"] = mapped_sku
                continue

        sid = str((job.get("style_id") if job else None) or c.get("style_id") or "")
        if sid in sku_map_by_style_id:
            c["po_style_code"] = sku_map_by_style_id[sid]
            c["mapped_from_sku"] = sku_map_by_style_id[sid]
            c["external_sku"] = sku_map_by_style_id[sid]
            continue

    return cartons


async def _enrich_invoice_client_metadata(inv_doc: dict, db) -> dict:
    """Ensure client_gstin, billing_address, and place_of_supply are populated from PO or Client Master."""
    if not inv_doc or db is None:
        return inv_doc
    gstin = (inv_doc.get("client_gstin") or inv_doc.get("gstin") or "").strip().upper()
    billing_addr = inv_doc.get("billing_address") or inv_doc.get("client_address") or ""
    place_of_supply = inv_doc.get("place_of_supply") or inv_doc.get("client_state") or ""

    if (not gstin or not billing_addr) and inv_doc.get("po_id"):
        try:
            po_doc = await db.pos.find_one({"_id": oid(str(inv_doc["po_id"]))})
            if po_doc:
                gstin = gstin or (po_doc.get("client_gstin") or po_doc.get("gstin") or "").strip().upper()
                billing_addr = billing_addr or po_doc.get("client_address") or po_doc.get("billing_address") or po_doc.get("shipping_address") or ""
                place_of_supply = place_of_supply or po_doc.get("client_state") or ""
        except Exception:
            pass

    if (not gstin or not billing_addr) and (inv_doc.get("client_id") or inv_doc.get("client_name")):
        try:
            c_doc = None
            if inv_doc.get("client_id"):
                c_doc = await db.clients.find_one({"_id": oid(str(inv_doc["client_id"]))})
            if not c_doc and inv_doc.get("client_name"):
                cname = str(inv_doc["client_name"]).strip()
                c_doc = await db.clients.find_one({
                    "$or": [
                        {"company_name": {"$regex": f"^{re.escape(cname)}$", "$options": "i"}},
                        {"name": {"$regex": f"^{re.escape(cname)}$", "$options": "i"}},
                    ]
                })
            if c_doc:
                gstin = gstin or (c_doc.get("gstin") or "").strip().upper()
                billing_addr = billing_addr or c_doc.get("billing_address") or c_doc.get("shipping_address") or ""
                place_of_supply = place_of_supply or c_doc.get("state") or ""
        except Exception:
            pass

    updates = {}
    if gstin and inv_doc.get("client_gstin") != gstin:
        inv_doc["client_gstin"] = gstin
        updates["client_gstin"] = gstin
    if billing_addr and not inv_doc.get("billing_address"):
        inv_doc["billing_address"] = billing_addr
        updates["billing_address"] = billing_addr
    if place_of_supply and not inv_doc.get("place_of_supply"):
        inv_doc["place_of_supply"] = place_of_supply
        updates["place_of_supply"] = place_of_supply

    if updates and inv_doc.get("_id"):
        try:
            await db.invoices.update_one({"_id": inv_doc["_id"]}, {"$set": updates})
        except Exception:
            pass
    return inv_doc


async def queue_invoice_sync(inv_doc: dict, db=None) -> None:
    """Enqueues an invoice into outbox_events and attempts immediate sync to Supabase."""
    if not inv_doc:
        return
    if db is None:
        db = getattr(__import__("server"), "db")
    try:
        import json
        from bson import json_util
        inv_doc = await _enrich_invoice_client_metadata(inv_doc, db)
        inv_id_str = str(inv_doc.get("_id") or inv_doc.get("id"))
        payload = json.loads(json_util.dumps(inv_doc))

        event_doc = {
            "type": "invoice_created",
            "collection": "invoices",
            "doc_id": inv_id_str,
            "payload": payload,
            "status": "pending",
            "retries": 0,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        evt_res = await db.outbox_events.insert_one(event_doc)

        # Attempt immediate sync to Supabase if available
        try:
            from services.supabase_invoice_service import sync_direct_invoice_to_supabase
            res = sync_direct_invoice_to_supabase(payload)
            if res:
                await db.outbox_events.update_one(
                    {"_id": evt_res.inserted_id},
                    {"$set": {
                        "status": "processed",
                        "processed_at": now_iso(),
                        "updated_at": now_iso(),
                    }}
                )
                log.info("Directly synced invoice %s (%s) to Supabase sales_invoices.", inv_doc.get("invoice_no"), inv_id_str)
        except Exception as sync_err:
            log.debug("Immediate Supabase sync deferred to outbox processor: %s", sync_err)
    except Exception as se:
        log.warning("Failed to queue invoice for Supabase sync: %s", se)


async def _flag_jobs(
    job_ids: list,
    field: str,
    invoice_id: Optional[str] = None,
    invoice_no: Optional[str] = None,
    dispatch_record_id: Optional[str] = None,
    db=None,
) -> None:
    """Mark a batch of jobs with a timestamped field. If the other flag is also
    present, additionally mark archived=True/archived_at."""
    if not job_ids:
        return
    if db is None:
        db = getattr(__import__("server"), "db")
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
        if invoice_id:
            update_fields["invoice_id"] = str(invoice_id)
        if invoice_no:
            update_fields["invoice_no"] = str(invoice_no)
        if dispatch_record_id:
            update_fields["dispatch_record_id"] = str(dispatch_record_id)

    await db.production_jobs.update_many(
        {"_id": {"$in": obj_ids}},
        {"$set": update_fields},
    )
    
    if field == "invoice_generated_at":
        hist_note = f"Invoice {invoice_no} generated and job dispatched" if invoice_no else "Invoice generated and job dispatched"
        for o_id in obj_ids:
            await db.production_jobs.update_one(
                {"_id": o_id},
                {"$push": {"history": {
                    "stage": "dispatched", "at": now, "by": "system",
                    "notes": hist_note,
                    "qc_pass": None, "rejected_qty": 0,
                }}}
            )

    docs = await db.production_jobs.find({"_id": {"$in": obj_ids}}).to_list(2000)
    archive_ids = [d["_id"] for d in docs if d.get("invoice_generated_at") and d.get("packing_generated_at")]
    if archive_ids:
        await db.production_jobs.update_many(
            {"_id": {"$in": archive_ids}},
            {"$set": {"archived": True, "archived_at": now}},
        )


async def _build_packing_payload(po: dict, job_ids: list[str] | None, db=None) -> dict:
    """Build a PO-like dict suitable for the packing list generator."""
    po_aug, items = await _generate_invoice_payload(po, job_ids, db=db)
    out = dict(po_aug)
    out["original_line_items"] = po.get("original_line_items") or po.get("line_items", [])
    out["invoice_line_items"] = items
    out["line_items"] = po.get("original_line_items") or po.get("line_items", [])
    out["total_quantity"] = sum((li.get("quantity") or 0) for li in items)
    return out


def _packing_options_from_payload(p) -> dict:
    """Pull all manual / shipping fields from the request payload."""
    return {
        "carton_dim": p.carton_dim,
        "pcs_per_box": p.pcs_per_box,
        "net_wt_per_carton": p.net_wt_per_carton,
        "gross_wt_per_carton": p.gross_wt_per_carton,
        "dispatch_date": p.dispatch_date or "",
        "transporter": p.transporter or "",
        "vehicle_no": p.vehicle_no or "",
        "driver_name": p.driver_name or "",
        "driver_phone": p.driver_phone or "",
        "site_code": p.site_code or "",
        "destination": p.destination or "",
        "port": p.port or "",
        "notes": p.notes or "",
    }


async def _auto_pick_template(client_name: str, db=None) -> Optional[str]:
    """Return template_id whose alias matches client_name; case-insensitive."""
    if not client_name:
        return None
    if db is None:
        db = getattr(__import__("server"), "db")
    docs = await db.packing_templates.find({}).to_list(200)
    cn = client_name.upper()
    best = None
    for d in docs:
        aliases = [a.upper().strip() for a in (d.get("aliases") or []) if a and a.strip()]
        if not aliases:
            if d.get("client_name", "").strip().upper() == cn:
                return str(d["_id"])
            continue
        if any(a in cn or cn in a for a in aliases):
            best = str(d["_id"])
            break
    return best


async def _generate_packing_bytes(payload_po: dict, options: dict, template_id: Optional[str], cartons: Optional[list] = None, invoice_no: str = "", db=None) -> bytes:
    """Resolve template (explicit or auto) and produce the xlsx bytes."""
    if db is None:
        db = getattr(__import__("server"), "db")
    if cartons is not None:
        cartons = await _enrich_cartons_with_mapped_sku(cartons, db=db)
    tpl_id = template_id
    if not tpl_id:
        tpl_id = await _auto_pick_template(payload_po.get("client_name", ""), db=db)
    if tpl_id:
        tdoc = await db.packing_templates.find_one({"_id": oid(tpl_id)})
        if not tdoc:
            raise HTTPException(404, "Packing template not found")
        tpl_bytes = base64.b64decode(tdoc["file_b64"])
        return build_from_template(tpl_bytes, payload_po, options, cartons=cartons)
    if cartons is not None:
        return build_dispatch_packing_list(cartons, payload_po, invoice_no, options)
    return build_default_packing_list(payload_po, options)


# ── Invoice Endpoints ─────────────────────────────────────────────────────
@invoice_packing_router.post("/admin/resync-invoice-sequence")
async def resync_invoice_sequence(request: Request):
    """Admin endpoint to audit and synchronize the invoice sequence counter with database records."""
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = _get_db(request)

    today = datetime.now(timezone.utc)
    yr = today.year
    fy_start = yr - 1 if today.month < 4 else yr
    fy_end = fy_start + 1
    fy_label = f"{str(fy_start)[-2:]}-{str(fy_end)[-2:]}"
    min_seq = 16 if fy_label == "26-27" else 1

    max_existing = await _get_max_invoice_seq(fy_label, db=db)
    target_seq = max(min_seq - 1, max_existing)

    counter_id = f"invoice_{fy_label}"
    await db.counters.update_one(
        {"_id": counter_id},
        {"$set": {"seq": target_seq}},
        upsert=True,
    )

    return {
        "ok": True,
        "fy_label": fy_label,
        "max_existing_seq": max_existing,
        "synced_counter_seq": target_seq,
        "next_invoice_will_be": f"SSK{fy_label}-{target_seq + 1:03d}",
    }


@invoice_packing_router.get("/invoices/duplicates")
async def get_duplicate_invoices_summary(request: Request):
    """Identify any active duplicate invoice_no groups for admin audit/cleanup."""
    await _get_user(request)
    db = _get_db(request)
    docs = await db.invoices.find(
        {"status": {"$nin": ["voided", "cancelled"]}, "active": {"$ne": False}},
        {"invoice_no": 1, "invoice_date": 1, "client_name": 1, "po_number": 1, "grand_total": 1, "created_at": 1},
    ).to_list(10000)

    by_no: dict = {}
    for d in docs:
        ino = str(d.get("invoice_no") or "").strip()
        if not ino:
            continue
        by_no.setdefault(ino, []).append(d)

    dups = []
    for ino, items in by_no.items():
        if len(items) > 1:
            dups.append({
                "invoice_no": ino,
                "count": len(items),
                "invoice_ids": [str(x["_id"]) for x in items],
                "client_name": items[0].get("client_name"),
                "po_number": items[0].get("po_number"),
                "invoice_date": items[0].get("invoice_date"),
            })
    return {"duplicate_groups": dups, "duplicate_extra_count": sum(d["count"] - 1 for d in dups)}


@invoice_packing_router.post("/admin/deduplicate-invoices")
async def deduplicate_invoices(request: Request):
    """Safely void redundant duplicate invoice documents sharing an invoice_no while keeping canonical originals."""
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = _get_db(request)

    active_docs = await db.invoices.find(
        {"status": {"$nin": ["voided", "cancelled"]}, "active": {"$ne": False}},
        {"file_b64": 0},
    ).sort("created_at", 1).to_list(10000)

    by_no: dict = {}
    for d in active_docs:
        ino = str(d.get("invoice_no") or "").strip()
        if ino:
            by_no.setdefault(ino, []).append(d)

    pay_inv_ids = set()
    try:
        pay_docs = await db.payments.find({}, {"invoice_id": 1}).to_list(10000)
        pay_inv_ids = {str(p.get("invoice_id")) for p in pay_docs if p.get("invoice_id")}
    except Exception:
        pass

    grn_inv_ids = set()
    try:
        grn_docs = await db.grns.find({}, {"invoice_id": 1}).to_list(10000)
        grn_inv_ids = {str(g.get("invoice_id")) for g in grn_docs if g.get("invoice_id")}
    except Exception:
        pass

    voided_ids = []
    cleaned_numbers = []
    now = now_iso()

    for ino, items in by_no.items():
        if len(items) <= 1:
            continue

        # Score canonical keeper: payment > GRN recorded > has dispatch_record > earliest created_at
        def _rank(doc):
            sid = str(doc["_id"])
            return (
                1 if sid in pay_inv_ids else 0,
                1 if (doc.get("grn_recorded") or sid in grn_inv_ids) else 0,
                1 if doc.get("job_ids") else 0,
                str(doc.get("created_at") or "") * -1 if False else 0,
            )

        # Preserve earliest item as baseline, promote only if payment/GRN is on another clone
        best = max(items, key=lambda d: (
            1 if str(d["_id"]) in pay_inv_ids else 0,
            1 if (d.get("grn_recorded") or str(d["_id"]) in grn_inv_ids) else 0,
        ))
        best_id = str(best["_id"])
        cleaned_numbers.append(ino)

        for d in items:
            did = str(d["_id"])
            if did == best_id:
                continue
            await db.invoices.update_one(
                {"_id": d["_id"]},
                {"$set": {
                    "status": "voided",
                    "active": False,
                    "duplicate_cleanup": True,
                    "superseded_by_invoice_id": best_id,
                    "voided_at": now,
                    "voided_by": u.get("email", "system"),
                    "void_reason": f"Duplicate invoice cleanup — merged into canonical {ino} ({best_id})",
                }},
            )
            voided_ids.append(did)
            # Re-point any jobs/dispatch records referencing the voided clone back to the keeper
            try:
                await db.production_jobs.update_many(
                    {"invoice_id": did},
                    {"$set": {"invoice_id": best_id, "invoice_no": ino}},
                )
            except Exception:
                pass
            try:
                await db.dispatch_records.update_many(
                    {"invoice_id": did},
                    {"$set": {"invoice_id": best_id}},
                )
            except Exception:
                pass

    return {
        "ok": True,
        "cleaned_invoice_numbers": cleaned_numbers,
        "voided_duplicate_count": len(voided_ids),
        "voided_invoice_ids": voided_ids,
    }


@invoice_packing_router.get("/pos/{pid}/invoices")
async def list_po_invoices(pid: str, request: Request):
    await _get_user(request)
    db = _get_db(request)
    doc = await db.pos.find_one({"_id": oid(pid)})
    if not doc:
        raise HTTPException(404, "PO not found")
    po_number = doc.get("po_number")
    query_or = [{"po_id": pid}, {"po_id": oid(pid)}]
    if po_number:
        query_or.extend([{"po_numbers": po_number}, {"po_number": po_number}])
    
    # Also find jobs belonging to this PO so invoices generated from these jobs are linked
    jobs = []
    if hasattr(db, "production_jobs"):
        jobs = await db.production_jobs.find(
            {"$or": [{"po_id": pid}, {"po_id": oid(pid)}, {"po_number": po_number}]},
            {"_id": 1}
        ).to_list(5000)
    job_ids = [str(j["_id"]) for j in jobs]
    if job_ids:
        query_or.append({"job_ids": {"$in": job_ids}})
    
    docs = await db.invoices.find({"$or": query_or}, {"file_b64": 0}).sort("created_at", -1).to_list(100)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)

    # Attach dispatch records if present
    dr_map = {}
    if inv_ids:
        drs = await db.dispatch_records.find(
            {"invoice_id": {"$in": inv_ids}},
            {"invoice_file_b64": 0, "packing_list_file_b64": 0, "carton_labels_file_b64": 0, "carton_list_file_b64": 0}
        ).to_list(100)
        for dr in drs:
            dr_map[str(dr.get("invoice_id"))] = stringify(dr)

    decorated = []
    for d in docs:
        dec = _decorate_invoice(d, pay_map, grn_map)
        inv_id_str = str(d["_id"])
        if inv_id_str in dr_map:
            dec["dispatch_record"] = dr_map[inv_id_str]
            dec["dispatch_record_id"] = dr_map[inv_id_str].get("id") or dr_map[inv_id_str].get("_id")
        
        pairs_in_inv = 0
        for li in d.get("line_items_snapshot", []):
            pairs_in_inv += int(li.get("quantity") or 0)
        dec["pairs_count"] = pairs_in_inv
        decorated.append(dec)

    return decorated


@invoice_packing_router.get("/pos/{pid}/documents")
async def get_po_production_documents(pid: str, request: Request):
    """Retrieve all production documents (invoices, dispatch records, packing lists) linked to a PO."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.pos.find_one({"_id": oid(pid)})
    if not doc:
        raise HTTPException(404, "PO not found")
    po_number = doc.get("po_number")
    query_or = [{"po_id": pid}, {"po_id": oid(pid)}]
    if po_number:
        query_or.extend([{"po_numbers": po_number}, {"po_number": po_number}])
    
    jobs = []
    if hasattr(db, "production_jobs"):
        jobs = await db.production_jobs.find(
            {"$or": [{"po_id": pid}, {"po_id": oid(pid)}, {"po_number": po_number}]},
            {"_id": 1, "job_number": 1, "stage": 1, "status": 1, "quantity": 1, "completed_qty": 1, "style_code": 1, "color": 1, "size": 1}
        ).to_list(5000)
    job_ids = [str(j["_id"]) for j in jobs]
    if job_ids:
        query_or.append({"job_ids": {"$in": job_ids}})

    # Fetch Invoices
    docs = await db.invoices.find({"$or": query_or}, {"file_b64": 0}).sort("created_at", -1).to_list(100)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)

    # Fetch Dispatch Records
    dr_query = [{"po_ids": pid}, {"po_ids": oid(pid)}]
    if po_number:
        dr_query.extend([{"po_numbers": po_number}, {"po_numbers": {"$in": [po_number]}}])
    if job_ids:
        dr_query.append({"job_ids": {"$in": job_ids}})
    if inv_ids:
        dr_query.append({"invoice_id": {"$in": inv_ids}})

    dr_docs = await db.dispatch_records.find(
        {"$or": dr_query},
        {"invoice_file_b64": 0, "packing_list_file_b64": 0, "carton_labels_file_b64": 0, "carton_list_file_b64": 0}
    ).sort("dispatched_at", -1).to_list(100)

    dr_by_inv = {str(dr.get("invoice_id")): stringify(dr) for dr in dr_docs if dr.get("invoice_id")}

    decorated_invoices = []
    total_dispatched_pairs = 0
    for d in docs:
        dec = _decorate_invoice(d, pay_map, grn_map)
        inv_id_str = str(d["_id"])
        if inv_id_str in dr_by_inv:
            dec["dispatch_record"] = dr_by_inv[inv_id_str]
            dec["dispatch_record_id"] = dr_by_inv[inv_id_str].get("id") or dr_by_inv[inv_id_str].get("_id")
        
        pairs_in_inv = 0
        for li in d.get("line_items_snapshot", []):
            pairs_in_inv += int(li.get("quantity") or 0)
        dec["pairs_count"] = pairs_in_inv
        total_dispatched_pairs += pairs_in_inv
        decorated_invoices.append(dec)

    # Jobs summary
    stage_counts = {}
    total_job_pairs = 0
    completed_job_pairs = 0
    for j in jobs:
        st = j.get("stage", "cutting")
        stage_counts[st] = stage_counts.get(st, 0) + 1
        q = int(j.get("quantity") or 0)
        total_job_pairs += q
        if j.get("status") in ("completed", "dispatched"):
            completed_job_pairs += q

    return {
        "po_id": pid,
        "po_number": po_number,
        "client_name": doc.get("client_name"),
        "total_po_quantity": doc.get("total_quantity", total_job_pairs),
        "total_dispatched_pairs": total_dispatched_pairs,
        "jobs_summary": {
            "total_jobs": len(jobs),
            "stage_counts": stage_counts,
            "total_job_pairs": total_job_pairs,
            "completed_job_pairs": completed_job_pairs,
        },
        "invoices": decorated_invoices,
        "dispatch_records": [stringify(dr) for dr in dr_docs],
    }


@invoice_packing_router.get("/pos/{pid}/invoice.pdf", dependencies=[Depends(pdf_rate_limiter)])
async def po_invoice(pid: str, request: Request):
    u = await _get_user(request)
    db = _get_db(request)
    doc = await db.pos.find_one({"_id": oid(pid)})
    if not doc:
        raise HTTPException(404, "Not found")
    po = stringify(doc)

    po_number = po.get("po_number")
    query_or = [{"po_id": pid}]
    if po_number:
        query_or.extend([{"po_numbers": po_number}, {"po_number": po_number}])
    existing = await db.invoices.find({"$or": query_or}).sort("created_at", -1).to_list(100)

    if existing:
        inv = existing[0]
        file_b64 = inv.get("file_b64")
        if file_b64:
            pdf_bytes = base64.b64decode(file_b64)
        else:
            inv_no = inv.get("invoice_no") or po.get("invoice_no") or await next_invoice_no(db=db)
            inv_date = inv.get("invoice_date") or po.get("invoice_date") or datetime.now().strftime("%d/%m/%Y")
            po_payload, line_items = await _generate_invoice_payload(po, None, db=db)
            pdf_bytes = build_invoice(po_payload, inv_no, inv_date, line_items=line_items)
            encoded = base64.b64encode(pdf_bytes).decode("ascii")
            await db.invoices.update_one({"_id": inv["_id"]}, {"$set": {"file_b64": encoded}})
        inv_no = inv.get("invoice_no") or "invoice"
        return StreamingResponse(
            BytesIO(pdf_bytes), media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{inv_no}.pdf"'},
        )

    # Atomic lock to prevent duplicate invoice generation race condition
    lock_res = await db.pos.find_one_and_update(
        {"_id": oid(pid), "invoice_generation_lock": {"$ne": True}},
        {"$set": {"invoice_generation_lock": True}}
    )
    if not lock_res:
        raise HTTPException(429, "Invoice generation in progress. Please wait a few seconds and try again.")

    try:

        invoice_no = po.get("invoice_no")
        invoice_date = po.get("invoice_date")
        if not invoice_no:
            invoice_no = await next_invoice_no(db=db)
            invoice_date = datetime.now().strftime("%d/%m/%Y")
            await db.pos.update_one({"_id": oid(pid)}, {"$set": {"invoice_no": invoice_no, "invoice_date": invoice_date}})
            po["invoice_no"] = invoice_no
            po["invoice_date"] = invoice_date

        po, line_items = await _generate_invoice_payload(po, None, db=db)
        pdf_bytes = build_invoice(po, invoice_no, invoice_date, line_items=line_items)

        totals = _compute_invoice_totals(po, line_items)
        credit_days = _extract_credit_days(po.get("payment_terms", ""))
        invoice_iso = _invoice_iso_date(invoice_date)
        user_email = u.get("email", "system") if isinstance(u, dict) else "system"
        inv_doc = {
            "invoice_no": invoice_no,
            "invoice_date": invoice_date,
            "invoice_iso_date": invoice_iso,
            "due_date": None,
            "grn_date": None,
            "grn_recorded": False,
            "payment_terms_days": credit_days,
            "po_id": pid,
            "po_number": po.get("po_number"),
            "po_numbers": [po.get("po_number")] if po.get("po_number") else [],
            "client_name": po.get("client_name"),
            "job_ids": [],
            "line_items_snapshot": line_items,
            **totals,
            "transport_mode": "",
            "vehicle_no": "",
            "supply_date": "",
            "by": user_email,
            "created_at": now_iso(),
            "file_b64": base64.b64encode(pdf_bytes).decode("ascii"),
            "merged": False,
        }
        res = await db.invoices.insert_one(inv_doc)
        inv_doc["_id"] = res.inserted_id
        invoice_id = str(res.inserted_id)

        # Queue and sync invoice to Supabase sales_invoices
        await queue_invoice_sync(inv_doc, db=db)

        try:
            await db.pos.update_one(
                {"_id": oid(pid)},
                {"$set": {"invoice_no": invoice_no, "invoice_id": invoice_id, "invoice_date": invoice_date}}
            )
        except Exception:
            pass

        return StreamingResponse(
            BytesIO(pdf_bytes), media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{invoice_no}.pdf"'},
        )
    finally:
        await db.pos.update_one({"_id": oid(pid)}, {"$unset": {"invoice_generation_lock": ""}})


@invoice_packing_router.post("/invoices/job", dependencies=[Depends(pdf_rate_limiter)])
async def invoice_for_jobs(payload: InvoiceGenerate, request: Request):
    """Generate an invoice for a subset of production jobs (dispatched). Supports merging."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    po_doc = await db.pos.find_one({"_id": oid(payload.po_id)})
    if not po_doc:
        raise HTTPException(404, "PO not found")
    po = stringify(po_doc)

    idem_key = _extract_idempotency_key(payload, request)
    if idem_key:
        cached_inv = await db.invoices.find_one({"idempotency_key": idem_key})
        if cached_inv and cached_inv.get("file_b64"):
            raw_pdf = base64.b64decode(cached_inv["file_b64"])
            inv_no = cached_inv.get("invoice_no") or "invoice"
            return StreamingResponse(
                BytesIO(raw_pdf), media_type="application/pdf",
                headers={
                    "Content-Disposition": f'inline; filename="{inv_no}.pdf"',
                    "X-Invoice-Id": str(cached_inv["_id"]),
                    "X-Invoice-No": inv_no,
                    "X-Idempotent-Replay": "true",
                },
            )

    if payload.job_ids:
        active_drs = await _find_active_dispatches_for_jobs(db, payload.job_ids)
        for dr_existing in active_drs:
            if dr_existing.get("invoice_file_b64"):
                raw_pdf = base64.b64decode(dr_existing.get("invoice_file_b64") or "")
                if raw_pdf:
                    inv_no = dr_existing.get("invoice_no", "invoice")
                    return StreamingResponse(
                        BytesIO(raw_pdf), media_type="application/pdf",
                        headers={
                            "Content-Disposition": f'inline; filename="{inv_no}.pdf"',
                            "X-Dispatch-Record-Id": str(dr_existing["_id"]),
                            "X-Invoice-Id": str(dr_existing.get("invoice_id") or dr_existing["_id"]),
                            "X-Invoice-No": inv_no,
                            "X-Idempotent-Replay": "true",
                        },
                    )

        active_invs = await _find_active_invoices_for_jobs(db, payload.job_ids)
        if active_invs:
            inv_existing = active_invs[0]
            inv_no = inv_existing.get("invoice_no", "invoice")
            raw_pdf = base64.b64decode(inv_existing.get("file_b64") or "") if inv_existing.get("file_b64") else b""
            if not raw_pdf:
                po_reb, li_reb = await _generate_invoice_payload(po, payload.job_ids, db=db)
                inv_date_reb = inv_existing.get("invoice_date") or datetime.now().strftime("%d/%m/%Y")
                raw_pdf = build_invoice(
                    po_reb, inv_no, inv_date_reb,
                    transport_mode=payload.transport_mode or inv_existing.get("transport_mode", ""),
                    vehicle_no=payload.vehicle_no or inv_existing.get("vehicle_no", ""),
                    supply_date=payload.supply_date or inv_existing.get("supply_date", ""),
                    line_items=li_reb,
                )
                await db.invoices.update_one(
                    {"_id": inv_existing["_id"]},
                    {"$set": {"file_b64": base64.b64encode(raw_pdf).decode("ascii")}},
                )
            return StreamingResponse(
                BytesIO(raw_pdf), media_type="application/pdf",
                headers={
                    "Content-Disposition": f'inline; filename="{inv_no}.pdf"',
                    "X-Invoice-Id": str(inv_existing["_id"]),
                    "X-Invoice-No": inv_no,
                    "X-Idempotent-Replay": "true",
                },
            )

    po, line_items = await _generate_invoice_payload(po, payload.job_ids, db=db)
    custom_inv_no = (payload.invoice_no or "").strip()
    if custom_inv_no:
        dup = await db.invoices.find_one({
            "invoice_no": custom_inv_no,
            "status": {"$nin": ["voided", "cancelled"]},
            "active": {"$ne": False},
        })
        if dup:
            raise HTTPException(409, f"Invoice number '{custom_inv_no}' already exists")
        invoice_no = custom_inv_no
    else:
        invoice_no = await next_invoice_no(db=db)
    invoice_date = datetime.now().strftime("%d/%m/%Y")
    pdf_bytes = build_invoice(
        po, invoice_no, invoice_date,
        transport_mode=payload.transport_mode or "",
        vehicle_no=payload.vehicle_no or "",
        supply_date=payload.supply_date or "",
        line_items=line_items,
    )
    totals = _compute_invoice_totals(po, line_items)
    credit_days = _extract_credit_days(po.get("payment_terms", ""))
    invoice_iso = _invoice_iso_date(invoice_date)
    inv_doc = {
        "invoice_no": invoice_no, "invoice_date": invoice_date,
        "invoice_iso_date": invoice_iso,
        "due_date": None, "payment_terms_days": credit_days,
        "grn_date": None, "grn_recorded": False,
        "po_id": payload.po_id, "po_number": po.get("po_number"),
        "po_numbers": [po.get("po_number")],
        "client_name": po.get("client_name"),
        "job_ids": payload.job_ids or [],
        "line_items_snapshot": line_items,
        **totals,
        "transport_mode": payload.transport_mode, "vehicle_no": payload.vehicle_no,
        "supply_date": payload.supply_date,
        "by": u["email"], "created_at": now_iso(),
        "file_b64": base64.b64encode(pdf_bytes).decode("ascii"),
        "merged": False,
        "idempotency_key": idem_key,
    }
    res = await db.invoices.insert_one(inv_doc)
    inv_doc["_id"] = res.inserted_id
    invoice_id = str(res.inserted_id)

    # Queue and sync invoice to Supabase sales_invoices
    await queue_invoice_sync(inv_doc, db=db)

    # Link invoice to PO in db.pos
    if payload.po_id:
        try:
            await db.pos.update_one(
                {"_id": oid(payload.po_id)},
                {"$set": {"invoice_no": invoice_no, "invoice_id": invoice_id, "invoice_date": invoice_date}}
            )
        except Exception as po_err:
            log.warning("Failed to link invoice to PO %s: %s", payload.po_id, po_err)

    cartons = await db.packing_cartons.find({"job_id": {"$in": payload.job_ids or []}, "status": "packed"}).to_list(10000)
    for idx, carton in enumerate(cartons):
        await db.packing_cartons.update_one(
            {"_id": carton["_id"]},
            {"$set": {
                "status": "dispatched",
                "invoice_id": invoice_id,
                "box_number": idx + 1
            }}
        )
    await _flag_jobs(payload.job_ids or [], "invoice_generated_at", invoice_id=invoice_id, invoice_no=invoice_no, db=db)
    return StreamingResponse(
        BytesIO(pdf_bytes), media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{invoice_no}.pdf"',
            "X-Invoice-Id": invoice_id,
            "X-Invoice-No": invoice_no,
        },
    )


@invoice_packing_router.post("/invoices/direct", dependencies=[Depends(pdf_rate_limiter)])
async def create_direct_invoice(payload: DirectInvoiceIn, request: Request):
    """
    Generate and persist a direct tax invoice to a client without an upstream Purchase Order (PO).
    Applies latest footwear GST norms:
    - Default 5% total GST:
      - Intra-state (Uttar Pradesh / '09'): 2.5% CGST + 2.5% SGST (IGST = 0%)
      - Inter-state (Out-of-state): 5.0% IGST (CGST = 0%, SGST = 0%)
    - Selectable / Custom rates (e.g. 12%, 18%, 0%, or arbitrary float).
    """
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    # F-019: Idempotency check
    idem_key = _extract_idempotency_key(payload, request)
    if idem_key:
        cached_inv = await db.invoices.find_one({"idempotency_key": idem_key})
        if cached_inv:
            return JSONResponse(
                content={
                    "ok": True,
                    "invoice": _decorate_invoice(cached_inv, payments_map={}, grns_map={}),
                    "invoice_id": str(cached_inv["_id"]),
                    "invoice_no": cached_inv.get("invoice_no"),
                    "pdf_url": f"/api/invoices/{cached_inv['_id']}/file",
                    "idempotent_replay": True,
                },
                headers={
                    "X-Invoice-Id": str(cached_inv["_id"]),
                    "X-Invoice-No": cached_inv.get("invoice_no", ""),
                    "X-Idempotent-Replay": "true",
                }
            )

    client_name = (payload.client_name or "").strip()
    if not client_name:
        raise HTTPException(400, "Client name is required")

    client_gstin = (payload.client_gstin or "").strip().upper()
    contact_person = (payload.contact_person or "").strip()
    phone = (payload.phone or "").strip()
    email = (payload.email or "").strip()
    pan = (payload.pan or "").strip().upper()
    billing_address = (payload.billing_address or "").strip()
    shipping_address = (payload.shipping_address or billing_address).strip()

    # Determine supplier (seller) state code
    supplier_state_code = None
    if payload.supplier_state_code:
        supplier_state_code = extract_state_code(state_code=payload.supplier_state_code, fallback="09")
    else:
        try:
            profile = await db.settings.find_one({"_id": "company_profile"})
            if profile and isinstance(profile, dict):
                supplier_state_code = extract_state_code(
                    state_code=profile.get("state_code"),
                    gstin=profile.get("gstin"),
                    place_of_supply=profile.get("state"),
                    fallback="",
                )
        except Exception:
            pass
        if not supplier_state_code:
            from pdf_docs import COMPANY
            supplier_state_code = extract_state_code(
                state_code=COMPANY.get("state_code"),
                gstin=COMPANY.get("gstin"),
                place_of_supply=COMPANY.get("state"),
                fallback="09",
            )

    # Determine client (buyer) state code and place of supply
    client_state_code = extract_state_code(
        state_code=payload.client_state_code,
        gstin=client_gstin,
        place_of_supply=payload.place_of_supply,
        address=billing_address,
        fallback=supplier_state_code or "09",
    )
    client_state_name = INDIAN_STATES_MAP.get(client_state_code, "Uttar Pradesh")
    place_of_supply = (payload.place_of_supply or f"{client_state_code}-{client_state_name}").strip()

    # Determine tax mode and whether this transaction is intra-state (CGST + SGST) or inter-state (IGST)
    is_intra_state, tax_mode = determine_tax_mode(
        supplier_state_code=supplier_state_code,
        client_state_code=client_state_code,
        tax_mode=payload.tax_mode,
    )

    payment_terms_days = int(payload.payment_terms_days or 30)

    # 1. Optionally save or update client in master directory
    client_master_id = payload.client_id
    if payload.save_client_to_master:
        client_master_doc = {
            "company_name": client_name,
            "name": client_name,
            "contact_person": contact_person,
            "phone": phone,
            "email": email,
            "gstin": client_gstin,
            "pan": pan,
            "billing_address": billing_address,
            "shipping_address": shipping_address,
            "state": place_of_supply,
            "state_code": client_state_code,
            "payment_terms_days": payment_terms_days,
            "is_active": True,
            "updated_at": now_iso(),
        }
        if client_master_id:
            try:
                await db.clients.update_one({"_id": oid(client_master_id)}, {"$set": client_master_doc})
            except Exception:
                pass
        else:
            existing_c = None
            if client_gstin:
                existing_c = await db.clients.find_one({"gstin": client_gstin})
            if not existing_c:
                existing_c = await db.clients.find_one({"company_name": {"$regex": f"^{re.escape(client_name)}$", "$options": "i"}})
            if existing_c:
                client_master_id = str(existing_c["_id"])
                await db.clients.update_one({"_id": existing_c["_id"]}, {"$set": client_master_doc})
            else:
                client_master_doc["created_at"] = now_iso()
                c_res = await db.clients.insert_one(client_master_doc)
                client_master_id = str(c_res.inserted_id)

    # 2. Determine GST rates (Footwear norm: default 5% total -> 2.5% CGST + 2.5% SGST or 5% IGST)
    total_gst = float(payload.gst_rate if payload.gst_rate is not None else 5.0)
    if is_intra_state:
        if payload.cgst_rate is not None and payload.sgst_rate is not None:
            cgst_rate = float(payload.cgst_rate)
            sgst_rate = float(payload.sgst_rate)
        else:
            cgst_rate = round(total_gst / 2.0, 2)
            sgst_rate = round(total_gst / 2.0, 2)
        igst_rate = 0.0
    else:
        if payload.igst_rate is not None:
            igst_rate = float(payload.igst_rate)
        else:
            igst_rate = round(total_gst, 2)
        cgst_rate = 0.0
        sgst_rate = 0.0

    # 3. Calculate line items and totals
    subtotal = 0.0
    total_pairs = 0
    line_items_snapshot = []

    for item in payload.line_items:
        # F-024: Use canonical quantity, reject non-positive quantity
        canonical_qty = int(item.quantity or item.qty or 0)
        if canonical_qty <= 0:
            raise HTTPException(400, f"Line item quantity must be > 0 (got {canonical_qty})")
        amt = round(float(canonical_qty) * float(item.unit_price), 2)
        subtotal += amt
        total_pairs += canonical_qty
        
        i_cgst = round(amt * (cgst_rate / 100.0), 2) if cgst_rate else 0.0
        i_sgst = round(amt * (sgst_rate / 100.0), 2) if sgst_rate else 0.0
        i_igst = round(amt * (igst_rate / 100.0), 2) if igst_rate else 0.0
        i_total = round(amt + i_cgst + i_sgst + i_igst, 2)

        line_items_snapshot.append({
            "style_code": item.style_code,
            "color": item.color or "",
            "size": str(item.size or ""),
            "description": item.description or f"{item.style_code} Footwear",
            "hsn_code": item.hsn_code or "6403",
            "qty": canonical_qty,
            "quantity": canonical_qty,
            "unit_price": float(item.unit_price),
            "rate": float(item.unit_price),
            "amount": amt,
            "tax_value": amt,
            "cgst_rate": cgst_rate,
            "cgst_amt": i_cgst,
            "sgst_rate": sgst_rate,
            "sgst_amt": i_sgst,
            "igst_rate": igst_rate,
            "igst_amt": i_igst,
            "total": i_total,
        })

    subtotal = round(subtotal, 2)
    cgst_amount = round(subtotal * (cgst_rate / 100.0), 2) if cgst_rate else 0.0
    sgst_amount = round(subtotal * (sgst_rate / 100.0), 2) if sgst_rate else 0.0
    igst_amount = round(subtotal * (igst_rate / 100.0), 2) if igst_rate else 0.0
    grand_total = round(subtotal + cgst_amount + sgst_amount + igst_amount, 2)

    # 4. Dates & Sequence
    invoice_no = await next_invoice_no(db=db)
    
    if payload.invoice_date:
        invoice_date = payload.invoice_date
        if "-" in invoice_date and len(invoice_date.split("-")[0]) == 4:
            # YYYY-MM-DD -> DD/MM/YYYY
            p = invoice_date.split("-")
            invoice_date = f"{p[2]}/{p[1]}/{p[0]}"
    else:
        invoice_date = datetime.now().strftime("%d/%m/%Y")

    invoice_iso = _invoice_iso_date(invoice_date)
    due_date = payload.due_date or _due_iso(invoice_iso, payment_terms_days)

    eff_po_no = (payload.po_number or "").strip() or "DIRECT"

    # 5. Build PDF Document
    po_dict = {
        "po_number": eff_po_no,
        "po_date": invoice_date,
        "client_name": client_name,
        "client_address": billing_address,
        "billing_address": billing_address,
        "shipping_address": shipping_address,
        "client_gstin": client_gstin,
        "client_state": place_of_supply,
        "client_state_code": client_state_code,
        "supplier_state_code": supplier_state_code,
        "tax_mode": tax_mode,
        "is_intra_state": is_intra_state,
        "cgst_rate": cgst_rate,
        "sgst_rate": sgst_rate,
        "igst_rate": igst_rate,
        "line_items": line_items_snapshot,
    }
    pdf_bytes = build_invoice(
        po_dict, invoice_no, invoice_date,
        transport_mode=payload.transport_mode or "",
        vehicle_no=payload.vehicle_no or "",
        supply_date=payload.supply_date or "",
        line_items=line_items_snapshot,
    )

    # 6. Persist to MongoDB
    inv_doc = {
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "invoice_iso_date": invoice_iso,
        "due_date": due_date,
        "payment_terms_days": payment_terms_days,
        "is_direct_invoice": True,
        "grn_date": None,
        "grn_recorded": False,
        "po_id": None,
        "po_number": eff_po_no,
        "po_numbers": [eff_po_no],
        "client_id": client_master_id,
        "client_name": client_name,
        "contact_person": contact_person,
        "phone": phone,
        "email": email,
        "client_gstin": client_gstin,
        "billing_address": billing_address,
        "shipping_address": shipping_address,
        "place_of_supply": place_of_supply,
        "client_state_code": client_state_code,
        "supplier_state_code": supplier_state_code,
        "tax_mode": tax_mode,
        "is_intra_state": is_intra_state,
        "cgst_rate": cgst_rate,
        "cgst_amount": cgst_amount,
        "sgst_rate": sgst_rate,
        "sgst_amount": sgst_amount,
        "igst_rate": igst_rate,
        "igst_amount": igst_amount,
        "subtotal": subtotal,
        "total_amount": subtotal,
        "grand_total": grand_total,
        "net_amount": grand_total,
        "total_pairs": total_pairs,
        "total_quantity": total_pairs,
        "quantity": total_pairs,
        "line_items_snapshot": line_items_snapshot,
        "transport_mode": payload.transport_mode or "",
        "vehicle_no": payload.vehicle_no or "",
        "supply_date": payload.supply_date or "",
        "notes": payload.notes or "",
        "by": u["email"],
        "created_at": now_iso(),
        "file_b64": base64.b64encode(pdf_bytes).decode("ascii"),
        "merged": False,
        "idempotency_key": idem_key,
    }

    res = await db.invoices.insert_one(inv_doc)
    inv_doc["_id"] = res.inserted_id

    # 7. Outbox pattern for Supabase Financial Core sync
    await queue_invoice_sync(inv_doc, db=db)

    decorated = _decorate_invoice(inv_doc, payments_map={}, grns_map={})
    return JSONResponse(
        content={
            "ok": True,
            "invoice": decorated,
            "invoice_id": str(res.inserted_id),
            "invoice_no": invoice_no,
            "pdf_url": f"/api/invoices/{res.inserted_id}/file",
        },
        headers={
            "X-Invoice-Id": str(res.inserted_id),
            "X-Invoice-No": invoice_no,
        }
    )


@invoice_packing_router.put("/invoices/{id}/direct", dependencies=[Depends(pdf_rate_limiter)])
async def update_direct_invoice(id: str, payload: DirectInvoiceIn, request: Request):
    """Edit a direct tax invoice within 72 hours of creation. Locked after 72 hours."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    existing = await db.invoices.find_one({"_id": oid(id)})
    if not existing:
        raise HTTPException(404, "Invoice not found")
    if existing.get("status") == "voided" or existing.get("active") is False:
        raise HTTPException(400, "Cannot edit a deleted/voided invoice")
    if not existing.get("is_direct_invoice"):
        raise HTTPException(400, "Only direct invoices can be edited here")

    created_raw = existing.get("created_at")
    if created_raw:
        try:
            created_dt = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
            elapsed_hrs = (datetime.now(timezone.utc) - created_dt).total_seconds() / 3600.0
            if elapsed_hrs > 72.0:
                raise HTTPException(
                    403,
                    f"Edit window expired ({elapsed_hrs:.1f}h elapsed). Direct invoices can only be edited within 72 hours of creation.",
                )
        except HTTPException:
            raise
        except Exception:
            pass

    client_name = (payload.client_name or "").strip()
    if not client_name:
        raise HTTPException(400, "Client name is required")

    client_gstin = (payload.client_gstin or "").strip().upper()
    contact_person = (payload.contact_person or "").strip()
    phone = (payload.phone or "").strip()
    email = (payload.email or "").strip()
    pan = (payload.pan or "").strip().upper()
    billing_address = (payload.billing_address or "").strip()
    shipping_address = (payload.shipping_address or billing_address).strip()

    supplier_state_code = (payload.supplier_state_code or existing.get("supplier_state_code") or "09").strip()
    client_state_code = (payload.client_state_code or (client_gstin[:2] if len(client_gstin) >= 2 and client_gstin[:2].isdigit() else "09")).strip()
    place_of_supply = (payload.place_of_supply or existing.get("place_of_supply") or f"{client_state_code}-State").strip()

    tax_mode = (payload.tax_mode or "auto").lower()
    is_intra_state = (tax_mode == "intra") if tax_mode in ("intra", "inter") else (client_state_code == supplier_state_code)

    total_gst_rate = float(payload.gst_rate if payload.gst_rate is not None else 5.0)
    if payload.cgst_rate is not None or payload.sgst_rate is not None or payload.igst_rate is not None:
        cgst_rate = float(payload.cgst_rate or 0.0)
        sgst_rate = float(payload.sgst_rate or 0.0)
        igst_rate = float(payload.igst_rate or 0.0)
    else:
        if is_intra_state:
            cgst_rate = round(total_gst_rate / 2.0, 2)
            sgst_rate = round(total_gst_rate / 2.0, 2)
            igst_rate = 0.0
        else:
            cgst_rate = 0.0
            sgst_rate = 0.0
            igst_rate = round(total_gst_rate, 2)

    raw_items = payload.line_items or []
    if not raw_items:
        raise HTTPException(400, "At least one line item is required")

    line_items_snapshot = []
    subtotal = 0.0
    total_pairs = 0
    for it in raw_items:
        it_d = it.model_dump() if hasattr(it, "model_dump") else dict(it)
        qty = int(it_d.get("quantity") or it_d.get("qty") or 0)
        unit_price = float(it_d.get("unit_price") or it_d.get("rate") or 0.0)
        if qty <= 0:
            raise HTTPException(400, "Line item quantity must be greater than 0")
        amt = round(qty * unit_price, 2)
        subtotal += amt
        total_pairs += qty
        line_items_snapshot.append({
            "style_code": str(it_d.get("style_code") or "").strip(),
            "color": str(it_d.get("color") or "").strip(),
            "size": str(it_d.get("size") or "").strip(),
            "hsn_code": str(it_d.get("hsn_code") or "6403").strip(),
            "qty": qty,
            "quantity": qty,
            "unit_price": unit_price,
            "rate": unit_price,
            "amount": amt,
        })

    subtotal = round(subtotal, 2)
    cgst_amount = round(subtotal * (cgst_rate / 100.0), 2)
    sgst_amount = round(subtotal * (sgst_rate / 100.0), 2)
    igst_amount = round(subtotal * (igst_rate / 100.0), 2)
    grand_total = round(subtotal + cgst_amount + sgst_amount + igst_amount, 2)

    invoice_no = existing.get("invoice_no")
    invoice_date = (payload.invoice_date or existing.get("invoice_date") or datetime.now(timezone.utc).strftime("%d/%m/%Y")).strip()
    payment_terms_days = int(payload.payment_terms_days or existing.get("payment_terms_days") or 30)
    eff_po_no = (payload.po_number or "").strip() or "DIRECT"

    try:
        if "/" in invoice_date:
            inv_dt = datetime.strptime(invoice_date, "%d/%m/%Y")
        else:
            inv_dt = datetime.fromisoformat(invoice_date[:10])
    except Exception:
        inv_dt = datetime.now(timezone.utc)
    invoice_iso = inv_dt.date().isoformat()
    due_date = payload.due_date or (inv_dt + timedelta(days=payment_terms_days)).date().isoformat()

    po_dict = {
        "po_number": eff_po_no,
        "po_date": invoice_date,
        "client_name": client_name,
        "client_address": billing_address,
        "billing_address": billing_address,
        "shipping_address": shipping_address,
        "client_gstin": client_gstin,
        "client_state": place_of_supply,
        "client_state_code": client_state_code,
        "supplier_state_code": supplier_state_code,
        "tax_mode": tax_mode,
        "is_intra_state": is_intra_state,
        "cgst_rate": cgst_rate,
        "sgst_rate": sgst_rate,
        "igst_rate": igst_rate,
        "line_items": line_items_snapshot,
    }
    pdf_bytes = build_invoice(
        po_dict, invoice_no, invoice_date,
        transport_mode=payload.transport_mode or "",
        vehicle_no=payload.vehicle_no or "",
        supply_date=payload.supply_date or "",
        line_items=line_items_snapshot,
    )

    update_fields = {
        "invoice_date": invoice_date,
        "invoice_iso_date": invoice_iso,
        "due_date": due_date,
        "payment_terms_days": payment_terms_days,
        "po_number": eff_po_no,
        "po_numbers": [eff_po_no],
        "client_id": payload.client_id or existing.get("client_id"),
        "client_name": client_name,
        "contact_person": contact_person,
        "phone": phone,
        "email": email,
        "client_gstin": client_gstin,
        "billing_address": billing_address,
        "shipping_address": shipping_address,
        "place_of_supply": place_of_supply,
        "client_state_code": client_state_code,
        "supplier_state_code": supplier_state_code,
        "tax_mode": tax_mode,
        "is_intra_state": is_intra_state,
        "cgst_rate": cgst_rate,
        "cgst_amount": cgst_amount,
        "sgst_rate": sgst_rate,
        "sgst_amount": sgst_amount,
        "igst_rate": igst_rate,
        "igst_amount": igst_amount,
        "subtotal": subtotal,
        "total_amount": subtotal,
        "grand_total": grand_total,
        "net_amount": grand_total,
        "total_pairs": total_pairs,
        "total_quantity": total_pairs,
        "quantity": total_pairs,
        "line_items_snapshot": line_items_snapshot,
        "transport_mode": payload.transport_mode or "",
        "vehicle_no": payload.vehicle_no or "",
        "supply_date": payload.supply_date or "",
        "notes": payload.notes or "",
        "updated_at": now_iso(),
        "updated_by": u["email"],
        "file_b64": base64.b64encode(pdf_bytes).decode("ascii"),
    }

    await db.invoices.update_one({"_id": oid(id)}, {"$set": update_fields})
    updated_doc = await db.invoices.find_one({"_id": oid(id)})
    await queue_invoice_sync(updated_doc, db=db)

    decorated = _decorate_invoice(updated_doc, payments_map={}, grns_map={})
    return {
        "ok": True,
        "invoice": decorated,
        "invoice_id": id,
        "invoice_no": invoice_no,
        "pdf_url": f"/api/invoices/{id}/file",
    }


@invoice_packing_router.delete("/invoices/{id}")
async def delete_invoice(id: str, request: Request):
    return await _void_or_delete_invoice(id, request, is_void=False)


async def _void_or_delete_invoice(id: str, request: Request, is_void: bool = False):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = _get_db(request)

    inv = await db.invoices.find_one({"_id": oid(id)})
    if not inv:
        raise HTTPException(404, "Invoice not found")

    # Block deletion/cancellation once GRN is recorded for this invoice
    import inspect
    grn_count = 0
    grns_coll = getattr(db, "grns", None)
    if grns_coll is not None and hasattr(grns_coll, "count_documents"):
        cnt_res = grns_coll.count_documents({"$or": [{"invoice_id": id}, {"invoice_no": inv.get("invoice_no")}]})
        if inspect.isawaitable(cnt_res):
            grn_count = int(await cnt_res or 0)
    if inv.get("grn_recorded") or inv.get("grn_date") or grn_count > 0:
        raise HTTPException(
            400,
            "Cannot delete or cancel an invoice after GRN is recorded. Issue a GST Credit Note for returned goods instead.",
        )

    if not is_void:
        if not inv.get("is_direct_invoice"):
            raise HTTPException(
                400,
                "Kanban invoices cannot be deleted — use Cancel Invoice instead.",
            )
        created_at = inv.get("created_at")
        if created_at:
            try:
                created_dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - created_dt).total_seconds() > 72 * 3600:
                    raise HTTPException(
                        400,
                        "Direct invoice can only be deleted within 72 hours of creation.",
                    )
            except HTTPException:
                raise
            except Exception:
                pass
    
    job_ids = inv.get("job_ids", [])
    now = now_iso()
    job_ids = inv.get("job_ids", [])
    if job_ids:
        obj_ids = [oid(j) for j in job_ids]
        await db.production_jobs.update_many(
            {"_id": {"$in": obj_ids}},
            {"$set": {"stage": "qc_pack"}, "$unset": {"invoice_generated_at": ""}}
        )
        for o_id in obj_ids:
            await db.production_jobs.update_one(
                {"_id": o_id},
                {"$push": {"history": {
                    "stage": "qc_pack", "at": now, "by": u["email"],
                    "notes": f"Invoice {inv.get('invoice_no')} voided; stage reverted to QC & Pack",
                    "qc_pass": None, "rejected_qty": 0
                }}}
            )
    
    await db.packing_cartons.update_many(
        {"invoice_id": id},
        {"$set": {
            "status": "packed",
            "invoice_id": None,
            "box_number": None,
            "updated_at": now
        }}
    )
    
    # F-022: Preserve financial auditability: mark invoice voided, reverse payments, cancel dispatches
    await db.payments.update_many(
        {"invoice_id": id},
        {"$set": {"status": "reversed", "reversed_at": now, "reversed_by": u["email"]}}
    )
    await db.invoices.update_one(
        {"_id": oid(id)},
        {"$set": {"status": "voided", "voided_at": now, "voided_by": u["email"], "active": False}}
    )
    await db.dispatch_records.update_many(
        {"$or": [{"invoice_id": id}, {"invoice_no": inv.get("invoice_no")}]},
        {"$set": {"status": "cancelled", "cancelled_at": now, "cancelled_by": u["email"]}}
    )

    # Sync invoice voiding to Supabase financial core
    try:
        from services.supabase_invoice_service import void_invoice_in_supabase
        await db.outbox_events.insert_one({
            "type": "invoice_voided",
            "collection": "invoices",
            "doc_id": id,
            "payload": {
                "invoice_id": id,
                "invoice_no": inv.get("invoice_no"),
                "by": u["email"],
                "reason": "Invoice voided"
            },
            "status": "pending",
            "retries": 0,
            "created_at": now,
            "updated_at": now
        })
        try:
            void_res = void_invoice_in_supabase(id, voided_by=u["email"], reason="Invoice voided")
            if void_res:
                await db.outbox_events.update_one(
                    {"collection": "invoices", "doc_id": id, "type": "invoice_voided"},
                    {"$set": {"status": "processed", "processed_at": now, "updated_at": now}}
                )
        except Exception as ve:
            log.warning("Immediate Supabase invoice voiding failed (will retry via outbox): %s", ve)
    except Exception as se:
        log.warning("Could not queue invoice voiding event: %s", se)

    return {"ok": True, "status": "voided", "invoice_no": inv.get("invoice_no")}



async def _next_credit_note_no(db) -> str:
    today = datetime.now(timezone.utc)
    yr = today.year
    fy_start = yr - 1 if today.month < 4 else yr
    fy_label = f"{str(fy_start)[-2:]}-{str(fy_start + 1)[-2:]}"
    prefix = f"CN{fy_label}-"
    docs = await db.credit_notes.find({"credit_note_no": {"$regex": f"^{re.escape(prefix)}"}}, {"credit_note_no": 1}).to_list(5000)
    seqs = []
    for d in docs:
        m = re.search(r"(\d+)$", str(d.get("credit_note_no") or ""))
        if m:
            seqs.append(int(m.group(1)))
    seq = max(seqs) + 1 if seqs else 1
    return f"{prefix}{seq:03d}"


@invoice_packing_router.get("/invoices/{id}/credit-notes")
async def list_invoice_credit_notes(id: str, request: Request):
    """List all GST Credit Notes / Sales Returns issued against an invoice."""
    await _get_user(request)
    db = _get_db(request)
    docs = await db.credit_notes.find({"invoice_id": id}).sort("created_at", -1).to_list(200)
    return [stringify(d) for d in docs]


@invoice_packing_router.post("/invoices/{id}/credit-note")
async def create_invoice_credit_note(id: str, request: Request):
    """Issue a GST Credit Note (Section 34 CGST) for goods returned against an invoice."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    inv = await db.invoices.find_one({"_id": oid(id)})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    if inv.get("status") == "voided" or inv.get("active") is False:
        raise HTTPException(400, "Cannot issue a credit note against a voided invoice")

    body = await request.json()
    raw_items = body.get("items") or []
    reason = str(body.get("reason") or "Sales Return").strip()
    return_date = str(body.get("return_date") or datetime.now(timezone.utc).date().isoformat()).strip()
    restock_fg = bool(body.get("restock_fg", True))
    notes = str(body.get("notes") or "").strip()

    cn_items = []
    subtotal = 0.0
    cgst_total = 0.0
    sgst_total = 0.0
    igst_total = 0.0

    is_igst = float(inv.get("igst_amount") or 0) > 0 and float(inv.get("cgst_amount") or 0) == 0
    default_gst = float(inv.get("gst_rate") or 5.0)
    if float(inv.get("subtotal") or 0) > 0:
        inferred_gst = round((float(inv.get("cgst_amount") or 0) + float(inv.get("sgst_amount") or 0) + float(inv.get("igst_amount") or 0)) * 100.0 / float(inv.get("subtotal")), 2)
        if inferred_gst > 0:
            default_gst = inferred_gst

    for it in raw_items:
        qty = float(it.get("return_qty") or it.get("quantity") or 0)
        if qty <= 0:
            continue
        rate = float(it.get("rate") or it.get("unit_price") or 0)
        gst_pct = float(it.get("gst_rate") if it.get("gst_rate") is not None else default_gst)
        line_taxable = round(qty * rate, 2)
        line_tax = round(line_taxable * (gst_pct / 100.0), 2)
        if is_igst:
            l_igst = line_tax
            l_cgst = 0.0
            l_sgst = 0.0
        else:
            l_cgst = round(line_tax / 2.0, 2)
            l_sgst = round(line_tax - l_cgst, 2)
            l_igst = 0.0

        subtotal += line_taxable
        cgst_total += l_cgst
        sgst_total += l_sgst
        igst_total += l_igst
        cn_items.append({
            "style_code": str(it.get("style_code") or "").strip(),
            "color": str(it.get("color") or "").strip(),
            "size": str(it.get("size") or "").strip(),
            "return_qty": qty,
            "rate": rate,
            "gst_rate": gst_pct,
            "taxable_value": line_taxable,
            "cgst_amount": l_cgst,
            "sgst_amount": l_sgst,
            "igst_amount": l_igst,
            "line_total": round(line_taxable + l_cgst + l_sgst + l_igst, 2),
        })

    if not cn_items:
        raise HTTPException(400, "Enter at least one item with return quantity > 0")

    subtotal = round(subtotal, 2)
    cgst_total = round(cgst_total, 2)
    sgst_total = round(sgst_total, 2)
    igst_total = round(igst_total, 2)
    total_credit = round(subtotal + cgst_total + sgst_total + igst_total, 2)

    existing_cn = float(inv.get("credit_note_total") or 0.0)
    grand = float(inv.get("grand_total") or 0.0)
    if existing_cn + total_credit > grand + 0.01:
        raise HTTPException(
            400,
            f"Credit note total ({total_credit}) exceeds remaining invoice value ({round(grand - existing_cn, 2)})",
        )

    cn_no = await _next_credit_note_no(db)
    now_s = now_iso()
    cn_doc = {
        "credit_note_no": cn_no,
        "invoice_id": id,
        "invoice_no": inv.get("invoice_no", ""),
        "po_id": inv.get("po_id", ""),
        "po_number": inv.get("po_number", ""),
        "client_name": inv.get("client_name", ""),
        "client_gstin": inv.get("client_gstin", ""),
        "return_date": return_date,
        "reason": reason,
        "notes": notes,
        "items": cn_items,
        "total_returned_qty": sum(i["return_qty"] for i in cn_items),
        "subtotal": subtotal,
        "cgst_amount": cgst_total,
        "sgst_amount": sgst_total,
        "igst_amount": igst_total,
        "total_credit_amount": total_credit,
        "restock_fg": restock_fg,
        "created_by": u.get("email", ""),
        "created_at": now_s,
    }
    res = await db.credit_notes.insert_one(cn_doc)
    cn_doc["id"] = str(res.inserted_id)

    await db.invoices.update_one(
        {"_id": oid(id)},
        {
            "$inc": {"credit_note_total": total_credit, "credit_notes_count": 1},
            "$set": {
                "sales_return_recorded": True,
                "last_credit_note_no": cn_no,
                "updated_at": now_s,
            },
        },
    )

    if restock_fg and hasattr(db, "fg_inventory") and db.fg_inventory is not None:
        for item in cn_items:
            if item["style_code"] and item["return_qty"] > 0:
                await db.fg_inventory.update_one(
                    {"style_code": item["style_code"], "color": item["color"], "size": item["size"]},
                    {"$inc": {"quantity": int(item["return_qty"])}, "$set": {"updated_at": now_s}},
                    upsert=True,
                )

    return {"ok": True, "credit_note": stringify(cn_doc)}


@invoice_packing_router.post("/invoices/{id}/void")
async def void_invoice(id: str, request: Request):
    """Explicit audit-compliant endpoint to cancel/void a Kanban invoice and revert related state (F-022)."""
    return await _void_or_delete_invoice(id, request, is_void=True)


@invoice_packing_router.post("/invoices/merged", dependencies=[Depends(pdf_rate_limiter)])
async def merged_invoice(payload: dict, request: Request):
    """Generate a single merged invoice across multiple POs/jobs.
    All entries must share the same client and PO.
    """
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    entries = payload.get("entries", [])
    if not entries:
        raise HTTPException(400, "No entries")

    first_po = await db.pos.find_one({"_id": oid(entries[0]["po_id"])})
    if not first_po:
        raise HTTPException(404, "First PO not found")
    parent = stringify(first_po)

    all_items = []
    po_numbers = []
    job_ids_all = []
    for e in entries:
        po_doc = await db.pos.find_one({"_id": oid(e["po_id"])})
        if not po_doc:
            continue
        po_x = stringify(po_doc)
        po_numbers.append(po_x.get("po_number", ""))
        _, lis = await _generate_invoice_payload(po_x, e.get("job_ids"), db=db)
        all_items.extend(lis)
        job_ids_all.extend(e.get("job_ids") or [])

    if len(set([p for p in po_numbers if p])) > 1:
        raise HTTPException(400, "Cannot merge invoices across different POs")

    # Guard against creating duplicate invoices for already-invoiced jobs (e.g. un-archived Dispatched cards)
    if job_ids_all:
        existing_invs = await _find_active_invoices_for_jobs(db, job_ids_all)
        if existing_invs:
            requested_set = {str(j) for j in job_ids_all}
            first_inv = existing_invs[0]
            first_inv_jobs = {str(j) for j in (first_inv.get("job_ids") or [])}
            if len(existing_invs) == 1 and requested_set.issubset(first_inv_jobs) and first_inv.get("file_b64"):
                inv_no_rep = first_inv.get("invoice_no") or "invoice"
                return StreamingResponse(
                    BytesIO(base64.b64decode(first_inv["file_b64"])),
                    media_type="application/pdf",
                    headers={
                        "Content-Disposition": f'inline; filename="{inv_no_rep}.pdf"',
                        "X-Invoice-Id": str(first_inv["_id"]),
                        "X-Invoice-No": inv_no_rep,
                        "X-Idempotent-Replay": "true",
                    },
                )
            existing_nos = ", ".join(sorted({str(i.get("invoice_no") or i.get("_id")) for i in existing_invs}))
            raise HTTPException(
                409,
                f"Cannot create merged invoice: selected card(s) are already billed under Invoice {existing_nos}. Move completed cards to Archive or reprint the existing invoice."
            )

        existing_drs = await _find_active_dispatches_for_jobs(db, job_ids_all)
        if existing_drs:
            dr_nos = ", ".join(sorted({str(d.get("invoice_no") or d.get("_id")) for d in existing_drs}))
            raise HTTPException(
                409,
                f"Cannot create merged invoice: selected card(s) are already dispatched under {dr_nos}. Move completed cards to Archive."
            )

    if not all_items:
        raise HTTPException(400, "No line items found across entries")

    merged_grouped: dict = {}
    for item in all_items:
        sc = (item.get("style_code") or "").strip()
        color = (item.get("color") or "").strip()
        g_key = (sc, color)
        if g_key not in merged_grouped:
            merged_grouped[g_key] = dict(item)
        else:
            merged_grouped[g_key]["quantity"] += item.get("quantity", 0)
            merged_grouped[g_key]["amount"] = round(
                merged_grouped[g_key]["quantity"] * float(merged_grouped[g_key].get("unit_price") or 0), 2
            )
    all_items = list(merged_grouped.values())

    invoice_no = await next_invoice_no(db=db)
    invoice_date = datetime.now().strftime("%d/%m/%Y")
    parent["po_number"] = ", ".join([p for p in po_numbers if p])
    pdf_bytes = build_invoice(
        parent, invoice_no, invoice_date,
        transport_mode=payload.get("transport_mode", ""),
        vehicle_no=payload.get("vehicle_no", ""),
        supply_date=payload.get("supply_date", ""),
        line_items=all_items,
    )
    credit_days_m = _extract_credit_days(parent.get("payment_terms", ""))
    
    # Renumber packing cartons continuously across all merged jobs and regenerate carton labels
    cartons_m = await db.packing_cartons.find({"job_id": {"$in": job_ids_all}}).sort([("size", 1), ("_id", 1)]).to_list(10000)
    cartons_list = [stringify(c) for c in cartons_m]
    total_cartons = len(cartons_list)
    for idx, carton in enumerate(cartons_list):
        carton["box_number"] = idx + 1
        carton["total_cartons"] = total_cartons

    merged_labels_b64 = None
    if cartons_list:
        cartons_list = await _enrich_cartons_with_mapped_sku(cartons_list, db=db)
        merged_labels_pdf = build_carton_labels(cartons_list, parent.get("po_number", ""), invoice_no)
        merged_labels_b64 = base64.b64encode(merged_labels_pdf).decode("ascii")

    inv_doc_m = {
        "invoice_no": invoice_no, "invoice_date": invoice_date,
        "invoice_iso_date": _invoice_iso_date(invoice_date),
        "due_date": None,
        "payment_terms_days": credit_days_m,
        "grn_date": None, "grn_recorded": False,
        "merged": True, "po_numbers": po_numbers, "job_ids": job_ids_all,
        "po_id": str(first_po.get("_id")),
        "po_number": " + ".join(po_numbers),
        "client_name": parent.get("client_name"),
        "line_items_snapshot": all_items,
        **_compute_invoice_totals(parent, all_items),
        "by": u["email"], "created_at": now_iso(),
        "file_b64": base64.b64encode(pdf_bytes).decode("ascii"),
        "carton_labels_file_b64": merged_labels_b64,
    }
    res_m = await db.invoices.insert_one(inv_doc_m)
    inv_doc_m["_id"] = res_m.inserted_id
    invoice_id = str(res_m.inserted_id)

    # Queue and sync invoice to Supabase sales_invoices
    await queue_invoice_sync(inv_doc_m, db=db)

    # Link invoice to constituent POs in db.pos
    for e in entries:
        if e.get("po_id"):
            try:
                await db.pos.update_one(
                    {"_id": oid(e["po_id"])},
                    {"$set": {"invoice_no": invoice_no, "invoice_id": invoice_id, "invoice_date": invoice_date}}
                )
            except Exception:
                pass

    for idx, carton in enumerate(cartons_list):
        await db.packing_cartons.update_one(
            {"_id": oid(carton["id"])},
            {"$set": {
                "status": "dispatched",
                "invoice_id": invoice_id,
                "box_number": idx + 1
            }}
        )
    await _flag_jobs(job_ids_all, "invoice_generated_at", invoice_id=invoice_id, invoice_no=invoice_no, db=db)
    return StreamingResponse(
        BytesIO(pdf_bytes), media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{invoice_no}.pdf"',
            "X-Invoice-Id": invoice_id,
            "X-Invoice-No": invoice_no,
        },
    )


@invoice_packing_router.get("/pos/{pid}/challan.pdf", dependencies=[Depends(pdf_rate_limiter)])
async def po_challan(pid: str, request: Request, dispatch_qty: Optional[int] = None,
                     transporter: str = "", vehicle: str = ""):
    await _get_user(request)
    db = _get_db(request)
    doc = await db.pos.find_one({"_id": oid(pid)})
    if not doc:
        raise HTTPException(404, "Not found")
    po = stringify(doc)
    pdf_bytes = generate_dispatch_challan_pdf(po, dispatch_qty=dispatch_qty,
                                              transporter=transporter, vehicle=vehicle)
    return StreamingResponse(
        BytesIO(pdf_bytes), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="challan-{po.get("po_number","po")}.pdf"'},
    )


@invoice_packing_router.get("/invoices/cash-forecast")
async def get_inflow_cash_forecast(request: Request):
    """Weekly cash inflow forecast based on GRN-calculated due dates for vendor payment planning."""
    await _get_user(request)
    db = _get_db(request)
    docs = await db.invoices.find(
        {"legacy": {"$ne": True}, "status": {"$ne": "voided"}, "active": {"$ne": False}},
        {"file_b64": 0},
    ).sort("created_at", -1).to_list(1000)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    rows = [_decorate_invoice(d, pay_map, grn_map) for d in docs]

    today = datetime.now().date()
    start_of_week = today - timedelta(days=today.weekday())

    weeks = []
    for w in range(8):
        w_start = start_of_week + timedelta(days=w * 7)
        w_end = w_start + timedelta(days=6)
        label = "This Week" if w == 0 else ("Next Week" if w == 1 else f"Week {w+1}")
        weeks.append({
            "week_index": w,
            "label": label,
            "start_date": w_start.isoformat(),
            "end_date": w_end.isoformat(),
            "display_range": f"{w_start.strftime('%d %b')} – {w_end.strftime('%d %b')}",
            "total_amount": 0.0,
            "invoice_count": 0,
            "invoices": [],
        })

    overdue_bucket = {"label": "Overdue / Immediate", "total_amount": 0.0, "invoice_count": 0, "invoices": []}
    awaiting_grn_bucket = {"label": "Awaiting GRN", "total_amount": 0.0, "invoice_count": 0, "invoices": []}
    future_bucket = {"label": "8+ Weeks Out", "total_amount": 0.0, "invoice_count": 0, "invoices": []}
    by_date_map: dict[str, dict] = {}

    for r in rows:
        outstanding = float(r.get("outstanding") or 0)
        if outstanding <= 0.01:
            continue
        
        due_str = r.get("due_date")
        if not due_str:
            awaiting_grn_bucket["total_amount"] += outstanding
            awaiting_grn_bucket["invoice_count"] += 1
            awaiting_grn_bucket["invoices"].append({
                "id": r.get("id"),
                "invoice_no": r.get("invoice_no"),
                "client_name": r.get("client_name"),
                "invoice_date": r.get("invoice_date"),
                "outstanding": outstanding,
                "status": r.get("status"),
                "payment_terms_days": r.get("payment_terms_days", 45),
            })
            continue

        try:
            due_d = datetime.strptime(str(due_str)[:10], "%Y-%m-%d").date()
        except Exception:
            awaiting_grn_bucket["total_amount"] += outstanding
            awaiting_grn_bucket["invoice_count"] += 1
            awaiting_grn_bucket["invoices"].append(r)
            continue

        inv_summary = {
            "id": r.get("id"),
            "invoice_no": r.get("invoice_no"),
            "client_name": r.get("client_name"),
            "due_date": due_str,
            "grn_date": r.get("grn_date"),
            "grn_no": r.get("grn_no"),
            "outstanding": outstanding,
            "status": r.get("status"),
            "days_to_due": r.get("days_to_due"),
        }

        if due_str not in by_date_map:
            by_date_map[due_str] = {
                "date": due_str,
                "formatted_date": due_d.strftime("%a, %d %b %Y"),
                "days_to_go": (due_d - today).days,
                "total_amount": 0.0,
                "invoices": [],
            }
        by_date_map[due_str]["total_amount"] += outstanding
        by_date_map[due_str]["invoices"].append(inv_summary)

        if due_d < today:
            overdue_bucket["total_amount"] += outstanding
            overdue_bucket["invoice_count"] += 1
            overdue_bucket["invoices"].append(inv_summary)
        else:
            diff_days = (due_d - start_of_week).days
            w_idx = diff_days // 7
            if 0 <= w_idx < len(weeks):
                weeks[w_idx]["total_amount"] += outstanding
                weeks[w_idx]["invoice_count"] += 1
                weeks[w_idx]["invoices"].append(inv_summary)
            else:
                future_bucket["total_amount"] += outstanding
                future_bucket["invoice_count"] += 1
                future_bucket["invoices"].append(inv_summary)

    overdue_bucket["total_amount"] = round(overdue_bucket["total_amount"], 2)
    awaiting_grn_bucket["total_amount"] = round(awaiting_grn_bucket["total_amount"], 2)
    future_bucket["total_amount"] = round(future_bucket["total_amount"], 2)
    for w in weeks:
        w["total_amount"] = round(w["total_amount"], 2)

    by_date_list = sorted(by_date_map.values(), key=lambda x: x["date"])
    for d_item in by_date_list:
        d_item["total_amount"] = round(d_item["total_amount"], 2)

    total_scheduled = sum(w["total_amount"] for w in weeks) + overdue_bucket["total_amount"] + future_bucket["total_amount"]
    total_pipeline = total_scheduled + awaiting_grn_bucket["total_amount"]

    return {
        "as_of_date": today.isoformat(),
        "total_scheduled": round(total_scheduled, 2),
        "total_pipeline": round(total_pipeline, 2),
        "overdue": overdue_bucket,
        "weeks": [w for w in weeks if w["total_amount"] > 0 or w["week_index"] < 4],
        "future": future_bucket,
        "awaiting_grn": awaiting_grn_bucket,
        "by_date": by_date_list,
    }


@invoice_packing_router.get("/invoices")
async def list_invoices(request: Request, client: Optional[str] = None,
                        status: Optional[str] = None, include_legacy: bool = False,
                        limit: int = 500):
    """Return all generated invoices, decorated with live status + outstanding."""
    await _get_user(request)
    db = _get_db(request)
    q: dict = {}
    if not include_legacy:
        q["legacy"] = {"$ne": True}
    if status != "voided":
        q["status"] = {"$ne": "voided"}
        q["active"] = {"$ne": False}
    if client:
        q["client_name"] = {"$regex": re.escape(client), "$options": "i"}
    docs = await db.invoices.find(q, {"file_b64": 0}).sort("created_at", -1).to_list(limit)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    rows = [_decorate_invoice(d, pay_map, grn_map) for d in docs]
    if status:
        rows = [r for r in rows if r.get("status") == status]
    return rows


@invoice_packing_router.get("/invoices/overdue")
async def overdue_invoices(request: Request):
    await _get_user(request)
    db = _get_db(request)
    docs = await db.invoices.find(
        {"status": {"$ne": "voided"}, "active": {"$ne": False}},
        {"file_b64": 0},
    ).sort("due_date", 1).to_list(500)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    rows = [_decorate_invoice(d, pay_map, grn_map) for d in docs]
    return [r for r in rows if r["status"] == "overdue"]


@invoice_packing_router.get("/invoices/export")
async def export_invoices(
    request: Request,
    status: Optional[str] = None,
    client: Optional[str] = None,
    search: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    format: str = "xlsx",
):
    """Export invoices (all, overdue, or filtered) as audit-grade Excel (.xlsx) or CSV (.csv)."""
    await _get_user(request)
    db = _get_db(request)
    from services.export_service import build_export_response

    q: dict = {"legacy": {"$ne": True}}
    if status != "voided":
        q["status"] = {"$ne": "voided"}
        q["active"] = {"$ne": False}
    if client:
        q["client_name"] = {"$regex": re.escape(client), "$options": "i"}

    docs = await db.invoices.find(q, {"file_b64": 0}).sort("invoice_date", -1).to_list(5000)
    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    rows_data = [_decorate_invoice(d, pay_map, grn_map) for d in docs]

    # Filter by status if specified
    if status and status.lower() != "all":
        target_status = status.lower()
        if target_status == "overdue":
            rows_data = [r for r in rows_data if r.get("status") == "overdue"]
        elif target_status == "grn_recorded":
            rows_data = [r for r in rows_data if r.get("grn_recorded") or r.get("grn_date")]
        elif target_status == "awaiting_grn":
            rows_data = [r for r in rows_data if not r.get("grn_recorded") and not r.get("grn_date")]
        else:
            rows_data = [r for r in rows_data if r.get("status") == target_status]

    # Filter by search string if specified
    if search:
        s_low = search.lower()
        rows_data = [
            r for r in rows_data
            if s_low in f"{r.get('invoice_no', '')} {r.get('client_name', '')} {r.get('po_number', '')} {r.get('grn_no', '')}".lower()
        ]

    # Date filters
    if from_date:
        rows_data = [r for r in rows_data if str(r.get("due_date") or r.get("invoice_date") or "")[:10] >= from_date]
    if to_date:
        rows_data = [r for r in rows_data if str(r.get("due_date") or r.get("invoice_date") or "")[:10] <= to_date]

    is_overdue_export = (status or "").lower() == "overdue"
    title = "SSK Footcare - Overdue Invoices Report" if is_overdue_export else "SSK Footcare - Invoices & Receivables Register"
    filename_base = "SSK_Overdue_Invoices" if is_overdue_export else "SSK_Invoices_Export"

    total_invoiced = sum(float(r.get("net_amount") or 0) for r in rows_data)
    total_received = sum(float(r.get("received_amount") or 0) for r in rows_data)
    total_outstanding = sum(float(r.get("outstanding") or 0) for r in rows_data)
    total_pairs = sum(int(r.get("total_quantity") or 0) for r in rows_data)

    summary_kpis = {
        "Total Invoices": len(rows_data),
        "Total Pairs": total_pairs,
        "Total Invoiced (₹)": round(total_invoiced, 2),
        "Total Received (₹)": round(total_received, 2),
        "Total Outstanding (₹)": round(total_outstanding, 2),
    }

    headers = [
        "Invoice #",
        "Invoice Date",
        "Due Date",
        "Overdue Days / Terms",
        "Status",
        "Client Name",
        "Client GSTIN",
        "PO Number",
        "Total Pairs",
        "Gross Total (₹)",
        "GRN Adj (₹)",
        "Net Amount (₹)",
        "Received Amount (₹)",
        "Outstanding Balance (₹)",
        "GRN #",
        "GRN Date",
        "Transporter",
        "Vehicle #",
        "Payment Terms",
    ]

    export_rows = []
    for r in rows_data:
        days_to_due = r.get("days_to_due")
        if r.get("status") == "overdue":
            overdue_label = f"{abs(days_to_due)} days overdue" if days_to_due is not None else "Overdue"
        elif days_to_due is not None:
            overdue_label = f"Due in {days_to_due} days" if days_to_due > 0 else "Due today"
        else:
            overdue_label = f"{r.get('payment_terms_days', 45)} days credit"

        export_rows.append([
            r.get("invoice_no") or "—",
            r.get("invoice_date") or r.get("supply_date") or "—",
            r.get("due_date") or "—",
            overdue_label,
            (r.get("status") or "pending").upper(),
            r.get("client_name") or "—",
            r.get("client_gstin") or "—",
            r.get("po_number") or (", ".join(r.get("po_numbers", [])) if r.get("po_numbers") else "—"),
            int(r.get("total_quantity") or 0),
            float(r.get("grand_total") or 0.0),
            float(r.get("grn_adjustment") or 0.0),
            float(r.get("net_amount") or 0.0),
            float(r.get("received_amount") or 0.0),
            float(r.get("outstanding") or 0.0),
            r.get("grn_no") or "—",
            r.get("grn_date") or "—",
            r.get("transporter") or "—",
            r.get("vehicle_no") or "—",
            r.get("payment_terms") or f"{r.get('payment_terms_days', 45)} days",
        ])

    return build_export_response(
        filename_base=filename_base,
        title=title,
        headers=headers,
        rows=export_rows,
        format=format,
        summary_kpis=summary_kpis,
        currency_col_indices=[10, 11, 12, 13, 14],
        total_col_indices=[9, 10, 11, 12, 13, 14],
        sheet_name="Overdue Invoices" if is_overdue_export else "Invoices Register",
    )


class BatchClientReminderIn(BaseModel):
    client_name: str
    to_email: str
    invoice_ids: List[str]
    cc_emails: Optional[str] = None
    custom_message: Optional[str] = None


class BatchRemindersIn(BaseModel):
    batches: List[BatchClientReminderIn]


@invoice_packing_router.get("/invoices/overdue-reminders-summary")
async def get_overdue_reminders_summary(request: Request):
    """Group all overdue invoices across clients with aggregated balances for batch reminder action."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    docs = await db.invoices.find({}, {"file_b64": 0}).to_list(1000)
    if not docs:
        return {"clients": [], "total_overdue_invoices": 0, "total_overdue_amount": 0}

    inv_ids = [str(d["_id"]) for d in docs]
    pay_map = await _aggregate_payments_for_invoices(inv_ids, db=db)
    grn_map = await _aggregate_grn_adjustments(inv_ids, db=db)
    decorated = [_decorate_invoice(d, pay_map, grn_map) for d in docs]

    overdue_invoices = [
        inv for inv in decorated
        if inv.get("status") == "overdue" or (
            inv.get("days_to_due") is not None and inv.get("days_to_due") < 0 and inv.get("outstanding", 0) > 0.01
        )
    ]

    # Pre-fetch clients master
    clients_docs = await db.clients.find({}).to_list(1000)
    client_by_name = {}
    for c in clients_docs:
        cname = (c.get("company_name") or c.get("name") or "").strip().lower()
        if cname:
            client_by_name[cname] = c

    # Group by client
    grouped = {}
    for inv in overdue_invoices:
        cname = (inv.get("client_name") or "Unspecified Client").strip()
        key = cname.lower()
        if key not in grouped:
            c_master = client_by_name.get(key, {})
            grouped[key] = {
                "client_name": cname,
                "client_email": c_master.get("email") or inv.get("client_email") or "",
                "contact_person": c_master.get("contact_person") or "",
                "phone": c_master.get("phone") or "",
                "invoices": [],
                "total_outstanding": 0.0,
                "invoice_ids": [],
                "max_days_overdue": 0,
                "last_reminder_sent_at": None,
            }
        
        days_od = abs(inv.get("days_to_due", 0)) if (inv.get("days_to_due") is not None and inv.get("days_to_due") < 0) else 0
        grouped[key]["invoices"].append({
            "id": inv.get("id"),
            "invoice_no": inv.get("invoice_no"),
            "invoice_date": inv.get("invoice_date") or inv.get("date") or "—",
            "grn_date": inv.get("grn_date"),
            "due_date": inv.get("due_date"),
            "days_overdue": days_od,
            "net_amount": inv.get("net_amount", 0),
            "outstanding": inv.get("outstanding", 0),
            "po_number": inv.get("po_number") or "—",
        })
        grouped[key]["invoice_ids"].append(inv.get("id"))
        grouped[key]["total_outstanding"] = round(grouped[key]["total_outstanding"] + float(inv.get("outstanding") or 0), 2)
        if days_od > grouped[key]["max_days_overdue"]:
            grouped[key]["max_days_overdue"] = days_od
        if inv.get("last_reminder_sent_at"):
            if not grouped[key]["last_reminder_sent_at"] or inv["last_reminder_sent_at"] > grouped[key]["last_reminder_sent_at"]:
                grouped[key]["last_reminder_sent_at"] = inv["last_reminder_sent_at"]

    client_list = list(grouped.values())
    client_list.sort(key=lambda x: x["total_outstanding"], reverse=True)

    return {
        "ok": True,
        "clients": client_list,
        "total_overdue_invoices": len(overdue_invoices),
        "total_overdue_amount": round(sum(c["total_outstanding"] for c in client_list), 2),
    }


@invoice_packing_router.post("/invoices/send-batch-overdue-reminders")
async def send_batch_overdue_reminders_route(payload: BatchRemindersIn, request: Request):
    """Send consolidated overdue reminders across multiple selected clients in one batch."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    from services.email_service import send_multi_invoice_payment_reminder

    results = []
    sent_count = 0
    failed_count = 0

    for item in payload.batches:
        if not item.to_email or not item.invoice_ids:
            results.append({
                "client_name": item.client_name,
                "ok": False,
                "error": "Missing recipient email or invoice IDs",
            })
            failed_count += 1
            continue

        res = await send_multi_invoice_payment_reminder(
            db=db,
            invoice_ids=item.invoice_ids,
            to_email=item.to_email,
            cc_emails=item.cc_emails,
            custom_message=item.custom_message,
            attach_pdfs=False,
            include_bank_details=True,
            user_email=u.get("email", "system"),
        )

        if res.get("ok"):
            sent_count += 1
            results.append({
                "client_name": item.client_name,
                "to_email": item.to_email,
                "ok": True,
                "invoices_count": len(item.invoice_ids),
                "total_outstanding": res.get("total_outstanding", 0),
            })
        else:
            failed_count += 1
            results.append({
                "client_name": item.client_name,
                "to_email": item.to_email,
                "ok": False,
                "error": res.get("error", "Failed to send"),
            })

    return {
        "ok": failed_count == 0,
        "sent_count": sent_count,
        "failed_count": failed_count,
        "details": results,
    }


@invoice_packing_router.get("/invoices/{iid}")
async def get_invoice(iid: str, request: Request):
    await _get_user(request)
    db = _get_db(request)
    inv_queries = []
    if ObjectId.is_valid(iid):
        try:
            inv_queries.append({"_id": oid(iid)})
        except Exception:
            pass
    inv_queries.extend([{"_id": iid}, {"invoice_no": iid}])
    doc = await db.invoices.find_one({"$or": inv_queries})
    if not doc:
        raise HTTPException(404, "Invoice not found")
    inv_id_str = str(doc["_id"])
    inv_no_str = doc.get("invoice_no") or ""
    lookup_keys = list(dict.fromkeys([inv_id_str, iid, inv_no_str]))
    pay_map = await _aggregate_payments_for_invoices(lookup_keys, db=db)
    grn_map = await _aggregate_grn_adjustments(lookup_keys, db=db)
    inv = _decorate_invoice(doc, pay_map, grn_map)
    inv.pop("file_b64", None)
    payments = await db.payments.find({
        "$or": [
            {"invoice_ids": {"$in": lookup_keys}},
            {"invoice_no": inv_no_str}
        ]
    }).sort("payment_date", -1).to_list(200)
    grns = await db.grns.find({
        "$or": [
            {"invoice_id": {"$in": lookup_keys}},
            {"invoice_no": inv_no_str}
        ]
    }).sort("grn_date", -1).to_list(200)
    inv["payments"] = [stringify(p) for p in payments]
    inv["grns"] = [stringify(g) for g in grns]
    return inv


@invoice_packing_router.get("/invoices/{iid}/file", dependencies=[Depends(pdf_rate_limiter)])
async def download_invoice_file(iid: str, request: Request):
    await _get_user(request)
    db = _get_db(request)
    doc = await db.invoices.find_one({"_id": oid(iid)})
    if not doc:
        raise HTTPException(404, "Invoice not found")
    raw = base64.b64decode(doc.get("file_b64", "") or b"")
    if not raw:
        raise HTTPException(404, "No PDF stored for this invoice (predates persistence). Regenerate from the PO.")
    fname = f"{doc.get('invoice_no', 'invoice')}.pdf"
    return StreamingResponse(
        BytesIO(raw), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{fname}"'},
    )


class PaymentReminderIn(BaseModel):
    to_email: str
    cc_emails: Optional[str] = None
    subject: Optional[str] = None
    custom_message: Optional[str] = None
    attach_pdf: bool = False
    include_bank_details: bool = True
    invoice_ids: Optional[List[str]] = None


@invoice_packing_router.get("/invoices/{iid}/payment-reminder-preview")
async def get_invoice_payment_reminder_preview(iid: str, request: Request):
    """Retrieve preview data and suggested recipient/templates for sending an overdue invoice payment reminder."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    doc = await db.invoices.find_one({"_id": oid(iid)})
    if not doc:
        raise HTTPException(404, "Invoice not found")

    pay_map = await _aggregate_payments_for_invoices([iid], db=db)
    grn_map = await _aggregate_grn_adjustments([iid], db=db)
    inv = _decorate_invoice(doc, pay_map, grn_map)

    # Resolve client details from client master
    client_name = inv.get("client_name") or ""
    client_doc = {}
    if client_name:
        client_doc = await db.clients.find_one({
            "$or": [
                {"company_name": {"$regex": f"^{re.escape(client_name)}$", "$options": "i"}},
                {"name": {"$regex": f"^{re.escape(client_name)}$", "$options": "i"}},
            ]
        }) or {}

    from services.email_service import (
        get_email_config,
        build_payment_reminder_template,
    )
    from pdf_docs import COMPANY

    cfg = await get_email_config(db)
    company_profile = await db.settings.find_one({"_id": "company_profile"})
    if not company_profile:
        company_profile = dict(COMPANY)

    # Check if current invoice PDF exists
    has_pdf = bool(doc.get("file_b64"))
    if not has_pdf and doc.get("dispatch_record_id"):
        try:
            dr = await db.dispatch_records.find_one({"_id": oid(doc["dispatch_record_id"])}, {"invoice_file_b64": 1})
            has_pdf = bool(dr and dr.get("invoice_file_b64"))
        except Exception:
            pass

    is_overdue = inv.get("status") == "overdue" or (
        inv.get("days_to_due") is not None and inv.get("days_to_due") < 0 and inv.get("outstanding", 0) > 0.01
    )

    # Check if this client has other overdue invoices
    other_overdue = []
    if client_name:
        try:
            all_client_docs = await db.invoices.find(
                {
                    "client_name": {"$regex": f"^{re.escape(client_name)}$", "$options": "i"},
                    "_id": {"$ne": oid(iid)},
                },
                {"file_b64": 0}
            ).to_list(200)

            if all_client_docs:
                other_ids = [str(d["_id"]) for d in all_client_docs]
                other_pays = await _aggregate_payments_for_invoices(other_ids, db=db)
                other_grns = await _aggregate_grn_adjustments(other_ids, db=db)
                for od in all_client_docs:
                    dec = _decorate_invoice(od, other_pays, other_grns)
                    od_is_overdue = dec.get("status") == "overdue" or (
                        dec.get("days_to_due") is not None and dec.get("days_to_due") < 0 and dec.get("outstanding", 0) > 0.01
                    )
                    if od_is_overdue:
                        other_overdue.append({
                            "id": dec.get("id"),
                            "invoice_no": dec.get("invoice_no"),
                            "invoice_date": dec.get("invoice_date") or dec.get("date") or "—",
                            "grn_date": dec.get("grn_date"),
                            "due_date": dec.get("due_date"),
                            "days_overdue": abs(dec.get("days_to_due", 0)) if (dec.get("days_to_due") is not None and dec.get("days_to_due") < 0) else 0,
                            "net_amount": dec.get("net_amount", 0),
                            "outstanding": dec.get("outstanding", 0),
                            "po_number": dec.get("po_number") or "—",
                        })
        except Exception as e:
            log.warning("Could not query other overdue invoices for %s: %s", client_name, e)

    curr_item = {
        "id": iid,
        "invoice_no": inv.get("invoice_no"),
        "invoice_date": inv.get("invoice_date") or inv.get("date") or "—",
        "grn_date": inv.get("grn_date"),
        "due_date": inv.get("due_date"),
        "days_overdue": abs(inv.get("days_to_due", 0)) if (inv.get("days_to_due") is not None and inv.get("days_to_due") < 0) else 0,
        "net_amount": inv.get("net_amount", 0),
        "outstanding": inv.get("outstanding", 0),
        "po_number": inv.get("po_number") or "—",
    }
    client_all_overdue = [curr_item] + other_overdue
    client_total_overdue = round(sum(float(x.get("outstanding") or 0) for x in client_all_overdue), 2)

    tmpl_subj, tmpl_txt, tmpl_html = build_payment_reminder_template(
        invoice=inv,
        client=client_doc,
        company=company_profile,
        custom_message=None,
        include_bank_details=True,
    )

    suggested_to = client_doc.get("email") or inv.get("client_email") or ""

    return {
        "ok": True,
        "invoice_id": iid,
        "invoice_no": inv.get("invoice_no"),
        "client_name": inv.get("client_name"),
        "client_email": suggested_to,
        "contact_person": client_doc.get("contact_person") or "",
        "client_phone": client_doc.get("phone") or "",
        "net_amount": inv.get("net_amount", 0),
        "received_amount": inv.get("received_amount", 0),
        "outstanding": inv.get("outstanding", 0),
        "due_date": inv.get("due_date"),
        "is_overdue": is_overdue,
        "days_to_due": inv.get("days_to_due"),
        "status": inv.get("status"),
        "po_number": inv.get("po_number"),
        "has_pdf": has_pdf,
        "pdf_filename": f"{inv.get('invoice_no', 'invoice')}.pdf",
        "email_configured": cfg.get("is_configured", False),
        "from_email": cfg.get("gmail_user", ""),
        "from_name": cfg.get("from_name", ""),
        "default_cc": cfg.get("default_cc", ""),
        "default_subject": tmpl_subj,
        "default_message_text": tmpl_txt,
        "preview_html": tmpl_html,
        "bank_details": {
            "bank_name": company_profile.get("bank_name"),
            "bank_acc": company_profile.get("bank_acc"),
            "bank_ifsc": company_profile.get("bank_ifsc"),
            "upi_id": company_profile.get("upi_id", ""),
        },
        "reminder_history": doc.get("reminder_history", []),
        "last_reminder_sent_at": doc.get("last_reminder_sent_at"),
        "last_reminder_sent_to": doc.get("last_reminder_sent_to"),
        "reminder_count": doc.get("reminder_count", 0),
        "client_all_overdue": client_all_overdue,
        "client_overdue_count": len(client_all_overdue),
        "client_total_overdue": client_total_overdue,
    }


@invoice_packing_router.post("/invoices/{iid}/send-payment-reminder")
async def send_invoice_payment_reminder_route(iid: str, payload: PaymentReminderIn, request: Request):
    """Directly send payment reminder email via company Gmail to client (supports single or consolidated multi-overdue invoices)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    from services.email_service import (
        send_invoice_payment_reminder,
        send_multi_invoice_payment_reminder,
    )

    # If multiple overdue invoices were selected to be consolidated in one email
    if payload.invoice_ids and len(payload.invoice_ids) > 1:
        res = await send_multi_invoice_payment_reminder(
            db=db,
            invoice_ids=payload.invoice_ids,
            to_email=payload.to_email,
            cc_emails=payload.cc_emails,
            subject=payload.subject,
            custom_message=payload.custom_message,
            attach_pdfs=payload.attach_pdf,
            include_bank_details=payload.include_bank_details,
            user_email=u.get("email", "system"),
        )
    else:
        res = await send_invoice_payment_reminder(
            db=db,
            invoice_id=iid,
            to_email=payload.to_email,
            cc_emails=payload.cc_emails,
            subject=payload.subject,
            custom_message=payload.custom_message,
            attach_pdf=payload.attach_pdf,
            include_bank_details=payload.include_bank_details,
            user_email=u.get("email", "system"),
        )

    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "Failed to send payment reminder"))

    return res


@invoice_packing_router.get("/invoices/{iid}/carton-labels", dependencies=[Depends(pdf_rate_limiter)])
async def download_invoice_carton_labels(iid: str, request: Request):
    """Re-download carton labels PDF stored on an invoice without regeneration."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.invoices.find_one({"_id": oid(iid)}, {"carton_labels_file_b64": 1, "invoice_no": 1})
    if not doc:
        raise HTTPException(404, "Invoice not found")
    raw = base64.b64decode(doc.get("carton_labels_file_b64", "") or b"")
    if not raw:
        raise HTTPException(404, "No carton labels stored for this invoice")
    fname = f"CartonLabels-{doc.get('invoice_no', 'invoice')}.pdf"
    return StreamingResponse(
        BytesIO(raw), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@invoice_packing_router.get("/invoices/{iid}/ewaybill", dependencies=[Depends(pdf_rate_limiter)])
async def download_invoice_ewaybill(iid: str, request: Request):
    """Download the E-Way Bill JSON stored on an invoice (or generated from PO data)."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.invoices.find_one({"_id": oid(iid)})
    if not doc:
        raise HTTPException(404, "Invoice not found")
    inv_no = doc.get("invoice_no", "invoice")
    raw = base64.b64decode(doc.get("ewaybill_file_b64") or "")
    if not raw:
        # Legacy fallback: generate on-the-fly
        po_id = doc.get("po_id")
        po = None
        if po_id:
            po_doc = await db.pos.find_one({"_id": oid(po_id)})
            if po_doc:
                po = stringify(po_doc)
        if not po:
            raise HTTPException(404, "PO not found for E-Way Bill generation")
        li = doc.get("line_items_snapshot") or []
        totals = _compute_invoice_totals(po, li)
        inv_date = doc.get("invoice_date") or doc.get("created_at", "")[:10]
        raw = generate_eway_bill_bytes(
            po=po, line_items=li, totals=totals,
            invoice_no=inv_no, invoice_date=inv_date,
            transport_mode=doc.get("transport_mode", ""),
            vehicle_no=doc.get("vehicle_no", ""),
            transporter=doc.get("transporter") or doc.get("transporter_name", ""),
            transporter_id=doc.get("transporter_id", ""),
            trans_distance=doc.get("trans_distance", 0),
            vehicle_type=doc.get("vehicle_type", "R"),
            to_pincode=doc.get("to_pincode", ""),
            to_place=doc.get("to_place", ""),
            supply_date=doc.get("supply_date", ""),
        )
        await db.invoices.update_one(
            {"_id": oid(iid)},
            {"$set": {"ewaybill_file_b64": base64.b64encode(raw).decode("ascii")}},
        )

    return StreamingResponse(
        BytesIO(raw), media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="EWayBill-{inv_no}.json"'},
    )



# ── EAN Codes & Packing Cartons ──────────────────────────────────────────
@invoice_packing_router.get("/packing/ean-codes")
async def get_ean_codes(style_id: str, request: Request, color: str | None = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = _get_db(request)
    q = {"style_id": style_id}
    if color:
        q["color"] = color
    codes = await db.sku_ean_codes.find(q).to_list(1000)
    return [stringify(c) for c in codes]


@invoice_packing_router.post("/packing/ean-codes")
async def create_ean_code(payload: EanCodeIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = _get_db(request)
    q = {"style_id": payload.style_id, "color": payload.color, "size": payload.size}
    existing = await db.sku_ean_codes.find_one(q)
    if existing:
        await db.sku_ean_codes.update_one(q, {"$set": {"ean_code": payload.ean_code, "updated_at": now_iso()}})
        return {"ok": True, "id": str(existing["_id"])}
    else:
        doc = {**q, "ean_code": payload.ean_code, "created_at": now_iso()}
        res = await db.sku_ean_codes.insert_one(doc)
        return {"ok": True, "id": str(res.inserted_id)}


@invoice_packing_router.get("/packing/cartons")
async def get_cartons(request: Request, job_id: Optional[str] = None, job_ids: Optional[str] = None):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = _get_db(request)
    q = {}
    if job_ids:
        q["job_id"] = {"$in": job_ids.split(",")}
    elif job_id:
        q["job_id"] = job_id
    cartons = await db.packing_cartons.find(q).to_list(1000)
    return [stringify(c) for c in cartons]


@invoice_packing_router.post("/packing/cartons")
async def pack_carton(payload: CartonIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = _get_db(request)
    job = await db.production_jobs.find_one({"_id": oid(payload.job_id)})
    if not job:
        raise HTTPException(404, "Job not found")

    # F-023: Enforce positive quantity, job size alignment, and remaining un-packed quantity
    if int(payload.qty) <= 0:
        raise HTTPException(400, "Carton quantity must be strictly greater than 0")

    job_size = str(job.get("size") or "").strip()
    carton_size = str(payload.size or "").strip()
    if job_size and carton_size != job_size:
        raise HTTPException(400, f"Carton size '{carton_size}' does not match job size '{job_size}'")

    job_max = int(job.get("completed_qty") or job.get("quantity") or 0)
    existing_packed = sum(
        int(c.get("qty", 0))
        for c in await db.packing_cartons.find({"job_id": payload.job_id, "status": "packed"}).to_list(2000)
    )
    if existing_packed + int(payload.qty) > job_max:
        raise HTTPException(
            400,
            f"Cannot pack {payload.qty} pairs; already packed {existing_packed}/{job_max} pairs for this job"
        )
    
    ean_code = ""
    po_id = job.get("po_id")
    if po_id:
        po_ean_doc = await db.po_ean_codes.find_one({
            "po_id": str(po_id),
            "style_code": job.get("style_code"),
            "color": job.get("color"),
            "size": payload.size,
        })
        if po_ean_doc and po_ean_doc.get("ean_code"):
            ean_code = po_ean_doc["ean_code"]

    if not ean_code and job.get("style_id"):
        ean_doc = await db.sku_ean_codes.find_one({
            "style_id": str(job["style_id"]),
            "color": job.get("color"),
            "size": payload.size
        })
        ean_code = ean_doc["ean_code"] if ean_doc else ""
    
    mapped_sku = job.get("mapped_from_sku") or job.get("external_sku")
    doc = {
        "job_id": payload.job_id,
        "po_id": job.get("po_id"),
        "style_id": job.get("style_id"),
        "style_code": job.get("style_code"),
        "mapped_from_sku": mapped_sku,
        "external_sku": mapped_sku,
        "color": job.get("color"),
        "size": payload.size,
        "ean_code": ean_code,
        "qty": payload.qty,
        "box_number": None,
        "invoice_id": None,
        "packed_at": now_iso(),
        "packed_by": u["email"],
        "status": "packed"
    }
    res = await db.packing_cartons.insert_one(doc)
    return {"ok": True, "id": str(res.inserted_id)}


@invoice_packing_router.delete("/packing/cartons/{cid}")
async def delete_carton(cid: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = _get_db(request)
    await db.packing_cartons.delete_one({"_id": oid(cid)})
    return {"ok": True}


@invoice_packing_router.post("/packing/confirm-qc-pack")
async def confirm_qc_pack(payload: QcPackConfirmIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager", "production")(u)
    db = _get_db(request)
    if not payload.job_ids:
        raise HTTPException(400, "No job IDs provided")
        
    job_objs = []
    for jid in payload.job_ids:
        job = await db.production_jobs.find_one({"_id": oid(jid)})
        if not job:
            raise HTTPException(404, f"Job {jid} not found")
        job_objs.append(job)
        
    style_id = job_objs[0].get("style_id")
    style_code = job_objs[0].get("style_code")
    po_id = job_objs[0].get("po_id")
    color = job_objs[0].get("color")
    job_obj_map = {str(j["_id"]): j for j in job_objs}
    
    for job in job_objs:
        if job.get("style_id") != style_id or job.get("color") != color:
            raise HTTPException(400, "All jobs must share the same style and color")

    for item in payload.eans:
        if not item.ean_code.strip():
            continue
        q = {"style_id": str(style_id), "color": color, "size": item.size}
        existing = await db.sku_ean_codes.find_one(q)
        if existing:
            await db.sku_ean_codes.update_one(q, {"$set": {"ean_code": item.ean_code.strip(), "updated_at": now_iso()}})
        else:
            doc = {**q, "ean_code": item.ean_code.strip(), "created_at": now_iso()}
            await db.sku_ean_codes.insert_one(doc)

    await db.packing_cartons.delete_many({"job_id": {"$in": payload.job_ids}})

    carton_docs = []
    ean_map = {}
    if po_id:
        async for e in db.po_ean_codes.find({"po_id": str(po_id), "style_code": style_code, "color": color}):
            if e.get("size") and e.get("ean_code"):
                ean_map[e["size"]] = e["ean_code"]

    async for e in db.sku_ean_codes.find({"style_id": str(style_id), "color": color}):
        if e.get("size") and e["size"] not in ean_map:
            ean_map[e["size"]] = e["ean_code"]

    po_doc = None
    if po_id:
        po_doc = await db.pos.find_one({"_id": oid(po_id) if ObjectId.is_valid(po_id) else po_id})
    po_items = (po_doc.get("original_line_items") or po_doc.get("line_items")) if po_doc else []

    sku_mapping_doc = None
    if style_id:
        sku_mapping_doc = await db.sku_map.find_one({"style_id": str(style_id)})

    if not payload.cartons:
        raise HTTPException(400, "At least one carton row is required")

    # F-023: Reconcile carton quantities per size and check for overpacking
    packed_by_size = {}
    for c in payload.cartons:
        c_sz = str(c.size).strip()
        c_q = int(c.qty)
        if c_q <= 0:
            raise HTTPException(400, f"Carton quantity must be strictly greater than 0 for size '{c_sz}'")
        packed_by_size[c_sz] = packed_by_size.get(c_sz, 0) + c_q

    for job in job_objs:
        j_size = str(job.get("size") or "").strip()
        j_max = int(job.get("completed_qty") or job.get("quantity") or 0)
        tot_packed = packed_by_size.get(j_size, 0)
        if tot_packed > j_max:
            raise HTTPException(
                400,
                f"Over-packing detected for size {j_size}: packed {tot_packed} pairs exceeds job quantity {j_max}"
            )

    job_by_size = {job.get("size"): str(job["_id"]) for job in job_objs}

    for c in payload.cartons:
        size = str(c.size).strip()
        qty = int(c.qty)
        job_id = job_by_size.get(size)
        if not job_id:
            raise HTTPException(400, f"Size {size} not found in color group jobs")
        ean_code = ean_map.get(size, "")
        target_job = job_obj_map.get(job_id, job_objs[0])
        j_style = str(target_job.get("style_code") or style_code or "").strip()
        mapped_sku = (
            target_job.get("mapped_from_sku") or
            target_job.get("external_sku") or
            (target_job.get("po_style_code") if str(target_job.get("po_style_code") or "").strip() != j_style else None)
        )

        if not mapped_sku and po_items:
            for li in po_items:
                if (str(li.get("style_code") or "").strip() == j_style and
                    str(li.get("color") or "").strip().upper() == str(color).strip().upper() and
                    str(li.get("size") or "").strip() == str(size).strip()):
                    v = li.get("external_sku") or li.get("mapped_from_sku") or li.get("customer_style_code") or (li.get("po_style_code") if str(li.get("po_style_code") or "").strip() != j_style else None)
                    if v and str(v).strip():
                        mapped_sku = str(v).strip()
                        break
            if not mapped_sku:
                for li in po_items:
                    if (str(li.get("style_code") or "").strip() == j_style and
                        str(li.get("color") or "").strip().upper() == str(color).strip().upper()):
                        v = li.get("external_sku") or li.get("mapped_from_sku") or li.get("customer_style_code") or (li.get("po_style_code") if str(li.get("po_style_code") or "").strip() != j_style else None)
                        if v and str(v).strip():
                            mapped_sku = str(v).strip()
                            break

        if not mapped_sku and sku_mapping_doc and sku_mapping_doc.get("external_sku"):
            mapped_sku = str(sku_mapping_doc["external_sku"]).strip()

        carton_docs.append({
            "job_id": job_id,
            "po_id": str(po_id),
            "style_id": str(style_id),
            "style_code": style_code,
            "po_style_code": mapped_sku or style_code,
            "mapped_from_sku": mapped_sku,
            "external_sku": mapped_sku,
            "color": color,
            "size": size,
            "ean_code": ean_code,
            "qty": qty,
            "box_number": None,
            "invoice_id": None,
            "packed_at": now_iso(),
            "packed_by": u["email"],
            "status": "packed"
        })

    if carton_docs:
        await db.packing_cartons.insert_many(carton_docs)

    durations = await _get_stage_durations(db=db)
    entered = now_iso()
    hours = float(durations.get("qc_pack", 12))
    deadline = _compute_deadline(entered, hours)
    
    for job in job_objs:
        stage_changing = job.get("stage") != "qc_pack"
        update = {
            "stage": "qc_pack",
            "stage_entered_at": entered,
            "stage_deadline": deadline,
            "updated_at": now_iso()
        }
        if stage_changing:
            history_entry = {
                "stage": "qc_pack", "at": entered, "by": u["email"],
                "notes": "QC & Pack Carton packing confirmed",
                "qc_pass": None, "rejected_qty": 0
            }
            await db.production_jobs.update_one(
                {"_id": job["_id"]},
                {"$set": update, "$push": {"history": history_entry}}
            )
        else:
            await db.production_jobs.update_one(
                {"_id": job["_id"]},
                {"$set": update}
            )

    return {"ok": True, "count": len(carton_docs)}


@invoice_packing_router.get("/production/jobs/carton-labels", dependencies=[Depends(pdf_rate_limiter)])
async def get_direct_carton_labels(job_ids: str, request: Request):
    """Generate carton labels directly for given job IDs."""
    await _get_user(request)
    db = _get_db(request)
    jids = job_ids.split(",")
    carton_docs = await db.packing_cartons.find({"job_id": {"$in": jids}}).sort([("size", 1), ("_id", 1)]).to_list(1000)
    if not carton_docs:
        raise HTTPException(400, "No cartons packed for these jobs")

    job_docs = await db.production_jobs.find({"_id": {"$in": [oid(jid) for jid in jids]}}).to_list(1000)
    po_numbers = {job.get("po_number") for job in job_docs if job and job.get("po_number")}
    if len(po_numbers) > 1:
        raise HTTPException(400, "Cannot merge carton labels for multiple PO numbers")

    cartons = [stringify(c) for c in carton_docs]
    total_cartons = len(cartons)
    for idx, c in enumerate(cartons):
        c["box_number"] = idx + 1
        c["total_cartons"] = total_cartons

    cartons = await _enrich_cartons_with_mapped_sku(cartons, db=db)

    job = await db.production_jobs.find_one({"_id": oid(jids[0])})
    po_number = job.get("po_number", "DRAFT") if job else "DRAFT"

    invoice_no = "DRAFT"
    invoice_id = next((c.get("invoice_id") for c in cartons if c.get("invoice_id")), None)
    if invoice_id:
        invoice = await db.invoices.find_one({"_id": oid(invoice_id)})
        if invoice:
            invoice_no = invoice.get("invoice_no", "DRAFT")

    pdf_bytes = build_carton_labels(cartons, po_number, invoice_no)
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="CartonLabels-{invoice_no}.pdf"'},
    )


@invoice_packing_router.get("/production/jobs/carton-list", dependencies=[Depends(pdf_rate_limiter)])
async def get_direct_carton_list(job_ids: str, request: Request):
    """Generate carton list directly for given job IDs."""
    await _get_user(request)
    db = _get_db(request)
    jids = job_ids.split(",")
    carton_docs = await db.packing_cartons.find({"job_id": {"$in": jids}}).sort([("size", 1), ("_id", 1)]).to_list(1000)
    if not carton_docs:
        raise HTTPException(400, "No cartons packed for these jobs")

    job_docs = await db.production_jobs.find({"_id": {"$in": [oid(jid) for jid in jids]}}).to_list(1000)
    po_numbers = {job.get("po_number") for job in job_docs if job and job.get("po_number")}
    if len(po_numbers) > 1:
        raise HTTPException(400, "Cannot merge carton lists for multiple PO numbers")

    cartons = [stringify(c) for c in carton_docs]
    total_cartons = len(cartons)
    for idx, c in enumerate(cartons):
        c["box_number"] = idx + 1
        c["total_cartons"] = total_cartons

    cartons = await _enrich_cartons_with_mapped_sku(cartons, db=db)

    job = await db.production_jobs.find_one({"_id": oid(jids[0])})
    po_doc = await db.pos.find_one({"_id": oid(job["po_id"])}) if (job and job.get("po_id")) else None
    po = stringify(po_doc) if po_doc else {"po_number": "DRAFT"}

    invoice_no = "DRAFT"
    invoice_id = next((c.get("invoice_id") for c in cartons if c.get("invoice_id")), None)
    if invoice_id:
        invoice = await db.invoices.find_one({"_id": oid(invoice_id)})
        if invoice:
            invoice_no = invoice.get("invoice_no", "DRAFT")

    pl_options = {
        "carton_dim": "60x50x30 CMS",
        "net_wt_per_carton": "",
        "gross_wt_per_carton": "",
        "dispatch_date": "",
        "transporter": "",
        "vehicle_no": "",
        "driver_name": "",
        "driver_phone": "",
        "site_code": "",
        "destination": "",
        "port": "",
        "notes": "",
    }
    excel_bytes = build_carton_list_xlsx(cartons, po, invoice_no, pl_options)
    return StreamingResponse(
        BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="CartonList-{invoice_no}.xlsx"'},
    )


# ── Unified Dispatch & Dispatch Records ────────────────────────────────────
@invoice_packing_router.post("/dispatch", dependencies=[Depends(pdf_rate_limiter)])
async def create_dispatch(payload: DispatchCreate, request: Request):
    """Unified dispatch action for one or more qc_pack jobs."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    if not payload.job_ids:
        raise HTTPException(400, "job_ids required")

    # F-019: Idempotency check
    idem_key = _extract_idempotency_key(payload, request)
    if idem_key:
        cached_dr = await db.dispatch_records.find_one({"idempotency_key": idem_key})
        if cached_dr and _is_active_dispatch(cached_dr) and cached_dr.get("zip_b64"):
            raw_zip = base64.b64decode(cached_dr["zip_b64"])
            inv_no = cached_dr.get("invoice_no") or "dispatch"
            return StreamingResponse(
                BytesIO(raw_zip), media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{inv_no}-dispatch.zip"',
                    "X-Dispatch-Record-Id": str(cached_dr["_id"]),
                    "X-Invoice-No": inv_no,
                    "X-Idempotent-Replay": "true",
                }
            )

    # Acquire per-job concurrency lock to block simultaneous double-click dispatches
    requested_lock_keys = sorted({str(j) for j in payload.job_ids if j})
    if any(k in _ACTIVE_DISPATCH_LOCKS for k in requested_lock_keys):
        raise HTTPException(409, "Dispatch already in progress for one or more selected cards. Please wait.")
    for k in requested_lock_keys:
        _ACTIVE_DISPATCH_LOCKS.add(k)

    try:
        return await _execute_dispatch_transaction(payload, u, db, idem_key)
    finally:
        for k in requested_lock_keys:
            _ACTIVE_DISPATCH_LOCKS.discard(k)


async def _execute_dispatch_transaction(payload: DispatchCreate, u: dict, db, idem_key: Optional[str]):

    # 1. Load PO
    po_doc = await db.pos.find_one({"_id": oid(payload.po_id)})
    if not po_doc:
        raise HTTPException(404, "PO not found")
    po = stringify(po_doc)

    # F-017: Validate every selected job against requested PO ID and PO number
    po_str_id = str(po_doc["_id"])
    po_no = str(po_doc.get("po_number") or "").strip()

    for jid in payload.job_ids:
        orig_job = await db.production_jobs.find_one({"_id": oid(jid)})
        if not orig_job:
            continue
        job_po_id = str(orig_job.get("po_id") or "")
        job_po_no = str(orig_job.get("po_number") or "").strip()
        if job_po_id and job_po_id != po_str_id:
            raise HTTPException(
                400,
                f"Job '{jid}' belongs to PO ID '{job_po_id}', not the requested PO '{po_str_id}'"
            )
        if job_po_no and po_no and job_po_no != po_no:
            raise HTTPException(
                400,
                f"Job '{jid}' belongs to PO '{job_po_no}', not the requested PO '{po_no}'"
            )

    # 1.5 Handle partial dispatch / job splitting if dispatch_quantities is provided
    effective_job_ids = []
    dispatch_qty_map = payload.dispatch_quantities or {}

    for jid in payload.job_ids:
        orig_job = await db.production_jobs.find_one({"_id": oid(jid)})
        if not orig_job:
            effective_job_ids.append(jid)
            continue

        orig_qty = int(orig_job.get("quantity", 0) or 0)
        if jid in dispatch_qty_map:
            raw_tq = dispatch_qty_map.get(jid)
            target_qty = int(raw_tq) if raw_tq is not None else 0
        else:
            target_qty = orig_qty

        # Skip zero-quantity lines (zero ordered qty or operator set Dispatch Now = 0)
        # so they neither block dispatch for missing cartons nor get invoiced/archived.
        if target_qty <= 0 or orig_qty <= 0:
            continue

        if 0 < target_qty < orig_qty:
            # Partial dispatch: split job
            rem_qty = orig_qty - target_qty
            orig_comp = orig_job.get("completed_qty", 0) or 0
            new_comp = min(target_qty, orig_comp)
            rem_comp = min(rem_qty, max(0, orig_comp - target_qty))

            # Split assignments
            orig_asgn = orig_job.get("assignments") or {}
            new_asgn = {}
            rem_asgn = {}
            if isinstance(orig_asgn, dict):
                for role_k, role_v in orig_asgn.items():
                    if isinstance(role_v, dict):
                        nv = dict(role_v)
                        rv = dict(role_v)
                        r_comp = role_v.get("completed_qty")
                        if r_comp is not None:
                            nv["completed_qty"] = min(target_qty, r_comp)
                            rv["completed_qty"] = min(rem_qty, max(0, r_comp - target_qty))
                        new_asgn[role_k] = nv
                        rem_asgn[role_k] = rv
                    else:
                        new_asgn[role_k] = role_v
                        rem_asgn[role_k] = role_v

            new_job_oid = ObjectId()
            now = now_iso()

            # 1. Create NEW split job (inherits assignments, full history, split lineage)
            new_job_doc = dict(orig_job)
            new_job_doc["_id"] = new_job_oid
            new_job_doc["id"] = str(new_job_oid)
            new_job_doc["quantity"] = target_qty
            new_job_doc["completed_qty"] = new_comp
            new_job_doc["assignments"] = new_asgn
            new_job_doc["split_from_job_id"] = str(orig_job["_id"])
            new_job_doc["created_at"] = now
            new_job_doc["updated_at"] = now

            new_split_hist = list(orig_job.get("split_history") or [])
            new_split_hist.append({
                "event": "created_from_split",
                "from_job_id": str(orig_job["_id"]),
                "split_qty": target_qty,
                "at": now,
                "by": u.get("email", "system"),
            })
            new_job_doc["split_history"] = new_split_hist

            new_hist = list(orig_job.get("history") or [])
            new_hist.append({
                "event": "created_from_split",
                "from_job_id": str(orig_job["_id"]),
                "split_qty": target_qty,
                "at": now,
                "by": u.get("email", "system"),
                "notes": f"Split from job {orig_job['_id']} for partial dispatch of {target_qty} pairs",
            })
            new_job_doc["history"] = new_hist

            await db.production_jobs.insert_one(new_job_doc)

            # 2. Update ORIGINAL job (remains active in current stage with reduced quantity)
            orig_split_hist = list(orig_job.get("split_history") or [])
            orig_split_hist.append({
                "event": "split",
                "split_to_job_id": str(new_job_oid),
                "split_qty": target_qty,
                "remaining_qty": rem_qty,
                "at": now,
                "by": u.get("email", "system"),
            })
            orig_hist = list(orig_job.get("history") or [])
            orig_hist.append({
                "event": "split",
                "at": now,
                "by": u.get("email", "system"),
                "notes": f"Partial dispatch split: {target_qty} pairs split to job {new_job_oid}, {rem_qty} pairs remaining",
            })

            await db.production_jobs.update_one(
                {"_id": orig_job["_id"]},
                {"$set": {
                    "quantity": rem_qty,
                    "completed_qty": rem_comp,
                    "assignments": rem_asgn,
                    "split_history": orig_split_hist,
                    "history": orig_hist,
                    "updated_at": now,
                }}
            )

            # 3. Reassign corresponding packed cartons to new_job_oid (F-016: cartons must align with target_qty, or split carton explicitly)
            orig_cartons = await db.packing_cartons.find({"job_id": jid, "status": "packed"}).to_list(5000)
            allocated = 0
            for c in orig_cartons:
                if allocated >= target_qty:
                    break
                c_q = int(c.get("qty", 0))
                if allocated + c_q <= target_qty:
                    await db.packing_cartons.update_one(
                        {"_id": c["_id"]},
                        {"$set": {"job_id": str(new_job_oid), "updated_at": now}}
                    )
                    allocated += c_q
                else:
                    needed = target_qty - allocated
                    rem_qty_in_carton = c_q - needed
                    if rem_qty_in_carton > 0:
                        split_carton_doc = dict(c)
                        split_carton_doc["_id"] = ObjectId()
                        split_carton_doc.pop("id", None)
                        split_carton_doc["job_id"] = str(orig_job["_id"])
                        split_carton_doc["qty"] = rem_qty_in_carton
                        split_carton_doc["created_at"] = now
                        split_carton_doc["updated_at"] = now
                        await db.packing_cartons.insert_one(split_carton_doc)

                    await db.packing_cartons.update_one(
                        {"_id": c["_id"]},
                        {"$set": {"job_id": str(new_job_oid), "qty": needed, "updated_at": now}}
                    )
                    allocated += needed
                    break

            if allocated < target_qty:
                raise HTTPException(
                    400,
                    f"Insufficient packed cartons ({allocated} pairs) to satisfy partial dispatch quantity of {target_qty} pairs for job {jid}"
                )

            effective_job_ids.append(str(new_job_oid))
        else:
            effective_job_ids.append(jid)

    if not effective_job_ids:
        raise HTTPException(400, "No jobs have a dispatch quantity greater than 0.")

    # 2. Load packed cartons
    carton_docs = await db.packing_cartons.find(
        {"job_id": {"$in": effective_job_ids}, "status": "packed"}
    ).sort([("size", 1), ("_id", 1)]).to_list(50000)

    if not carton_docs:
        raise HTTPException(400, "No packed cartons found for these jobs — run QC Pack first")

    cartons = [stringify(c) for c in carton_docs]

    # Verify that all effective jobs with non-zero quantity actually have packed cartons
    packed_job_ids = {str(c.get("job_id")) for c in cartons if c.get("job_id")}
    missing_jobs = [jid for jid in effective_job_ids if jid not in packed_job_ids]
    if missing_jobs:
        unpacked_docs = await db.production_jobs.find({"_id": {"$in": [oid(j) for j in missing_jobs]}}).to_list(100)
        unpacked_docs = [j for j in unpacked_docs if int(j.get("quantity", 0) or 0) > 0]
        if unpacked_docs:
            unpacked_labels = [f"{j.get('style_code')} ({j.get('color')} Sz {j.get('size')})" for j in unpacked_docs]
            raise HTTPException(
                400,
                f"Some selected jobs do not have packed cartons. Please pack cartons before dispatching: {', '.join(unpacked_labels[:5])}"
            )

    # Sort cartons by style_code, color, numeric size, and ID so multi-card merged dispatches are sequentially numbered
    def _carton_sort_key(c):
        sc = str(c.get("style_code") or "")
        co = str(c.get("color") or "")
        sz = str(c.get("size") or "")
        try:
            sz_num = float(sz)
        except ValueError:
            sz_num = float("inf")
        return (sc, co, sz_num, sz, str(c.get("id") or c.get("_id") or ""))

    cartons.sort(key=_carton_sort_key)

    # 3. Assign box_number 1..N
    for idx, c in enumerate(cartons):
        c["box_number"] = idx + 1

    cartons = await _enrich_cartons_with_mapped_sku(cartons, db=db)

    # 4. Build line items from packed qty
    po_items = po.get("line_items", [])
    qty_agg: dict = {}
    for c in cartons:
        sc = (c.get("style_code") or "").strip()
        color = (c.get("color") or "").strip()
        key = (sc, color)
        if key not in qty_agg:
            li_src = next((li for li in po_items if (li.get("style_code") or "").strip() == sc and (li.get("color") or "").strip().upper() == color.upper()), {})
            desc = (li_src.get("description") or "").strip()
            clean_desc = re.sub(r'(\s+\d+|\s*/?\s*Sz\s*\d+)+$', '', desc, flags=re.IGNORECASE).strip()
            po_style = (
                c.get("mapped_from_sku") or
                c.get("external_sku") or
                (c.get("po_style_code") if str(c.get("po_style_code") or "").strip() != sc else None) or
                li_src.get("external_sku") or
                li_src.get("mapped_from_sku") or
                li_src.get("customer_style_code") or
                (li_src.get("po_style_code") if str(li_src.get("po_style_code") or "").strip() != sc else None) or
                c.get("po_style_code") or
                sc
            )
            qty_agg[key] = {
                "style_code": sc,
                "po_style_code": po_style,
                "color": color,
                "qty": 0,
                "unit_price": float(li_src.get("unit_price") or 0),
                "description": clean_desc,
                "hsn_code": li_src.get("hsn_code") or "64029990",
                "mrp": li_src.get("mrp", ""),
            }
        qty_agg[key]["qty"] += (c.get("qty") or 0)

    line_items = [
        {
            "style_code": v["style_code"],
            "po_style_code": v.get("po_style_code", v["style_code"]),
            "description": v["description"],
            "color": v["color"],
            "hsn_code": v["hsn_code"],
            "quantity": v["qty"],
            "unit_price": v["unit_price"],
            "amount": round(v["qty"] * v["unit_price"], 2),
            "mrp": v["mrp"],
        }
        for v in qty_agg.values()
        if v["qty"] > 0
    ]

    if not line_items:
        raise HTTPException(400, "No packed quantities found — carton rows may have 0 qty")

    # 5. Prevent duplicate invoice/dispatch creation for already-billed jobs
    active_invs = await _find_active_invoices_for_jobs(db, effective_job_ids)
    if active_invs:
        existing_inv = active_invs[0]
        existing_no = existing_inv.get("invoice_no") or str(existing_inv.get("_id"))
        active_drs = await _find_active_dispatches_for_jobs(db, effective_job_ids)
        for dr in active_drs:
            if dr.get("zip_b64"):
                raw_zip = base64.b64decode(dr["zip_b64"])
                return StreamingResponse(
                    BytesIO(raw_zip),
                    media_type="application/zip",
                    headers={
                        "Content-Disposition": f'attachment; filename="{existing_no}-dispatch.zip"',
                        "X-Dispatch-Record-Id": str(dr["_id"]),
                        "X-Invoice-No": existing_no,
                        "X-Idempotent-Replay": "true",
                    },
                )
        raise HTTPException(
            409,
            f"Invoice {existing_no} already exists for these production card(s). Move completed cards to Archive or void {existing_no} before re-dispatching.",
        )

    invoice_no = await next_invoice_no(db=db)
    invoice_date = datetime.now().strftime("%d/%m/%Y")
    invoice_pdf = build_invoice(
        po, invoice_no, invoice_date,
        transport_mode=payload.transport_mode or "",
        vehicle_no=payload.vehicle_no or "",
        supply_date=payload.supply_date or "",
        line_items=line_items,
    )

    # 6. Packing list XLSX
    total_qty = sum(li["quantity"] for li in line_items)
    total_cartons = len(cartons)
    payload_po = dict(po)
    payload_po["original_line_items"] = po.get("original_line_items") or po.get("line_items", [])
    payload_po["invoice_line_items"] = line_items
    payload_po["line_items"] = po.get("original_line_items") or po.get("line_items", [])
    payload_po["total_quantity"] = total_qty
    payload_po["total_cartons"] = total_cartons
    payload_po["po_number"] = po.get("po_number", "")

    pl_options = {
        "carton_dim": payload.carton_dim or "60x50x30 CMS",
        "pcs_per_box": None,
        "net_wt_per_carton": payload.net_wt_per_carton or "",
        "gross_wt_per_carton": payload.gross_wt_per_carton or "",
        "dispatch_date": payload.dispatch_date or "",
        "transporter": payload.transporter or "",
        "vehicle_no": payload.vehicle_no or "",
        "driver_name": payload.driver_name or "",
        "driver_phone": payload.driver_phone or "",
        "site_code": payload.site_code or "",
        "destination": payload.destination or "",
        "port": payload.port or "",
        "notes": payload.notes or "",
    }
    packing_xlsx = await _generate_packing_bytes(payload_po, pl_options, payload.template_id, cartons=cartons, invoice_no=invoice_no, db=db)

    total_cartons = len(cartons)
    for c in cartons:
        c["total_cartons"] = total_cartons

    # 7. Carton Labels PDF & Carton List Excel
    labels_pdf = build_carton_labels(cartons, po.get("po_number", ""), invoice_no)
    carton_list_xlsx = build_carton_list_xlsx(cartons, po, invoice_no, pl_options)

    # 7b. E-Way Bill JSON
    totals = _compute_invoice_totals(po, line_items)
    eway_json = generate_eway_bill_bytes(
        po=po,
        line_items=line_items,
        totals=totals,
        invoice_no=invoice_no,
        invoice_date=invoice_date,
        transport_mode=payload.trans_mode or payload.transport_mode or "",
        vehicle_no=payload.vehicle_no or "",
        transporter=payload.transporter or "",
        transporter_id=payload.transporter_id or "",
        trans_distance=payload.trans_distance or 0,
        vehicle_type=payload.vehicle_type or "R",
        to_pincode=payload.to_pincode or "",
        to_place=payload.to_place or "",
        supply_date=payload.supply_date or "",
    )

    # 8. Store invoice record
    credit_days = _extract_credit_days(po.get("payment_terms", ""))
    is_merged = len(set((c.get("style_code"), c.get("color")) for c in cartons)) > 1
    inv_doc = {
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "invoice_iso_date": _invoice_iso_date(invoice_date),
        "due_date": None,
        "payment_terms_days": credit_days,
        "grn_date": None,
        "grn_recorded": False,
        "po_id": payload.po_id,
        "po_number": po.get("po_number"),
        "po_numbers": [po.get("po_number")],
        "client_name": po.get("client_name"),
        "job_ids": effective_job_ids,
        "line_items_snapshot": line_items,
        **totals,
        "transport_mode": payload.transport_mode,
        "vehicle_no": payload.vehicle_no,
        "supply_date": payload.supply_date,
        "by": u["email"],
        "created_at": now_iso(),
        "file_b64": base64.b64encode(invoice_pdf).decode("ascii"),
        "ewaybill_file_b64": base64.b64encode(eway_json).decode("ascii"),
        "merged": is_merged,
        "idempotency_key": idem_key,
    }
    inv_res = await db.invoices.insert_one(inv_doc)
    invoice_id = str(inv_res.inserted_id)
    inv_doc["_id"] = inv_res.inserted_id

    # Queue and sync invoice to Supabase sales_invoices
    await queue_invoice_sync(inv_doc, db=db)

    # Link invoice to PO in db.pos
    if payload.po_id:
        try:
            await db.pos.update_one(
                {"_id": oid(payload.po_id)},
                {"$set": {"invoice_no": invoice_no, "invoice_id": invoice_id, "invoice_date": invoice_date}}
            )
        except Exception as po_err:
            log.warning("Failed to link invoice to PO %s: %s", payload.po_id, po_err)

    # 9. Persist carton updates
    for c in cartons:
        await db.packing_cartons.update_one(
            {"_id": oid(c["id"])},
            {"$set": {
                "status": "dispatched",
                "invoice_id": invoice_id,
                "box_number": c["box_number"],
            }},
        )

    # 10. Persist dispatch_record
    snapshot = [
        {
            "box_number": c["box_number"],
            "ean_code": c.get("ean_code"),
            "qty": c.get("qty"),
            "size": c.get("size"),
            "color": c.get("color"),
            "style_code": c.get("style_code"),
            "style_id": c.get("style_id"),
            "job_id": c.get("job_id"),
        }
        for c in cartons
    ]
    dispatch_doc = {
        "invoice_id": invoice_id,
        "invoice_no": invoice_no,
        "dispatched_at": now_iso(),
        "dispatched_by": u["email"],
        "client_name": po.get("client_name"),
        "po_ids": [payload.po_id],
        "po_numbers": [po.get("po_number", "")],
        "job_ids": effective_job_ids,
        "packing_cartons_snapshot": snapshot,
        "total_cartons": total_cartons,
        "total_qty": total_qty,
        "invoice_file_b64": base64.b64encode(invoice_pdf).decode("ascii"),
        "packing_list_file_b64": base64.b64encode(packing_xlsx).decode("ascii"),
        "carton_labels_file_b64": base64.b64encode(labels_pdf).decode("ascii"),
        "carton_list_file_b64": base64.b64encode(carton_list_xlsx).decode("ascii"),
        "ewaybill_file_b64": base64.b64encode(eway_json).decode("ascii"),
        "idempotency_key": idem_key,
    }
    dr_res = await db.dispatch_records.insert_one(dispatch_doc)
    dispatch_record_id = str(dr_res.inserted_id)

    # 11. Advance job stages with invoice_id and invoice_no
    await _flag_jobs(effective_job_ids, "invoice_generated_at", invoice_id=invoice_id, invoice_no=invoice_no, dispatch_record_id=dispatch_record_id, db=db)

    if getattr(payload, "auto_archive", False) and effective_job_ids:
        now_arch = now_iso()
        arch_oids = [oid(j) for j in effective_job_ids if j]
        if arch_oids:
            await db.production_jobs.update_many(
                {"_id": {"$in": arch_oids}},
                {"$set": {
                    "archived": True,
                    "archived_at": now_arch,
                    "packing_generated_at": now_arch,
                }},
            )

    # 12. ZIP all documents
    date_tag = datetime.now().strftime("%Y%m%d-%H%M")
    zip_buf = BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"Invoice-{invoice_no}.pdf", invoice_pdf)
        zf.writestr(f"PackingList-{invoice_no}-{date_tag}.xlsx", packing_xlsx)
        zf.writestr(f"CartonLabels-{invoice_no}.pdf", labels_pdf)
        zf.writestr(f"CartonList-{invoice_no}-{date_tag}.xlsx", carton_list_xlsx)
        zf.writestr(f"EWayBill-{invoice_no}.json", eway_json)
    raw_zip = zip_buf.getvalue()
    if idem_key:
        try:
            await db.dispatch_records.update_one(
                {"_id": dr_res.inserted_id},
                {"$set": {"zip_b64": base64.b64encode(raw_zip).decode("ascii")}}
            )
        except Exception:
            pass
    zip_buf.seek(0)

    return StreamingResponse(
        zip_buf,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="Dispatch-{invoice_no}-{date_tag}.zip"',
            "X-Dispatch-Record-Id": dispatch_record_id,
            "X-Invoice-No": invoice_no,
        },
    )


@invoice_packing_router.get("/dispatch-records")
async def list_dispatch_records(
    request: Request,
    client: Optional[str] = None,
    po_number: Optional[str] = None,
    job_id: Optional[str] = None,
    limit: int = 200,
):
    """List all dispatch records (file bytes excluded for size)."""
    await _get_user(request)
    db = _get_db(request)
    q: dict = {}
    if client:
        q["client_name"] = {"$regex": re.escape(client), "$options": "i"}
    if po_number:
        q["po_numbers"] = {"$elemMatch": {"$regex": re.escape(po_number), "$options": "i"}}
    if job_id:
        q["job_ids"] = job_id
    proj = {
        "invoice_file_b64": 0,
        "packing_list_file_b64": 0,
        "carton_labels_file_b64": 0,
        "carton_list_file_b64": 0,
        "ewaybill_file_b64": 0,
    }
    docs = await db.dispatch_records.find(q, proj).sort("dispatched_at", -1).to_list(limit)
    return [stringify(d) for d in docs]


@invoice_packing_router.get("/dispatch-records/{dr_id}")
async def get_dispatch_record(dr_id: str, request: Request):
    """Full dispatch record detail (excludes file bytes)."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one(
        {"_id": oid(dr_id)},
        {"invoice_file_b64": 0, "packing_list_file_b64": 0, "carton_labels_file_b64": 0, "carton_list_file_b64": 0, "ewaybill_file_b64": 0},
    )
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    return stringify(doc)


@invoice_packing_router.get("/dispatch-records/{dr_id}/invoice", dependencies=[Depends(pdf_rate_limiter)])
async def download_dispatch_invoice(dr_id: str, request: Request):
    """Re-download the invoice PDF exactly as generated at dispatch time."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one({"_id": oid(dr_id)}, {"invoice_file_b64": 1, "invoice_no": 1})
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    raw = base64.b64decode(doc.get("invoice_file_b64") or "")
    if not raw:
        raise HTTPException(404, "Invoice file not stored for this record")
    inv_no = doc.get("invoice_no", "invoice")
    return StreamingResponse(
        BytesIO(raw), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="Invoice-{inv_no}.pdf"'},
    )


@invoice_packing_router.get("/dispatch-records/{dr_id}/packing-list", dependencies=[Depends(pdf_rate_limiter)])
async def download_dispatch_packing_list(dr_id: str, request: Request):
    """Re-download the packing list XLSX as generated at dispatch time."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one({"_id": oid(dr_id)}, {"packing_list_file_b64": 1, "invoice_no": 1})
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    raw = base64.b64decode(doc.get("packing_list_file_b64") or "")
    if not raw:
        raise HTTPException(404, "Packing list file not stored for this record")
    inv_no = doc.get("invoice_no", "dispatch")
    return StreamingResponse(
        BytesIO(raw),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="PackingList-{inv_no}.xlsx"'},
    )


@invoice_packing_router.get("/dispatch-records/{dr_id}/carton-labels", dependencies=[Depends(pdf_rate_limiter)])
async def download_dispatch_carton_labels(dr_id: str, request: Request):
    """Re-download the carton labels PDF as generated at dispatch time."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one({"_id": oid(dr_id)}, {"carton_labels_file_b64": 1, "invoice_no": 1})
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    raw = base64.b64decode(doc.get("carton_labels_file_b64") or "")
    if not raw:
        raise HTTPException(404, "Carton labels file not stored for this record")
    inv_no = doc.get("invoice_no", "dispatch")
    return StreamingResponse(
        BytesIO(raw), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="CartonLabels-{inv_no}.pdf"'},
    )


@invoice_packing_router.get("/dispatch-records/{dr_id}/carton-list", dependencies=[Depends(pdf_rate_limiter)])
async def download_dispatch_carton_list(dr_id: str, request: Request):
    """Re-download the carton list XLSX as generated at dispatch time."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one({"_id": oid(dr_id)}, {"carton_list_file_b64": 1, "invoice_no": 1})
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    raw = base64.b64decode(doc.get("carton_list_file_b64") or "")
    if not raw:
        raise HTTPException(404, "Carton list file not stored for this record")
    inv_no = doc.get("invoice_no", "dispatch")
    return StreamingResponse(
        BytesIO(raw),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="CartonList-{inv_no}.xlsx"'},
    )


@invoice_packing_router.get("/dispatch-records/{dr_id}/ewaybill", dependencies=[Depends(pdf_rate_limiter)])
async def download_dispatch_ewaybill(dr_id: str, request: Request):
    """Download the E-Way Bill JSON for a dispatch record.

    For legacy records that pre-date E-Way Bill integration, the JSON is
    generated on-the-fly from stored invoice and PO data.
    """
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one({"_id": oid(dr_id)})
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    inv_no = doc.get("invoice_no", "dispatch")

    raw = base64.b64decode(doc.get("ewaybill_file_b64") or "")
    if not raw:
        # Legacy fallback: generate on-the-fly
        inv = await db.invoices.find_one({"invoice_no": inv_no})
        po_ids = doc.get("po_ids", [])
        po = None
        if po_ids:
            po_doc = await db.pos.find_one({"_id": oid(po_ids[0])})
            if po_doc:
                po = stringify(po_doc)
        if not po:
            raise HTTPException(404, "PO not found for legacy E-Way Bill generation")
        li = (inv or {}).get("line_items_snapshot") or []
        totals = _compute_invoice_totals(po, li)
        inv_date = (inv or {}).get("invoice_date") or doc.get("dispatched_at", "")[:10]
        raw = generate_eway_bill_bytes(
            po=po, line_items=li, totals=totals,
            invoice_no=inv_no, invoice_date=inv_date,
            transport_mode=doc.get("transport_mode") or (inv or {}).get("transport_mode", ""),
            vehicle_no=doc.get("vehicle_no") or (inv or {}).get("vehicle_no", ""),
            transporter=doc.get("transporter") or (inv or {}).get("transporter") or (inv or {}).get("transporter_name", ""),
            transporter_id=doc.get("transporter_id") or (inv or {}).get("transporter_id", ""),
            trans_distance=doc.get("trans_distance") or (inv or {}).get("trans_distance", 0),
            vehicle_type=doc.get("vehicle_type") or (inv or {}).get("vehicle_type", "R"),
            to_pincode=doc.get("to_pincode") or (inv or {}).get("to_pincode", ""),
            to_place=doc.get("to_place") or (inv or {}).get("to_place", ""),
            supply_date=doc.get("supply_date") or (inv or {}).get("supply_date", ""),
        )
        # Backfill for future requests
        await db.dispatch_records.update_one(
            {"_id": oid(dr_id)},
            {"$set": {"ewaybill_file_b64": base64.b64encode(raw).decode("ascii")}},
        )

    return StreamingResponse(
        BytesIO(raw), media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="EWayBill-{inv_no}.json"'},
    )


@invoice_packing_router.post("/dispatch-records/{dr_id}/reprint", dependencies=[Depends(pdf_rate_limiter)])
async def reprint_dispatch_zip(dr_id: str, request: Request):
    """Re-download all dispatch documents as a ZIP (for reprinting)."""
    await _get_user(request)
    db = _get_db(request)
    doc = await db.dispatch_records.find_one({"_id": oid(dr_id)})
    if not doc:
        raise HTTPException(404, "Dispatch record not found")
    inv_no = doc.get("invoice_no", "dispatch")
    invoice_pdf = base64.b64decode(doc.get("invoice_file_b64") or "")
    packing_xlsx = base64.b64decode(doc.get("packing_list_file_b64") or "")
    labels_pdf = base64.b64decode(doc.get("carton_labels_file_b64") or "")
    carton_list_xlsx = base64.b64decode(doc.get("carton_list_file_b64") or "")
    eway_json = base64.b64decode(doc.get("ewaybill_file_b64") or "")
    zip_buf = BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if invoice_pdf:
            zf.writestr(f"Invoice-{inv_no}.pdf", invoice_pdf)
        if packing_xlsx:
            zf.writestr(f"PackingList-{inv_no}.xlsx", packing_xlsx)
        if labels_pdf:
            zf.writestr(f"CartonLabels-{inv_no}.pdf", labels_pdf)
        if carton_list_xlsx:
            zf.writestr(f"CartonList-{inv_no}.xlsx", carton_list_xlsx)
        if eway_json:
            zf.writestr(f"EWayBill-{inv_no}.json", eway_json)
    zip_buf.seek(0)
    return StreamingResponse(
        zip_buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="Reprint-{inv_no}.zip"'},
    )


# ── Packing Lists & Templates ─────────────────────────────────────────────
@invoice_packing_router.post("/packing-lists/job", dependencies=[Depends(pdf_rate_limiter)])
async def generate_packing_list(payload: PackingListGenerate, request: Request):
    """Generate a packing-list xlsx for a single PO (optionally filtered by jobs)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    po_doc = await db.pos.find_one({"_id": oid(payload.po_id)})
    if not po_doc:
        raise HTTPException(404, "PO not found")
    po = stringify(po_doc)
    payload_po = await _build_packing_payload(po, payload.job_ids, db=db)
    options = _packing_options_from_payload(payload)
    cartons = await db.packing_cartons.find({"job_id": {"$in": [oid(j) for j in payload.job_ids or []]}}).sort([("box_number", 1), ("_id", 1)]).to_list(1000)
    cartons = [stringify(c) for c in cartons] if cartons else None
    if cartons:
        cartons = await _enrich_cartons_with_mapped_sku(cartons, db=db)
    xlsx_bytes = await _generate_packing_bytes(payload_po, options, payload.template_id, cartons=cartons, db=db)

    rec = {
        "po_id": payload.po_id, "po_number": po.get("po_number"),
        "po_numbers": [po.get("po_number")],
        "client_name": po.get("client_name"),
        "job_ids": payload.job_ids or [],
        "template_id": payload.template_id,
        "options": options, "by": u["email"], "created_at": now_iso(),
        "file_b64": base64.b64encode(xlsx_bytes).decode("ascii"),
        "merged": False,
    }
    res = await db.packing_lists.insert_one(rec)
    await _flag_jobs(payload.job_ids or [], "packing_generated_at", db=db)

    fname = f"PackingList-{po.get('po_number','po')}-{datetime.now().strftime('%Y%m%d-%H%M')}.xlsx"
    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "X-Packing-List-Id": str(res.inserted_id),
        },
    )


@invoice_packing_router.post("/packing-lists/merged", dependencies=[Depends(pdf_rate_limiter)])
async def generate_merged_packing_list(payload: MergedPackingListGenerate, request: Request):
    """Generate ONE packing list covering jobs from multiple POs of the same client."""
    u = await _get_user(request)
    require_roles("admin", "manager", "sales")(u)
    db = _get_db(request)

    if not payload.job_ids:
        raise HTTPException(400, "Provide job_ids to merge")
    jobs = await db.production_jobs.find({"_id": {"$in": [oid(j) for j in payload.job_ids]}}).to_list(2000)
    if not jobs:
        raise HTTPException(404, "No jobs found")
    po_ids = list({j.get("po_id") for j in jobs if j.get("po_id")})
    po_docs = await db.pos.find({"_id": {"$in": [oid(p) for p in po_ids]}}).to_list(200)
    if not po_docs:
        raise HTTPException(404, "No POs found for these jobs")
    po_docs = [stringify(p) for p in po_docs]

    po_numbers = [p.get("po_number", "") for p in po_docs]
    if len(set([p for p in po_numbers if p])) > 1:
        raise HTTPException(400, "Cannot merge packing lists across different POs")
    parent = po_docs[0]

    job_ids_str = [str(j["_id"]) for j in jobs]
    all_items: list[dict] = []
    for p in po_docs:
        _, items = await _generate_invoice_payload(p, job_ids_str, db=db)
        if payload.sectioned:
            for it in items:
                it["_po_number"] = p.get("po_number", "")
        all_items.extend(items)

    payload_po = dict(parent)
    payload_po["original_line_items"] = parent.get("original_line_items") or parent.get("line_items", [])
    payload_po["invoice_line_items"] = all_items
    payload_po["line_items"] = parent.get("original_line_items") or parent.get("line_items", [])
    payload_po["total_quantity"] = sum((li.get("quantity") or 0) for li in all_items)
    payload_po["po_number"] = " + ".join(po_numbers)

    options = _packing_options_from_payload(payload)
    cartons = await db.packing_cartons.find({"job_id": {"$in": [oid(j) for j in job_ids_str]}}).sort([("box_number", 1), ("_id", 1)]).to_list(1000)
    cartons = [stringify(c) for c in cartons] if cartons else None
    if cartons:
        cartons = await _enrich_cartons_with_mapped_sku(cartons, db=db)
    xlsx_bytes = await _generate_packing_bytes(payload_po, options, payload.template_id, cartons=cartons, db=db)

    rec = {
        "merged": True, "po_numbers": po_numbers, "client_name": parent.get("client_name"),
        "job_ids": job_ids_str, "template_id": payload.template_id,
        "options": options, "by": u["email"], "created_at": now_iso(),
        "file_b64": base64.b64encode(xlsx_bytes).decode("ascii"),
    }
    res = await db.packing_lists.insert_one(rec)
    await _flag_jobs(job_ids_str, "packing_generated_at", db=db)

    fname = f"PackingList-MERGED-{datetime.now().strftime('%Y%m%d-%H%M')}.xlsx"
    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "X-Packing-List-Id": str(res.inserted_id),
        },
    )


@invoice_packing_router.get("/packing-lists")
async def list_packing_lists(request: Request, po_id: Optional[str] = None,
                             client: Optional[str] = None, limit: int = 200):
    """List saved packing lists. Optional filters: by po_id or client_name."""
    await _get_user(request)
    db = _get_db(request)
    q: dict = {}
    if po_id:
        q["po_id"] = po_id
    if client:
        q["client_name"] = {"$regex": re.escape(client), "$options": "i"}
    docs = await db.packing_lists.find(q, {"file_b64": 0}).sort("created_at", -1).to_list(limit)
    return [stringify(d) for d in docs]


@invoice_packing_router.get("/packing-lists/{plid}/file", dependencies=[Depends(pdf_rate_limiter)])
async def download_packing_list(plid: str, request: Request):
    await _get_user(request)
    db = _get_db(request)
    doc = await db.packing_lists.find_one({"_id": oid(plid)})
    if not doc:
        raise HTTPException(404, "Packing list not found")
    raw = base64.b64decode(doc.get("file_b64", "") or b"")
    if not raw:
        raise HTTPException(404, "File not stored for this entry")
    label = "MERGED" if doc.get("merged") else doc.get("po_number", "po")
    fname = doc.get("filename") or f"packing_list_{label}.xlsx"
    return StreamingResponse(
        BytesIO(raw),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@invoice_packing_router.post("/packing-list/preview")
async def preview_packing_list(payload: dict, request: Request):
    """Generate structured JSON preview of the packing list for pre-generation verification."""
    await _get_user(request)
    db = _get_db(request)
    po_id = payload.get("po_id")
    po_doc = None
    if po_id:
        po_doc = await db.pos.find_one({"_id": oid(po_id)})
    if not po_doc:
        po_doc = payload.get("po") or {}

    po = stringify(po_doc) if po_doc else {}
    line_items = po.get("line_items", [])

    pcs_per_box = int(payload.get("pcs_per_box") or 20)
    net_wt_unit = float(payload.get("net_wt_per_carton") or 10.8)
    gross_wt_unit = float(payload.get("gross_wt_per_carton") or 12.0)
    carton_dim = payload.get("carton_dim") or po.get("carton_dim") or "60x50x30 CMS"

    sizes = _resolve_sizes([], po)

    agg = {}
    for li in line_items:
        st = str(li.get("po_style_code") or li.get("mapped_from_sku") or li.get("external_sku") or li.get("customer_style_code") or li.get("style_code") or "").strip()
        co = str(li.get("color") or "").strip()
        slot = agg.setdefault((st, co), {"style": st, "color": co, "by_size": {s: 0 for s in sizes}, "total": 0})
        sz = str(li.get("size") or "").strip()
        q = int(li.get("quantity") or 0)
        if sz in slot["by_size"]:
            slot["by_size"][sz] += q
        slot["total"] += q

    rows = []
    total_pcs = 0
    total_cartons = 0
    total_net_wt = 0.0
    total_gross_wt = 0.0
    ctn_seq = 1

    for (st, co), rec in agg.items():
        n_boxes = max(1, (rec["total"] + pcs_per_box - 1) // pcs_per_box)
        c_range = f"{ctn_seq}-{ctn_seq + n_boxes - 1}" if n_boxes > 1 else str(ctn_seq)
        r_net = round(n_boxes * net_wt_unit, 3)
        r_gross = round(n_boxes * gross_wt_unit, 3)

        rows.append({
            "site_code": po.get("site_code") or "ZC_BLR-WH",
            "style": st,
            "color": co,
            "carton_no": c_range,
            "by_size": rec["by_size"],
            "pcs_per_carton": rec["total"],
            "per_carton": pcs_per_box,
            "total_cartons": n_boxes,
            "total_pcs": rec["total"],
            "net_weight": r_net,
            "gross_weight": r_gross,
        })
        ctn_seq += n_boxes
        total_pcs += rec["total"]
        total_cartons += n_boxes
        total_net_wt += r_net
        total_gross_wt += r_gross

    order_qty_map = {s: 0 for s in sizes}
    for li in line_items:
        sz = str(li.get("size") or "").strip()
        if sz in order_qty_map:
            order_qty_map[sz] += int(li.get("quantity") or 0)

    pack_qty_map = {s: 0 for s in sizes}
    for r in rows:
        for s in sizes:
            pack_qty_map[s] += r["by_size"].get(s, 0)

    excess_short_map = {s: pack_qty_map[s] - order_qty_map[s] for s in sizes}
    excess_short_pct_map = {}
    for s in sizes:
        ord_q = order_qty_map[s]
        excess_short_pct_map[s] = f"{((excess_short_map[s] / ord_q) * 100):.2f}%" if ord_q > 0 else "0.00%"

    tot_order = sum(order_qty_map.values())
    tot_pack = sum(pack_qty_map.values())
    tot_diff = tot_pack - tot_order
    tot_diff_pct = f"{((tot_diff / tot_order) * 100):.2f}%" if tot_order > 0 else "0.00%"

    return {
        "vendor": VENDOR,
        "destination": {
            "name": po.get("client_name") or "ZECODE-BANGLORE-2220 ZECODE-BANGLORE-2220",
            "address": po.get("client_address") or po.get("shipping_address") or "PLOT NO. 2J/2K, 3RD PHASE KIADB OBEDENAHALLI INDUSTRIAL AREA BANGLORE, KARNATAKA DODDABALLAPUR 561 BENGALURU KARNATAKA 561203",
            "gstin": po.get("client_gstin") or "29AAACS6995D2ZX",
        },
        "po": {
            "po_number": po.get("po_number", ""),
            "po_date": po.get("po_date", ""),
            "total_pcs": total_pcs,
            "total_cartons": total_cartons,
            "carton_dimension": carton_dim,
        },
        "sizes": sizes,
        "rows": rows,
        "grand_total": {
            "size_totals": pack_qty_map,
            "total_cartons": total_cartons,
            "total_pcs": total_pcs,
            "net_weight": round(total_net_wt, 3),
            "gross_weight": round(total_gross_wt, 3),
        },
        "order_summary": {
            "order_qty": order_qty_map,
            "pack_qty": pack_qty_map,
            "excess_short": excess_short_map,
            "excess_short_pct": excess_short_pct_map,
            "total_order_qty": tot_order,
            "total_pack_qty": tot_pack,
            "total_excess_short": tot_diff,
            "total_excess_short_pct": tot_diff_pct,
        }
    }


@invoice_packing_router.post("/packing-list/validate")
async def validate_packing_list(payload: dict, request: Request):
    """Validate packing list inputs before generation."""
    await _get_user(request)
    db = _get_db(request)
    errors = []

    po_id = payload.get("po_id")
    po_doc = None
    if po_id:
        po_doc = await db.pos.find_one({"_id": oid(po_id)})
    if not po_doc:
        po_doc = payload.get("po")
    if not po_doc:
        errors.append("PO not found or invalid PO data.")

    if po_doc:
        line_items = po_doc.get("line_items", [])
        if not line_items:
            errors.append("PO has no line items.")
        for idx, li in enumerate(line_items):
            qty = li.get("quantity")
            if qty is None or int(qty) < 0:
                errors.append(f"Line item #{idx+1} has invalid quantity: {qty}")
            if not li.get("style_code"):
                errors.append(f"Line item #{idx+1} missing style code.")

    carton_dim = payload.get("carton_dim") or (po_doc.get("carton_dim") if po_doc else None) or "60x50x30 CMS"
    if not carton_dim or not str(carton_dim).strip():
        errors.append("Carton dimension is required.")

    return {"valid": len(errors) == 0, "errors": errors}


@invoice_packing_router.get("/pos/{pid}/packing-list.pdf")
async def get_po_packing_list_pdf(pid: str, request: Request):
    """Generate and stream PDF packing list for a PO matching master visual reference PDF."""
    await _get_user(request)
    db = _get_db(request)
    po_doc = await db.pos.find_one({"_id": oid(pid)})
    if not po_doc:
        raise HTTPException(404, "PO not found")
    po = stringify(po_doc)
    pdf_bytes = build_packing_list_pdf(po)
    fname = f"PackingList-{po.get('po_number','po')}.pdf"
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{fname}"'}
    )


@invoice_packing_router.get("/pos/{pid}/packing-list.xlsx")
async def get_po_packing_list_xlsx(pid: str, request: Request):
    """Generate and stream Excel packing list for a PO matching master visual reference PDF."""
    await _get_user(request)
    db = _get_db(request)
    po_doc = await db.pos.find_one({"_id": oid(pid)})
    if not po_doc:
        raise HTTPException(404, "PO not found")
    po = stringify(po_doc)
    xlsx_bytes = build_default_packing_list(po)
    fname = f"PackingList-{po.get('po_number','po')}.xlsx"
    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'}
    )


@invoice_packing_router.get("/packing-templates")
async def list_packing_templates(request: Request):
    await _get_user(request)
    db = _get_db(request)
    docs = await db.packing_templates.find({}, {"file_b64": 0}).to_list(200)
    return [stringify(d) for d in docs]


@invoice_packing_router.post("/packing-templates")
async def create_packing_template(payload: PackingTemplateIn, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = _get_db(request)

    try:
        raw = base64.b64decode(payload.file_b64.split(",", 1)[-1] if "," in payload.file_b64 else payload.file_b64)
        import openpyxl as _ox
        _ox.load_workbook(io.BytesIO(raw))
    except Exception as e:
        raise HTTPException(400, f"Invalid xlsx file: {e}")

    doc = {
        "client_name": payload.client_name.strip(),
        "name": payload.name.strip(),
        "aliases": [a.strip() for a in (payload.aliases or []) if a and a.strip()],
        "file_b64": payload.file_b64,
        "by": u["email"],
        "created_at": now_iso(),
    }
    res = await db.packing_templates.insert_one(doc)
    doc["_id"] = res.inserted_id
    safe = stringify(doc)
    safe.pop("file_b64", None)
    await log_activity("create_packing_template", "settings", f"Created packing template: {payload.name}", u["email"], db=db)
    return safe


@invoice_packing_router.delete("/packing-templates/{tid}")
async def delete_packing_template(tid: str, request: Request):
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = _get_db(request)
    t = await db.packing_templates.find_one({"_id": oid(tid)})
    if not t:
        raise HTTPException(404, "Template not found")
    await db.packing_templates.delete_one({"_id": oid(tid)})
    await log_activity("delete_packing_template", "settings", f"Deleted packing template: {t.get('name')}", u["email"], db=db)
    return {"ok": True}


# ── Invoice Variance Explanation & Approval Workflow (U-006) ──────────────────

class InvoiceVarianceIn(BaseModel):
    variance_reason: str
    variance_category: str = "off_standard_adjustment"
    variance_amount: float
    notes: Optional[str] = ""
    attachment_url: Optional[str] = None


class InvoiceVarianceApprovalIn(BaseModel):
    approved: bool
    approval_notes: Optional[str] = ""


@invoice_packing_router.post("/invoices/{id}/variance")
async def record_invoice_variance(id: str, payload: InvoiceVarianceIn, request: Request):
    """Submit an explanation and financial justification for an invoice mismatch or off-standard charge (U-006)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "finance", "billing")(u)
    db = _get_db(request)

    target_oid = oid(id)
    inv = await db.invoices.find_one({"_id": target_oid})
    if not inv:
        raise HTTPException(404, "Invoice not found")

    user_email = u.get("email") or "system"
    now = now_iso()

    variance_entry = {
        "invoice_id": id,
        "invoice_no": inv.get("invoice_no"),
        "variance_reason": payload.variance_reason.strip(),
        "variance_category": payload.variance_category,
        "variance_amount": float(payload.variance_amount),
        "notes": payload.notes or "",
        "attachment_url": payload.attachment_url,
        "submitted_by": user_email,
        "submitted_at": now,
        "status": "pending_approval",
    }
    ins = await db.invoice_variances.insert_one(variance_entry)
    variance_entry["id"] = str(ins.inserted_id)
    variance_entry.pop("_id", None)

    # Attach to main invoice document
    await db.invoices.update_one(
        {"_id": target_oid},
        {"$set": {
            "has_variance": True,
            "variance_status": "pending_approval",
            "last_variance_id": variance_entry["id"],
            "variance_reason": payload.variance_reason,
            "variance_amount": float(payload.variance_amount),
            "variance_submitted_at": now,
            "variance_submitted_by": user_email,
        }}
    )

    await log_activity(
        "record_invoice_variance", "invoices",
        f"Submitted variance explanation for invoice {inv.get('invoice_no')}: {payload.variance_reason} (Amount: {payload.variance_amount})",
        user_email, db=db
    )

    return {"ok": True, "variance": variance_entry}


@invoice_packing_router.post("/invoices/{id}/variance/approve")
async def approve_invoice_variance(id: str, payload: InvoiceVarianceApprovalIn, request: Request):
    """Approve or reject a submitted invoice variance with manager audit notes (U-006)."""
    u = await _get_user(request)
    require_roles("admin", "manager")(u)
    db = _get_db(request)

    target_oid = oid(id)
    inv = await db.invoices.find_one({"_id": target_oid})
    if not inv:
        raise HTTPException(404, "Invoice not found")

    user_email = u.get("email") or "system"
    now = now_iso()
    new_status = "approved" if payload.approved else "rejected"

    await db.invoices.update_one(
        {"_id": target_oid},
        {"$set": {
            "variance_status": new_status,
            "variance_approved_by": user_email,
            "variance_approved_at": now,
            "variance_approval_notes": payload.approval_notes or "",
        }}
    )

    await db.invoice_variances.update_many(
        {"invoice_id": id, "status": "pending_approval"},
        {"$set": {
            "status": new_status,
            "reviewed_by": user_email,
            "reviewed_at": now,
            "review_notes": payload.approval_notes or "",
        }}
    )

    await log_activity(
        "approve_invoice_variance", "invoices",
        f"Variance for invoice {inv.get('invoice_no')} marked {new_status} by {user_email}",
        user_email, db=db
    )

    return {"ok": True, "invoice_id": id, "variance_status": new_status}


@invoice_packing_router.get("/invoices/{id}/variance")
async def get_invoice_variance(id: str, request: Request):
    """Retrieve all logged variance explanations and audit decisions for an invoice (U-006)."""
    await _get_user(request)
    db = _get_db(request)

    target_oid = oid(id)
    inv = await db.invoices.find_one({"_id": target_oid})
    if not inv:
        raise HTTPException(404, "Invoice not found")

    variances = await db.invoice_variances.find({"invoice_id": id}).sort("submitted_at", -1).to_list(100)
    for v in variances:
        v["id"] = str(v.pop("_id"))

    return {
        "invoice_id": id,
        "invoice_no": inv.get("invoice_no"),
        "variance_status": inv.get("variance_status", "none"),
        "variances": variances,
    }


@invoice_packing_router.get("/invoices-variances/pending")
async def list_pending_invoice_variances(request: Request):
    """List all invoices requiring accounting/manager approval for variances (U-006)."""
    u = await _get_user(request)
    require_roles("admin", "manager", "finance")(u)
    db = _get_db(request)

    pending = await db.invoice_variances.find({"status": "pending_approval"}).sort("submitted_at", -1).to_list(100)
    for p in pending:
        p["id"] = str(p.pop("_id"))

    return {"pending_variances": pending, "total": len(pending)}

