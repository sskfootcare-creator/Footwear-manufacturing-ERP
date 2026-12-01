"""B2B Purchase Orders & Production Job Stage Pydantic Models."""

from typing import List, Optional, Literal, Dict, Any
from pydantic import BaseModel

PRODUCTION_STAGES = [
    "planning", "procurement", "cutting", "folding", "attachment",
    "stitching", "lasting", "sole_pasting", "finishing", "qc_pack", "dispatched",
]


class POLineItem(BaseModel):
    style_code: str
    external_sku: Optional[str] = ""
    description: Optional[str] = ""
    color: Optional[str] = ""
    size: Optional[str] = ""
    hsn_code: Optional[str] = ""
    quantity: int
    unit_price: float
    amount: float


class POIn(BaseModel):
    po_number: str
    po_date: str
    client_name: str
    client_address: Optional[str] = ""
    billing_address: Optional[str] = ""
    shipping_address: Optional[str] = ""
    client_gstin: Optional[str] = ""
    client_state: Optional[str] = ""
    client_state_code: Optional[str] = ""
    delivery_date: Optional[str] = ""
    expiry_date: Optional[str] = ""
    extension_needed: Optional[bool] = None
    extension_status: Optional[str] = ""
    extension_requested_at: Optional[str] = ""
    extension_requested_by: Optional[str] = ""
    delay_reason: Optional[str] = ""
    alert_snoozed_until: Optional[str] = ""
    payment_terms: Optional[str] = ""
    currency: str = "INR"
    line_items: List[POLineItem]
    subtotal: float = 0
    cgst_rate: float = 0
    cgst_amount: float = 0
    sgst_rate: float = 0
    sgst_amount: float = 0
    igst_rate: float = 0
    igst_amount: float = 0
    grand_total: float = 0
    total_quantity: int = 0
    notes: Optional[str] = ""


class ProductionStageUpdate(BaseModel):
    stage: Optional[Literal["planning", "procurement", "cutting", "folding", "attachment",
                   "stitching", "lasting", "sole_pasting", "finishing", "qc_pack", "dispatched"]] = None
    completed_qty: Optional[int] = None
    rejected_qty: Optional[int] = None
    qc_pass: Optional[bool] = None
    notes: Optional[str] = ""
    confirm_skip: bool = False
    planning_notes: Optional[str] = None
    material_vendor_allocations: Optional[Dict[str, Any]] = None
    outside_labour: Optional[List[Dict[str, Any]]] = None


class ProductionJobDoc(BaseModel):
    source_type: Optional[str] = "b2b_client"
    po_id: Optional[str] = None
    po_number: Optional[str] = None
    client_name: Optional[str] = None
    style_code: str
    style_id: Optional[str] = None
    style_match_status: Optional[str] = None
    mapped_from_sku: Optional[str] = None
    sku_mapping_id: Optional[str] = None
    description: Optional[str] = ""
    color: Optional[str] = ""
    size: Optional[str] = ""
    quantity: int
    completed_qty: Optional[int] = 0
    rejected_qty: Optional[int] = 0
    stage: str = "planning"
    delivery_date: Optional[str] = ""
    stage_entered_at: Optional[str] = None
    stage_deadline: Optional[str] = None
    split_from_job_id: Optional[str] = None   # set on a job created by a split, points to the original job's id
    split_history: Optional[List[dict]] = None # optional: track split lineage if a job gets split more than once
    planning_notes: Optional[str] = None
    material_vendor_allocations: Optional[Dict[str, Any]] = None
    vendor_po_ids: Optional[List[str]] = None
    vendor_po_numbers: Optional[List[str]] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    components: Optional[Dict[str, Any]] = None
    component_tracks: Optional[Dict[str, Any]] = None
    component_specs: Optional[Dict[str, Any]] = None
    history: Optional[List[dict]] = None


class ComponentStageUpdate(BaseModel):
    component: Literal["upper", "bottom", "sole", "heel_gola"]
    stage: str
    completed_qty: Optional[int] = None
    worker_id: Optional[str] = None
    notes: Optional[str] = ""


class OutsideLabourWork(BaseModel):
    id: Optional[str] = None
    component: Literal["upper", "bottom", "sole", "heel_gola"]
    substage: Optional[str] = None
    vendor_id: str
    vendor_name: Optional[str] = ""
    rate: float
    qty: Optional[float] = None
    notes: Optional[str] = ""
    completed: Optional[bool] = False
    completed_at: Optional[str] = None
    vendor_bill_id: Optional[str] = None


class SubTaskAssignment(BaseModel):
    component: str
    substage: str
    worker_id: Optional[str] = None
    rate_per_pair: Optional[float] = None
    job_ids: Optional[List[str]] = None


class ComponentBulkAssign(BaseModel):
    worker_id: str
    rate_per_pair: Optional[float] = None
    overwrite: bool = False
    apply_to_subtasks: bool = False
    job_ids: Optional[List[str]] = None


class ArchiveJobsRequest(BaseModel):
    job_ids: List[str]


class MaterialAllocationItem(BaseModel):
    material_id: str
    material_code: str
    material_name: str
    category: Optional[str] = "other"
    unit: str
    color: Optional[str] = ""
    quantity: float
    rate: float
    amount: float
    vendor_id: str
    vendor_name: Optional[str] = ""


class GeneratePlanningVendorPOsIn(BaseModel):
    job_ids: List[str]
    customer_po_number: str
    style_code: str
    color: Optional[str] = ""
    expected_delivery_date: Optional[str] = ""
    notes: Optional[str] = ""


class POExtensionResponseIn(BaseModel):
    needs_extension: bool
    delay_reason: Optional[str] = ""
    new_delivery_date: Optional[str] = ""
    new_expiry_date: Optional[str] = ""
    snooze_days: Optional[int] = 0
    allocations: List[MaterialAllocationItem]
