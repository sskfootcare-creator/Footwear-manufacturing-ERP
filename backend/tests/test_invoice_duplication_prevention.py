"""Regression tests for preventing duplicate invoices, enforcing unique invoice
numbers under concurrency, auto-archiving on dispatch, and cleaning up legacy
duplicate invoices.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from routes.invoice_packing import invoice_packing_router, next_invoice_no


class MockCursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def sort(self, *_args, **_kwargs):
        return self

    def skip(self, *_args):
        return self

    async def to_list(self, limit=10000):
        return self.docs[:limit]


def _make_mock_coll(store: dict):
    coll = MagicMock()

    async def _find_one(q=None, *_args):
        q = q or {}
        if "_id" in q:
            return store.get(str(q["_id"]))
        for d in store.values():
            matched = True
            for k, v in q.items():
                if k == "invoice_no" and isinstance(v, str) and d.get("invoice_no") != v:
                    matched = False
                    break
                if k == "job_ids" and isinstance(v, dict) and "$in" in v:
                    if not (set(d.get("job_ids") or []) & set(v["$in"])):
                        matched = False
                        break
                if k == "idempotency_key" and d.get("idempotency_key") != v:
                    matched = False
                    break
            if matched:
                return d
        return None

    def _find(q=None, *_args):
        q = q or {}
        out = []
        for d in store.values():
            if "job_ids" in q and isinstance(q["job_ids"], dict) and "$in" in q["job_ids"]:
                if not (set(d.get("job_ids") or []) & set(q["job_ids"]["$in"])):
                    continue
            if "job_id" in q and isinstance(q["job_id"], dict) and "$in" in q["job_id"]:
                if d.get("job_id") not in q["job_id"]["$in"]:
                    continue
            if "status" in q and isinstance(q["status"], str) and d.get("status") != q["status"]:
                continue
            out.append(d)
        return MockCursor(out)

    async def _insert_one(doc):
        oid_val = doc.get("_id") or ObjectId()
        doc["_id"] = oid_val
        store[str(oid_val)] = doc
        return MagicMock(inserted_id=oid_val)

    async def _update_one(match, upd, upsert=False):
        target = None
        if "_id" in match:
            target = store.get(str(match["_id"]))
        if target is None and upsert:
            target = dict(match)
            store[str(match["_id"])] = target
        if target is not None:
            if "$set" in upd:
                target.update(upd["$set"])
            if "$push" in upd:
                for k, v in upd["$push"].items():
                    target.setdefault(k, []).append(v)
        return MagicMock(modified_count=1 if target else 0)

    async def _update_many(match, upd):
        cnt = 0
        oids = set(str(x) for x in (match.get("_id", {}) or {}).get("$in", []))
        for k, d in store.items():
            if oids and k not in oids:
                continue
            if "invoice_id" in match and d.get("invoice_id") != match["invoice_id"]:
                continue
            if "$set" in upd:
                d.update(upd["$set"])
                cnt += 1
        return MagicMock(modified_count=cnt)

    coll.find_one = AsyncMock(side_effect=_find_one)
    coll.find = MagicMock(side_effect=_find)
    coll.insert_one = AsyncMock(side_effect=_insert_one)
    coll.update_one = AsyncMock(side_effect=_update_one)
    coll.update_many = AsyncMock(side_effect=_update_many)
    return coll


class MockInvoiceDB:
    def __init__(self):
        self.invoices_store = {}
        self.dispatch_records_store = {}
        self.packing_cartons_store = {}
        self.packing_lists_store = {}
        self.packing_templates_store = {}
        self.sku_ean_codes_store = {}
        self.production_jobs_store = {}
        self.pos_store = {}
        self.counters_store = {}
        self.payments_store = {}
        self.grns_store = {}
        self.settings_store = {}
        self.sku_map_store = {}

        self.invoices = _make_mock_coll(self.invoices_store)
        self.dispatch_records = _make_mock_coll(self.dispatch_records_store)
        self.packing_cartons = _make_mock_coll(self.packing_cartons_store)
        self.packing_lists = _make_mock_coll(self.packing_lists_store)
        self.packing_templates = _make_mock_coll(self.packing_templates_store)
        self.sku_ean_codes = _make_mock_coll(self.sku_ean_codes_store)
        self.production_jobs = _make_mock_coll(self.production_jobs_store)
        self.pos = _make_mock_coll(self.pos_store)
        self.counters = _make_mock_coll(self.counters_store)
        self.payments = _make_mock_coll(self.payments_store)
        self.grns = _make_mock_coll(self.grns_store)
        self.settings = _make_mock_coll(self.settings_store)
        self.sku_map = _make_mock_coll(self.sku_map_store)
        self.po_ean_codes = _make_mock_coll({})
        self.audit_logs = MagicMock(insert_one=AsyncMock(return_value=MagicMock(inserted_id="audit_1")))


def _setup_mock_app(mock_env, monkeypatch):
    import server
    import routes.invoice_packing as ip_mod

    monkeypatch.setattr(server, "db", mock_env)
    monkeypatch.setattr(ip_mod, "_get_db", lambda _req=None: mock_env)

    async def _fake_user(_req=None):
        return {"email": "admin@sskfootcare.com", "role": "admin", "modules": ["orders_sales", "production"]}

    monkeypatch.setattr(ip_mod, "_get_user", _fake_user)
    monkeypatch.setattr(ip_mod, "queue_invoice_sync", AsyncMock())

    app = FastAPI()
    app.include_router(invoice_packing_router)
    return TestClient(app)


def test_concurrent_next_invoice_no_strictly_unique():
    env = MockInvoiceDB()

    async def _run():
        return await asyncio.gather(*(next_invoice_no(db=env) for _ in range(8)))

    nos = asyncio.run(_run())
    assert len(nos) == 8
    assert len(set(nos)) == 8, f"Duplicate sequence numbers generated under concurrency: {nos}"
    assert nos == [f"SSK26-27-{i:03d}" for i in range(16, 24)]


def test_dispatch_never_duplicates_existing_invoice(monkeypatch):
    env = MockInvoiceDB()
    client = _setup_mock_app(env, monkeypatch)

    po_id = ObjectId()
    j1 = str(ObjectId())
    env.pos_store[str(po_id)] = {
        "_id": po_id,
        "po_number": "2228012913",
        "client_name": "YARAM SILK MILLS LTD.",
        "payment_terms": "45 days from GRN",
        "cgst_rate": 6,
        "sgst_rate": 6,
        "igst_rate": 0,
        "line_items": [{"style_code": "SSK-201", "color": "Black", "size": "7", "quantity": 40, "unit_price": 500}],
    }
    env.production_jobs_store[j1] = {
        "_id": ObjectId(j1),
        "po_id": str(po_id),
        "po_number": "2228012913",
        "style_code": "SSK-201",
        "color": "Black",
        "size": "7",
        "quantity": 40,
        "completed_qty": 40,
        "stage": "qc_pack",
    }
    c1 = ObjectId()
    env.packing_cartons_store[str(c1)] = {
        "_id": c1,
        "job_id": j1,
        "style_code": "SSK-201",
        "color": "Black",
        "size": "7",
        "qty": 40,
        "status": "packed",
    }

    # First dispatch creates 1 invoice & 1 dispatch record
    res1 = client.post("/api/dispatch", json={"job_ids": [j1], "po_id": str(po_id), "idempotency_key": "k1"})
    assert res1.status_code == 200, res1.text
    assert len(env.invoices_store) == 1
    first_no = res1.headers["x-invoice-no"]

    # Simulate an un-archived card somehow still having packed cartons + NEW idempotency key:
    # Second dispatch MUST NEVER insert a second invoice:
    # 1) When dispatch_record has cached zip_b64 -> replay 200 with X-Idempotent-Replay
    env.packing_cartons_store[str(c1)]["status"] = "packed"
    for dr in env.dispatch_records_store.values():
        dr["zip_b64"] = dr.get("zip_b64") or __import__("base64").b64encode(res1.content).decode("ascii")
    res2 = client.post("/api/dispatch", json={"job_ids": [j1], "po_id": str(po_id), "idempotency_key": "k2-different"})
    assert res2.status_code == 200
    assert res2.headers.get("x-idempotent-replay") == "true"
    assert res2.headers["x-invoice-no"] == first_no
    assert len(env.invoices_store) == 1
    assert len(env.dispatch_records_store) == 1

    # 2) If dispatch_record zip cache is absent -> return 409 Conflict instead of creating duplicate
    for dr in env.dispatch_records_store.values():
        dr.pop("zip_b64", None)
    res3 = client.post("/api/dispatch", json={"job_ids": [j1], "po_id": str(po_id), "idempotency_key": "k3-different"})
    assert res3.status_code == 409
    assert first_no in res3.json()["detail"]
    assert len(env.invoices_store) == 1


def test_dispatch_auto_archive_flag(monkeypatch):
    env = MockInvoiceDB()
    client = _setup_mock_app(env, monkeypatch)

    po_id = ObjectId()
    j1 = str(ObjectId())
    env.pos_store[str(po_id)] = {
        "_id": po_id,
        "po_number": "PO-ARCH-1",
        "client_name": "TEST CLIENT",
        "cgst_rate": 6,
        "sgst_rate": 6,
        "line_items": [{"style_code": "S1", "color": "Tan", "size": "6", "quantity": 20, "unit_price": 400}],
    }
    env.production_jobs_store[j1] = {
        "_id": ObjectId(j1),
        "po_id": str(po_id),
        "po_number": "PO-ARCH-1",
        "style_code": "S1",
        "color": "Tan",
        "size": "6",
        "quantity": 20,
        "completed_qty": 20,
        "stage": "qc_pack",
    }
    c1 = ObjectId()
    env.packing_cartons_store[str(c1)] = {
        "_id": c1, "job_id": j1, "style_code": "S1", "color": "Tan", "size": "6", "qty": 20, "status": "packed"
    }

    res = client.post("/api/dispatch", json={"job_ids": [j1], "po_id": str(po_id), "auto_archive": True})
    assert res.status_code == 200
    assert env.production_jobs_store[j1]["stage"] == "dispatched"
    assert env.production_jobs_store[j1]["archived"] is True


def test_merged_invoice_blocks_already_invoiced_dispatched_cards(monkeypatch):
    env = MockInvoiceDB()
    client = _setup_mock_app(env, monkeypatch)

    po_id = ObjectId()
    j1 = str(ObjectId())
    j2 = str(ObjectId())
    inv_id = ObjectId()
    env.pos_store[str(po_id)] = {
        "_id": po_id,
        "po_number": "2228012913",
        "client_name": "YARAM SILK MILLS LTD.",
        "cgst_rate": 6,
        "sgst_rate": 6,
        "line_items": [
            {"style_code": "S1", "color": "Black", "size": "6", "quantity": 24, "unit_price": 500},
            {"style_code": "S2", "color": "Brown", "size": "7", "quantity": 24, "unit_price": 500},
        ],
    }
    env.production_jobs_store[j1] = {"_id": ObjectId(j1), "po_id": str(po_id), "po_number": "2228012913", "style_code": "S1", "color": "Black", "size": "6", "quantity": 24, "stage": "dispatched"}
    env.production_jobs_store[j2] = {"_id": ObjectId(j2), "po_id": str(po_id), "po_number": "2228012913", "style_code": "S2", "color": "Brown", "size": "7", "quantity": 24, "stage": "dispatched"}
    env.invoices_store[str(inv_id)] = {
        "_id": inv_id,
        "invoice_no": "SSK26-27-065",
        "invoice_date": "16/12/2026",
        "po_id": str(po_id),
        "po_number": "2228012913",
        "job_ids": [j1],
        "status": "pending",
        "active": True,
    }

    # Trying to merge j1 (already invoiced in SSK26-27-065) with j2 must fail with 409
    res = client.post(
        "/api/invoices/merged",
        json={"entries": [{"po_id": str(po_id), "job_ids": [j1, j2]}]},
    )
    assert res.status_code == 409
    assert "SSK26-27-065" in res.json()["detail"]
    assert len(env.invoices_store) == 1


def test_deduplicate_legacy_invoices_keeps_canonical_and_voids_clones(monkeypatch):
    env = MockInvoiceDB()
    client = _setup_mock_app(env, monkeypatch)

    env.production_jobs.update_many = AsyncMock(return_value=MagicMock(modified_count=0))
    env.dispatch_records.update_many = AsyncMock(return_value=MagicMock(modified_count=0))
    env.grns.find = MagicMock(return_value=MockCursor([]))

    inv_a1 = ObjectId()
    inv_a2 = ObjectId()
    inv_b1 = ObjectId()
    inv_b2 = ObjectId()

    env.invoices_store.update({
        str(inv_a1): {"_id": inv_a1, "invoice_no": "SSK26-27-065", "invoice_date": "16/12/2026", "po_number": "2228012913", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:00:00Z", "active": True},
        str(inv_a2): {"_id": inv_a2, "invoice_no": "SSK26-27-065", "invoice_date": "16/12/2026", "po_number": "2228012913", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:01:00Z", "active": True},
        str(inv_b1): {"_id": inv_b1, "invoice_no": "SSK26-27-068", "invoice_date": "16/12/2026", "po_number": "2228012912", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:05:00Z", "active": True},
        str(inv_b2): {"_id": inv_b2, "invoice_no": "SSK26-27-068", "invoice_date": "16/12/2026", "po_number": "2228012912", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:06:00Z", "grn_recorded": True, "active": True},
    })

    # Check summary before cleanup
    res_dup = client.get("/api/invoices/duplicates")
    assert res_dup.status_code == 200
    assert res_dup.json()["duplicate_extra_count"] == 2

    # Run deduplication
    res_clean = client.post("/api/admin/deduplicate-invoices")
    assert res_clean.status_code == 200
    data = res_clean.json()
    assert data["voided_duplicate_count"] == 2
    assert set(data["cleaned_invoice_numbers"]) == {"SSK26-27-065", "SSK26-27-068"}

    # Canonical records remain active; clones are voided + inactive; GRN-recorded clone (inv_b2) is kept as canonical
    assert env.invoices_store[str(inv_a1)].get("active") is not False
    assert env.invoices_store[str(inv_a2)]["status"] == "voided"
    assert env.invoices_store[str(inv_a2)]["active"] is False

    assert env.invoices_store[str(inv_b2)].get("active") is not False
    assert env.invoices_store[str(inv_b1)]["status"] == "voided"
    assert env.invoices_store[str(inv_b1)]["active"] is False


def test_dispatch_skips_zero_qty_unpacked_sizes(monkeypatch):
    env = MockInvoiceDB()
    client = _setup_mock_app(env, monkeypatch)

    po_id = ObjectId()
    j_sz3 = str(ObjectId())
    j_sz4 = str(ObjectId())
    j_sz3_zero = str(ObjectId())

    env.pos_store[str(po_id)] = {
        "_id": po_id,
        "po_number": "PO-ZERO-SZ3",
        "client_name": "TEST CLIENT",
        "payment_terms": "30 days",
        "cgst_rate": 6,
        "sgst_rate": 6,
        "igst_rate": 0,
        "line_items": [
            {"style_code": "SSK_00013", "color": "IVORY", "size": "3", "quantity": 12, "unit_price": 500},
            {"style_code": "SSK_00013", "color": "IVORY", "size": "4", "quantity": 24, "unit_price": 500},
        ],
    }
    env.production_jobs_store[j_sz3] = {
        "_id": ObjectId(j_sz3),
        "po_id": str(po_id),
        "po_number": "PO-ZERO-SZ3",
        "style_code": "SSK_00013",
        "color": "IVORY",
        "size": "3",
        "quantity": 12,
        "completed_qty": 0,
        "stage": "qc_pack",
    }
    env.production_jobs_store[j_sz3_zero] = {
        "_id": ObjectId(j_sz3_zero),
        "po_id": str(po_id),
        "po_number": "PO-ZERO-SZ3",
        "style_code": "SSK_00013",
        "color": "IVORY",
        "size": "3",
        "quantity": 0,
        "completed_qty": 0,
        "stage": "qc_pack",
    }
    env.production_jobs_store[j_sz4] = {
        "_id": ObjectId(j_sz4),
        "po_id": str(po_id),
        "po_number": "PO-ZERO-SZ3",
        "style_code": "SSK_00013",
        "color": "IVORY",
        "size": "4",
        "quantity": 24,
        "completed_qty": 24,
        "stage": "qc_pack",
    }
    c4 = ObjectId()
    env.packing_cartons_store[str(c4)] = {
        "_id": c4,
        "job_id": j_sz4,
        "style_code": "SSK_00013",
        "color": "IVORY",
        "size": "4",
        "qty": 24,
        "status": "packed",
    }

    # 1. All zero dispatch quantities must return a clear 400
    res_all_zero = client.post(
        "/api/dispatch",
        json={
            "job_ids": [j_sz3, j_sz4],
            "po_id": str(po_id),
            "dispatch_quantities": {j_sz3: 0, j_sz4: 0},
        },
    )
    assert res_all_zero.status_code == 400
    assert "greater than 0" in res_all_zero.json()["detail"].lower()

    # 2. Non-zero unpacked size still blocks dispatch
    res_unpacked = client.post(
        "/api/dispatch",
        json={
            "job_ids": [j_sz3, j_sz4],
            "po_id": str(po_id),
            "dispatch_quantities": {j_sz3: 12, j_sz4: 24},
        },
    )
    assert res_unpacked.status_code == 400
    assert "do not have packed cartons" in res_unpacked.json()["detail"].lower()
    assert "Sz 3" in res_unpacked.json()["detail"]

    # 3. Zero-qty Sz 3 (explicit 0 and orig_qty 0) is skipped cleanly without carton error
    res_ok = client.post(
        "/api/dispatch",
        json={
            "job_ids": [j_sz3, j_sz3_zero, j_sz4],
            "po_id": str(po_id),
            "idempotency_key": "zero-sz3-ok",
            "dispatch_quantities": {j_sz3: 0, j_sz4: 24},
        },
    )
    assert res_ok.status_code == 200, res_ok.text
    assert len(env.invoices_store) == 1
    inv = next(iter(env.invoices_store.values()))
    assert inv["job_ids"] == [j_sz4]
    assert env.production_jobs_store[j_sz3]["stage"] == "qc_pack"
