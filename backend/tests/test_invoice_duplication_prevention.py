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
from tests.test_invoice_packing_routes import MockCursor, MockInvoiceDB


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

    env.invoices_store = {
        str(inv_a1): {"_id": inv_a1, "invoice_no": "SSK26-27-065", "invoice_date": "16/12/2026", "po_number": "2228012913", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:00:00Z", "active": True},
        str(inv_a2): {"_id": inv_a2, "invoice_no": "SSK26-27-065", "invoice_date": "16/12/2026", "po_number": "2228012913", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:01:00Z", "active": True},
        str(inv_b1): {"_id": inv_b1, "invoice_no": "SSK26-27-068", "invoice_date": "16/12/2026", "po_number": "2228012912", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:05:00Z", "active": True},
        str(inv_b2): {"_id": inv_b2, "invoice_no": "SSK26-27-068", "invoice_date": "16/12/2026", "po_number": "2228012912", "client_name": "YARAM SILK MILLS LTD.", "created_at": "2026-12-16T09:06:00Z", "grn_recorded": True, "active": True},
    }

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
