"""SSK Footcare Management System — FastAPI backend."""
from dotenv import load_dotenv
from pathlib import Path
load_dotenv(Path(__file__).parent / ".env")



import os
import re
import logging
logger = logging.getLogger("server")
import asyncio
import httpx
from datetime import datetime, timezone, timedelta
from enum import Enum
from typing import List, Optional, Literal, Dict, Any, Tuple
from contextlib import asynccontextmanager

from fastapi import FastAPI, APIRouter, HTTPException, Request, Response, Depends, UploadFile, File, Query
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field, EmailStr, field_validator
from pydantic_core import PydanticCustomError
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument

from common.id_utils import to_object_id, to_str_id, is_valid_object_id, query_entity_id, normalize_document_ids
from services.upload_validator import validate_uploaded_file, sanitize_filename, enforce_durable_storage_policy, get_deployment_profile, ALLOWED_IMAGE_EXTENSIONS
from services.audit_service import record_audit_event, compute_diff

import jwt
from auth import (
    hash_password, verify_password,
    create_access_token, create_refresh_token, validate_password,
    set_auth_cookies, clear_auth_cookies,
    get_current_user_factory, require_roles, seed_admin,
    JWT_ALGORITHM, JWT_ISSUER, JWT_AUDIENCE, get_jwt_secret, validate_jwt_secret,
    get_environment,
)
from constants import (
    MAX_IMAGE_UPLOAD_BYTES,
    MAX_IMAGE_PIXELS,
    ALLOWED_IMAGE_MIME_TYPES,
    ALLOWED_IMAGE_EXTENSIONS,
    DASHBOARD_STATS_CACHE_TTL,
    DASHBOARD_QUERY_BATCH_SIZE,
    DASHBOARD_MAX_DOCS_LIMIT,
)
from circuit_breaker import get_circuit_breakers_status
from secrets_manager import default_secrets_manager
from routes.auth import (
    auth_router,
    # rate-limit state + helpers re-exported for backward-compat with tests
    _login_failures,
    redis_client,
    check_rate_limit,
    record_login_failure,
    clear_login_failures,
    LOGIN_MAX_ATTEMPTS,
    LOGIN_WINDOW_SECONDS,
    # auth route functions — imported so tests can call them directly
    login,
    logout,
    refresh_token_route,
    me,
    forgot_password,
    reset_password,
    list_users,
    create_user,
    update_user,
    delete_user,
    # password-reset helpers
    _hash_reset_token,
    _reset_link_base,
    _send_reset_email,
    PASSWORD_RESET_TTL_HOURS,
    ForgotPasswordInput,
    ResetPasswordInput,
)
from collections import defaultdict
from po_extractor import extract_po_from_pdf, extract_po_from_xlsx
from pdf_docs import generate_dispatch_challan_pdf, build_invoice
from packing_list import build_default_packing_list, build_from_template, build_dispatch_packing_list, build_carton_list_xlsx, build_packing_list_pdf, VENDOR, DEFAULT_SIZES
STANDARD_SIZES = DEFAULT_SIZES
from pdf_procurement import build_material_requirement
from pdf_card import build_production_card, build_production_card_dual_a4
from pdf_carton_label import build_carton_labels
from fastapi.responses import StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from io import BytesIO
import uuid
import boto3
from models import *
from rate_limiter import upload_rate_limiter, pdf_rate_limiter, bulk_import_rate_limiter
from services.imagekit_service import (
    is_imagekit_configured,
    get_imagekit_config,
    upload_to_imagekit_async,
    delete_from_imagekit_async,
    generate_v2_auth_token,
    build_image_variants,
)


# ---------- DB & app ----------
from routes.plm import plm_router, DEFAULT_PLM_FOLDERS
from routes.settings import settings_router
from routes.workers import workers_router
from routes.staff_payroll import staff_payroll_router
from routes.investors import investors_router
from routes.email_inbox import email_inbox_router
from routes.sampling import sampling_router
from routes.catalogue import catalogue_router
from routes.vendors import vendors_router
from routes.banking import banking_router
from routes.reports import reports_router
from routes.notifications import notifications_router
from routes.components import (
    components_router,
    _serialize_component,
    _build_size_matrix_pivot,
    _apply_component_movement,
    _record_component_movement,
)
from routes.expenses import expenses_router
from routes.daily_tasks import daily_tasks_router
from routes.sku_map import (
    sku_map_router,
    resolve_style,
    split_leaf_sku,
    _norm_key,
    _norm_marketplace,
    _update_unmatched_jobs_for_sku_mapping,
    _seed_parser_templates,
    _resolve_marketplace_sku,
    _log_unresolved_sku,
    _parse_sku,
    _get_parser_template,
    SUPPORTED_MARKETPLACES,
    DEFAULT_PARSER_PATTERNS,
)
from routes.online_reconciliation import (
    online_reconciliation_router,
    _compute_online_profitability,
    _per_style_settlement_split,
    _sum_settlement_fields,
)
from routes.materials import (
    materials_router,
    _sync_material_to_component,
    _get_material_balance,
    _auto_consume_inventory,
    _compute_material_requirement,
    _calculate_material_weighted_avg,
    _compute_material_inventory_summary,
    list_inventory,
    create_movement,
    list_movements,
)
from routes.inventory import (
    inventory_router,
    _seed_fg_inventory_for_lifecycle,
    _get_or_create_fg_row,
    _apply_movement,
    _resolve_style_by_code,
    _MOVEMENT_DELTAS,
    STANDARD_SIZES,
)
from routes.invoice_packing import (
    invoice_packing_router,
    list_invoices,
    get_invoice,
    next_invoice_no,
    _get_max_invoice_seq,
    _extract_credit_days,
    _due_iso,
    _compute_invoice_totals,
    _invoice_iso_date,
    _decorate_invoice,
    _aggregate_payments_for_invoices,
    _aggregate_grn_adjustments,
    _generate_invoice_payload,
    _enrich_cartons_with_mapped_sku,
    _build_packing_payload,
    _packing_options_from_payload,
    _auto_pick_template,
    _generate_packing_bytes,
    _flag_jobs,
    CartonIn,
    EanCodeSimple,
    CartonRowSimple,
    QcPackConfirmIn,
    EanCodeIn,
)
from routes.wms import (
    wms_router,
    _seed_warehouse_locations,
    _allocate_to_locations,
    _deduct_from_locations,
    _deduct_from_specific_location,
    _sync_warehouse_locations,
    _find_style_home_cell,
    _pick_new_cell_for_style,
    _next_picklist_no,
    _generate_picklist_for_order,
    LocationBlockIn,
    ProduceCellIn,
    ProductionCardIn,
    PicklistItemIn,
    PicklistIn,
    PickItemIn,
    PicklistPatchIn,
    WAREHOUSE_ROWS,
    RACKS_PER_ROW,
    RACKS,
    CELLS_PER_RACK,
    CAPACITY,
)
from routes.pos import (
    pos_router,
    validate_po_styles,
    _attach_po_profitability,
    _attach_po_status,
    _sync_po_sku_mappings,
    _flag_jobs,
    _archive_if_complete,
    _build_client_ledger,
    next_grn_no,
    next_payment_no,
    compute_po_profitability,
    compute_style_costing_async,
    list_pos,
    get_po,
    create_po,
    update_po,
    delete_po,
    create_grn,
    delete_grn,
    list_grns,
    get_grn,
    create_payment,
    list_payments,
    delete_payment,
    list_clients,
    client_ledger,
    report_payroll,
    list_jobs,
    update_job,
    list_defects,
    create_defect,
    update_defect,
    delete_defect,
    get_b2b_profitability,
    extract_po,
)
from routes.online_orders import (
    online_orders_router,
    _seed_order_import_format_configs,
    ORDER_CANONICAL_FIELDS,
    DISPATCH_CANONICAL_FIELDS,
    MONTHLY_REPORT_CANONICAL_FIELDS,
    SETTLEMENT_CANONICAL_FIELDS,
    OrderImportFormatConfigIn,
    OrderImportFormatConfigUpdate,
    OnlineOrderImportResult,
    list_order_import_format_configs,
    get_order_import_format_config,
    create_order_import_format_config,
    update_order_import_format_config,
    delete_order_import_format_config,
    import_configured_online_orders,
    import_dispatch_orders,
    import_monthly_report,
    _classify_monthly_row,
    import_settlement,
    list_settlements,
    settlement_summary,
    reconciliation_summary,
    import_online_orders,
    list_online_orders,
    _parse_and_resolve_order_row,
    import_online_orders_configured,
    import_dispatch_configured,
    import_settlement_report,
    _parse_and_resolve_settlement_row,
)
from routes.online_returns_engine import online_returns_router
from routes.styles import (
    styles_router,
    suggest_gst_pct,
    get_gst_config,
    get_effective_bom,
    compute_style_costing,
    compute_style_costing_from_jobs,
    compute_style_costing_async,
    compute_po_profitability,
    _default_lifecycle,
    _get_or_create_lifecycle,
    _generate_back_track_number,
    _validate_online_status_transition,
    _seed_color_master,
    resolve_color_code,
    _next_style_code,
    build_catalogue_sku,
    _seed_listing_format_configs,
    list_styles_summary,
    list_styles,
    get_styles_template,
    bulk_upload_preview,
    bulk_upload_styles,
    get_style,
    create_style,
    update_style,
    delete_style,
    get_style_lifecycle,
    add_style_to_online_pipeline,
    remove_style_from_online_pipeline,
    list_styles_not_in_pipeline,
    upsert_style_lifecycle,
    patch_style_online_status,
    list_online_styles,
    get_style_catalogue_codes,
    list_color_master,
    create_color,
    update_color,
    list_listing_format_configs,
    get_listing_format_config,
    create_listing_format_config,
    update_listing_format_config,
    get_canonical_fields,
    catalogue_export,
    catalogue_export_preview,
    costing_preview,
    FOOTWEAR_GST_CONFIG,
    DEFAULT_COLOR_MASTER,
    STYLE_CODE_PREFIX,
    STYLE_CODE_PAD,
    STYLE_CODE_RE,
    CANONICAL_FIELDS,
    EXPORT_SOURCE_TYPES,
    DEFAULT_LISTING_FORMAT_CONFIGS,
    ExportColumn,
    ExportTemplate,
    ListingFormatConfigIn,
    ListingFormatConfigUpdate,
    CatalogueExportRequest,
)
from routes.po_ean import (
    po_ean_router,
    _seed_po_ean_format_configs,
)

mongo_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
db_name = os.environ.get("DB_NAME", "ssk_footwear_erp")
try:
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]
except Exception as _init_err:
    logger.warning(f"Initial MongoDB client initialization deferred: {_init_err}")
    client = None
    db = None


async def on_startup():
    """Decoupled, replica-safe startup initialization (DB-002, DB-004, DEPLOY-004)."""
    default_secrets_manager.validate_all_secrets(get_environment())
    validate_jwt_secret()

    global get_current_user, client, db
    if client is None or db is None:
        try:
            m_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
            d_name = os.environ.get("DB_NAME", "ssk_footwear_erp")
            client = AsyncIOMotorClient(m_url)
            db = client[d_name]
        except Exception as init_err:
            logger.error(f"Failed to initialize AsyncIOMotorClient in startup: {init_err}")

    if db is not None:
        get_current_user = await get_current_user_factory(db)
        await _ensure_startup_indexes(db)
        await seed_admin(db)

        # Lightweight database connectivity check
        try:
            await db.command("ping")
            logger.info("MongoDB connectivity ping successful.")
        except Exception as ping_err:
            logger.error(f"MongoDB ping failed on boot: {ping_err}")

        # Run versioned schema migrations via distributed lock (DB-002, DB-004)
        if os.environ.get("RUN_MIGRATIONS_ON_STARTUP", "true").lower() in ("true", "1", "yes"):
            try:
                from db.migrations.runner import run_mongo_migrations
                mig_res = await run_mongo_migrations(db)
                logger.info(f"MongoDB schema migration check: {mig_res.get('status')}")
            except Exception as mig_err:
                logger.warning(f"Startup migration runner execution notice: {mig_err}")

        # Load custom company profile if present
        try:
            profile = await db.settings.find_one({"_id": "company_profile"})
            if profile:
                from pdf_docs import update_company_profile
                update_company_profile(profile)
                logger.info("Loaded custom company profile from DB.")
        except Exception as e:
            logger.warning(f"Could not load company profile from DB: {e}")

        from services.outbox_processor import start_outbox_processor
        start_outbox_processor(db)


async def on_shutdown():
    """Graceful shutdown handler for database and connection pools."""
    global client
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Modern FastAPI unified startup/shutdown lifecycle handler (P1-010, P1-011)."""
    await on_startup()
    awake_task = asyncio.create_task(keep_awake_job())
    logger.info("Lifespan startup sequence complete.")

    yield

    awake_task.cancel()
    await on_shutdown()
    logger.info("Lifespan shutdown sequence complete.")


app = FastAPI(title="SSK Footcare ERP", lifespan=lifespan)

# Configure CORS dynamically with strict allow-list validation (P1-009)
_frontend_url_env = os.getenv("FRONTEND_URL", "").strip()
_cors_origins_env = os.getenv("CORS_ORIGINS", "").strip()
_raw_origins = [
    "http://localhost:3000",
    "https://localhost:3000",
    "http://localhost:5173",
    "https://ssk-footcare-manufacturing-erp.vercel.app",
]
if _frontend_url_env:
    _raw_origins.extend([o.strip() for o in _frontend_url_env.split(",") if o.strip()])
if _cors_origins_env:
    _raw_origins.extend([o.strip() for o in _cors_origins_env.split(",") if o.strip()])

_clean_origins = []
for orig in set(_raw_origins):
    orig = orig.strip()
    if not orig:
        continue
    if orig == "*":
        logger.warning("[CORS] Wildcard '*' rejected for security reasons with credentials enabled.")
        continue
    if re.match(r"^https?://[a-zA-Z0-9.\-]+(:[0-9]+)?$", orig):
        _clean_origins.append(orig)
    else:
        logger.warning(f"[CORS] Ignored invalid origin: '{orig}'")

_default_cors_regex = r"^https:\/\/(?:[a-zA-Z0-9_-]+\.)*(?:ssk-footcare-manufacturing-erp|footwear-manufacturing(?:-[a-zA-Z0-9_-]+)?-ssk-footcare)\.vercel\.app$"
if os.getenv("APP_ENV", "development").lower() != "production":
    _default_cors_regex = r"^(?:https:\/\/(?:[a-zA-Z0-9_-]+\.)*(?:ssk-footcare-manufacturing-erp|footwear-manufacturing(?:-[a-zA-Z0-9_-]+)?-ssk-footcare)\.vercel\.app|http:\/\/(?:192\.168\.[0-9.]+|10\.[0-9.]+|172\.(?:1[6-9]|2[0-9]|3[01])\.[0-9.]+|127\.0\.0\.1)(?::[0-9]+)?)$"
_cors_regex = os.getenv("CORS_ORIGIN_REGEX", "").strip() or _default_cors_regex

_ALLOWED_CORS_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
_ALLOWED_CORS_HEADERS = [
    "Authorization",
    "Content-Type",
    "Accept",
    "Origin",
    "X-Requested-With",
    "Range",
    "x-client-info",
    "apikey",
    "x-test-rate-limit-client-ip",
    "x-test-rate-limit-window",
    "If-Match",
    "If-None-Match",
    "If-Modified-Since",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_clean_origins,
    allow_origin_regex=_cors_regex,
    allow_credentials=True,
    allow_methods=_ALLOWED_CORS_METHODS,
    allow_headers=_ALLOWED_CORS_HEADERS,
    expose_headers=["Content-Range", "X-Total-Count", "Content-Disposition", "access-control-allow-origin"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains; preload")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Unhandled error on {request.method} {request.url.path}: {exc}")
    headers = {}
    origin = request.headers.get("origin")
    if origin and (
        origin in _clean_origins
        or (_cors_regex and re.match(_cors_regex, origin))
    ):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {str(exc)}"},
        headers=headers,
    )


api = APIRouter(prefix="/api")

# ---------- Object Storage / Local Uploads ----------
os.makedirs("uploads", exist_ok=True)
# Mounted BOTH paths so:
#   • /api/uploads/... — reachable through the K8s ingress (which sends /api → :8001)
#   • /uploads/...     — kept for local dev / direct-hit and for the resolver helper
app.mount("/api/uploads", StaticFiles(directory="uploads"), name="api_uploads")
app.mount("/uploads",     StaticFiles(directory="uploads"), name="uploads")

S3_BUCKET = os.environ.get("S3_BUCKET", "")
S3_REGION = os.environ.get("S3_REGION", "us-east-1")
S3_ENDPOINT = os.environ.get("S3_ENDPOINT_URL", "")
if S3_BUCKET:
    s3_client = boto3.client(
        "s3",
        region_name=S3_REGION,
        endpoint_url=S3_ENDPOINT if S3_ENDPOINT else None,
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", ""),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    )
else:
    # SEC-014: Fail production startup if durable object storage is not configured
    if os.environ.get("ENVIRONMENT", "").strip().lower() in ("production", "prod"):
        if not is_imagekit_configured():
            raise RuntimeError("SEC-014: Production environment detected, but durable S3_BUCKET or IMAGEKIT is not configured. Server startup aborted.")
    s3_client = None


def is_ephemeral_environment() -> bool:
    """Return True if running in a serverless/container environment where local disk is wiped on restart."""
    return bool(
        os.environ.get("VERCEL")
        or os.environ.get("RENDER")
        or os.environ.get("ENVIRONMENT", "").strip().lower() in ("production", "prod")
    )



@api.post("/upload/image", dependencies=[Depends(upload_rate_limiter)])
async def upload_image(file: UploadFile = File(...), request: Request = None):
    u = await get_current_user(request)
    if not u:
        raise HTTPException(401, "Authentication required to upload images")

    # Centralized upload validation & MIME magic byte anti-spoofing (P1-019)
    content, safe_name = await validate_uploaded_file(
        file=file,
        allowed_extensions={"jpg", "jpeg", "png", "webp"},
        max_bytes=MAX_IMAGE_UPLOAD_BYTES,
        category_label="image",
    )

    # Enforce durable storage policy for production (P1-008, P1-018)
    active_storage = "imagekit" if is_imagekit_configured() else ("s3" if s3_client else "local")
    enforce_durable_storage_policy(active_storage)

    # ── Verify it's really an image (spoofed extension → PIL will raise) & pixel-bomb protection (F-030, CODE-004)
    from PIL import Image, ImageOps, UnidentifiedImageError
    # Prevent decompression bombs: limit max pixels to configured threshold
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        img = Image.open(BytesIO(content))
        img.verify()   # header check; must reopen for real decode
        img = Image.open(BytesIO(content))
    except (Image.DecompressionBombError, Exception) as e:
        if "DecompressionBomb" in type(e).__name__ or "decompression bomb" in str(e).lower():
            raise HTTPException(400, "Image pixel dimension exceeds maximum limit (decompression bomb protection)")
        if isinstance(e, UnidentifiedImageError):
            raise HTTPException(400, f"File is not a valid image: {e}")
        raise HTTPException(400, f"Image processing error: {e}")

    orig_w, orig_h = img.size
    if orig_w * orig_h > MAX_IMAGE_PIXELS:
        raise HTTPException(400, f"Image pixel dimensions exceed maximum allowed limit ({MAX_IMAGE_PIXELS // 1_000_000}MP)")

    # ── Auto-orient by EXIF (phone photos often carry rotation flag)
    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass   # non-fatal if EXIF missing / corrupt

    # ── Convert to RGB (JPEG can't hold alpha) — flatten PNGs / RGBA over white
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[-1] if rgba.mode == "RGBA" else None)
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")

    orig_w, orig_h = img.size

    def _thumb(source_img, max_dim: int):
        """Return a copy of source_img scaled so that max(w,h) == max_dim.
        Never upscales — if the source is already smaller, returns a copy as-is."""
        w, h = source_img.size
        if max(w, h) <= max_dim:
            return source_img.copy()
        # Image.thumbnail scales in-place preserving aspect ratio
        c = source_img.copy()
        c.thumbnail((max_dim, max_dim), Image.LANCZOS)
        return c

    variants = [
        ("original.jpg",  _thumb(img, 1600), 85),
        ("display.jpg",   _thumb(img, 600),  82),
        ("thumb.jpg",     _thumb(img, 150),  80),
    ]

    # Encode all three to JPEG (strips EXIF/metadata by default because we
    # don't pass an `exif=` parameter). optimize=True shaves a few % off.
    encoded: Dict[str, bytes] = {}
    for name, variant_img, quality in variants:
        buf = BytesIO()
        variant_img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        encoded[name] = buf.getvalue()

    key = uuid.uuid4().hex

    if is_imagekit_configured():
        try:
            ik_res = await upload_to_imagekit_async(
                file_data=encoded["original.jpg"],
                file_name=f"{key}.jpg",
                folder="/ssk-erp/images",
                tags=["ssk-erp", "images"],
                use_unique_file_name=True,
            )

            # Record metadata for lifecycle and orphan management
            if db is not None and hasattr(db, "image_uploads"):
                try:
                    await db.image_uploads.insert_one({
                        "_id": key,
                        "key": key,
                        "storage": "imagekit",
                        "imagekit_file_id": ik_res.get("fileId"),
                        "uploader": u.get("email"),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "width": ik_res.get("width") or orig_w,
                        "height": ik_res.get("height") or orig_h,
                        "url": ik_res.get("url"),
                        "status": "active"
                    })
                except Exception:
                    pass

            return {
                "key":           key,
                "file_id":       ik_res.get("fileId"),
                "url":           ik_res.get("url"),
                "original_url":  ik_res.get("original_url") or ik_res.get("url"),
                "display_url":   ik_res.get("display_url") or ik_res.get("url"),
                "thumbnail_url": ik_res.get("thumbnail_url") or ik_res.get("thumbnailUrl") or ik_res.get("url"),
                "width":         ik_res.get("width") or orig_w,
                "height":        ik_res.get("height") or orig_h,
                "storage":       "imagekit",
            }
        except Exception as e:
            logger.warning(f"ImageKit image upload failed ({e}); falling through to cloud/local storage")
            if is_ephemeral_environment() and not s3_client:
                raise HTTPException(
                    502,
                    f"ImageKit upload failed: {e}. "
                    "Local file fallback is disabled in serverless/cloud environments to prevent data loss."
                )

    if s3_client:
        uploaded_keys = []
        try:
            for name, data in encoded.items():
                s3_key = f"images/{key}/{name}"
                s3_client.put_object(
                    Bucket=S3_BUCKET,
                    Key=s3_key,
                    Body=data,
                    ContentType="image/jpeg",
                )
                uploaded_keys.append(s3_key)
        except Exception as e:
            # Partial cleanup on failure (F-030)
            for s3_k in uploaded_keys:
                try:
                    s3_client.delete_object(Bucket=S3_BUCKET, Key=s3_k)
                except Exception:
                    pass
            raise HTTPException(500, f"Failed to persist image to cloud storage: {e}")

        # Record metadata for lifecycle and orphan management
        if db is not None and hasattr(db, "image_uploads"):
            try:
                await db.image_uploads.insert_one({
                    "_id": key,
                    "key": key,
                    "storage": "s3",
                    "uploader": u.get("email"),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "width": orig_w,
                    "height": orig_h,
                    "status": "active"
                })
            except Exception:
                pass

        def _s3_url(name: str) -> str:
            if S3_ENDPOINT:
                return f"{S3_ENDPOINT.rstrip('/')}/{S3_BUCKET}/images/{key}/{name}"
            return f"https://{S3_BUCKET}.s3.{S3_REGION}.amazonaws.com/images/{key}/{name}"

        return {
            "key":           key,
            "url":           _s3_url("original.jpg"),   # kept for back-compat
            "original_url":  _s3_url("original.jpg"),
            "display_url":   _s3_url("display.jpg"),
            "thumbnail_url": _s3_url("thumb.jpg"),
            "width":         orig_w,
            "height":        orig_h,
        }

    if is_ephemeral_environment():
        raise HTTPException(
            503,
            "Cloud image storage (ImageKit) is not configured on this server. "
            "Please configure IMAGEKIT_PUBLIC_KEY, IMAGEKIT_PRIVATE_KEY, and IMAGEKIT_URL_ENDPOINT in your environment settings. "
            "Local file fallback is disabled in serverless/cloud environments to prevent data loss."
        )

    # ── Local storage: images/{uuid}/original.jpg etc.
    folder = os.path.join("uploads", "images", key)
    os.makedirs(folder, exist_ok=True)
    written_files = []
    try:
        for name, data in encoded.items():
            fpath = os.path.join(folder, name)
            with open(fpath, "wb") as f:
                f.write(data)
            written_files.append(fpath)
    except Exception as e:
        # Partial cleanup on failure (F-030)
        for fp in written_files:
            try:
                if os.path.exists(fp):
                    os.remove(fp)
            except Exception:
                pass
        try:
            if os.path.exists(folder):
                os.rmdir(folder)
        except Exception:
            pass
        raise HTTPException(500, f"Failed to persist image locally: {e}")

    # Record metadata for lifecycle and orphan management
    if db is not None and hasattr(db, "image_uploads"):
        try:
            await db.image_uploads.insert_one({
                "_id": key,
                "key": key,
                "storage": "local",
                "uploader": u.get("email"),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "width": orig_w,
                "height": orig_h,
                "status": "active"
            })
        except Exception:
            pass

    # Persist RELATIVE URLs (no scheme, no host) so the same upload keeps
    # working when the preview hostname rotates — the browser resolves them
    # against whatever origin it's currently viewing the app under. This
    # was the root cause of the "image never appears" bug filed earlier.
    prefix = f"/api/uploads/images/{key}"
    return {
        "key":           key,
        "url":           f"{prefix}/original.jpg",   # kept for back-compat
        "original_url":  f"{prefix}/original.jpg",
        "display_url":   f"{prefix}/display.jpg",
        "thumbnail_url": f"{prefix}/thumb.jpg",
        "width":         orig_w,
        "height":        orig_h,
    }


@api.post("/upload/file", dependencies=[Depends(upload_rate_limiter)])
async def upload_file(
    file: UploadFile = File(...),
    folder: str = Query("/ssk-erp/documents"),
    request: Request = None,
):
    """
    General file/document uploader for PLM specs, CAD/DXF patterns, PDFs, and assets.
    Persists to ImageKit (Upload File V2 API) or local filesystem fallback.
    """
    u = await get_current_user(request)
    require_roles("admin", "manager", "staff")(u)

    MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MB
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, "File too large. Maximum allowed size is 25 MB.")

    file_name = file.filename or "file.bin"
    key = uuid.uuid4().hex

    if is_imagekit_configured():
        try:
            ik_res = await upload_to_imagekit_async(
                file_data=content,
                file_name=file_name,
                folder=folder or "/ssk-erp/documents",
                tags=["ssk-erp", "document"],
                use_unique_file_name=True,
            )
            if db is not None and hasattr(db, "image_uploads"):
                try:
                    await db.image_uploads.insert_one({
                        "_id": key,
                        "key": key,
                        "file_name": file_name,
                        "storage": "imagekit",
                        "imagekit_file_id": ik_res.get("fileId"),
                        "uploader": u.get("email"),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "url": ik_res.get("url"),
                        "size": ik_res.get("size") or len(content),
                        "status": "active",
                    })
                except Exception:
                    pass

            return {
                "ok": True,
                "key": key,
                "file_id": ik_res.get("fileId"),
                "file_name": ik_res.get("name") or file_name,
                "url": ik_res.get("url"),
                "thumbnail_url": ik_res.get("thumbnail_url") or ik_res.get("thumbnailUrl") or ik_res.get("url"),
                "file_type": ik_res.get("fileType", "document"),
                "size": ik_res.get("size") or len(content),
                "storage": "imagekit",
            }
        except Exception as e:
            logger.warning(f"ImageKit file upload failed ({e}); falling through to local storage")
            if is_ephemeral_environment():
                raise HTTPException(
                    502,
                    f"ImageKit file upload failed: {e}. "
                    "Local file fallback is disabled in serverless/cloud environments to prevent data loss."
                )
    elif is_ephemeral_environment():
        raise HTTPException(
            503,
            "Cloud file storage (ImageKit) is not configured on this server. "
            "Please configure IMAGEKIT_PUBLIC_KEY, IMAGEKIT_PRIVATE_KEY, and IMAGEKIT_URL_ENDPOINT in your environment settings."
        )

    # Local storage fallback
    doc_folder = os.path.join("uploads", "documents", key)
    os.makedirs(doc_folder, exist_ok=True)
    fpath = os.path.join(doc_folder, file_name)
    with open(fpath, "wb") as f:
        f.write(content)

    url = f"/api/uploads/documents/{key}/{file_name}"
    if db is not None and hasattr(db, "image_uploads"):
        try:
            await db.image_uploads.insert_one({
                "_id": key,
                "key": key,
                "file_name": file_name,
                "storage": "local",
                "uploader": u.get("email"),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "url": url,
                "size": len(content),
                "status": "active",
            })
        except Exception:
            pass

    return {
        "ok": True,
        "key": key,
        "file_id": key,
        "file_name": file_name,
        "url": url,
        "thumbnail_url": url,
        "file_type": "document",
        "size": len(content),
        "storage": "local",
    }


@api.get("/upload/storage-status")
async def get_storage_status(request: Request = None):
    """Diagnostic endpoint to verify storage backend configuration."""
    ik_configured = is_imagekit_configured()
    s3_configured = bool(s3_client)
    cfg = get_imagekit_config()
    return {
        "storage_provider": "imagekit" if ik_configured else ("s3" if s3_configured else "local"),
        "imagekit": {
            "configured": ik_configured,
            "url_endpoint": cfg.get("url_endpoint") or None,
            "public_key_present": bool(cfg.get("public_key")),
            "private_key_present": bool(cfg.get("private_key")),
        },
        "s3": {
            "configured": s3_configured,
        },
        "ephemeral_host": is_ephemeral_environment(),
    }


@api.post("/upload/imagekit-auth")
async def get_imagekit_auth_endpoint(payload: Dict[str, Any], request: Request = None):
    """
    Generate JSON Web Token (JWT) for secure client-side file upload adhering
    strictly to the ImageKit Upload File V2 API specification.
    """
    u = await get_current_user(request)
    require_roles("admin", "manager", "staff")(u)

    if not is_imagekit_configured():
        raise HTTPException(503, "ImageKit is not configured on this server.")

    try:
        return generate_v2_auth_token(
            upload_payload=payload.get("uploadPayload", {}),
            expire_seconds=payload.get("expire", 3600),
            public_key=payload.get("publicKey"),
        )
    except Exception as e:
        raise HTTPException(400, f"Failed to generate ImageKit token: {e}")


@api.delete("/upload/image/{key}")
async def delete_uploaded_image(key: str, request: Request = None):
    """Delete an uploaded image and its variants from ImageKit, S3, or local storage (F-030)."""
    u = await get_current_user(request)
    require_roles("admin", "manager")(u)

    deleted_variants = 0
    doc = None
    if db is not None and hasattr(db, "image_uploads"):
        try:
            doc = await db.image_uploads.find_one({"key": key})
        except Exception:
            pass

    if doc and doc.get("storage") == "imagekit" and doc.get("imagekit_file_id"):
        await delete_from_imagekit_async(doc["imagekit_file_id"])
        deleted_variants = 1
    elif s3_client:
        for name in ("original.jpg", "display.jpg", "thumb.jpg"):
            try:
                s3_client.delete_object(Bucket=S3_BUCKET, Key=f"images/{key}/{name}")
                deleted_variants += 1
            except Exception:
                pass
    else:
        folder = os.path.join("uploads", "images", key)
        if os.path.exists(folder):
            for name in os.listdir(folder):
                try:
                    os.remove(os.path.join(folder, name))
                    deleted_variants += 1
                except Exception:
                    pass
            try:
                os.rmdir(folder)
            except Exception:
                pass

    if db is not None and hasattr(db, "image_uploads"):
        try:
            await db.image_uploads.update_one(
                {"key": key},
                {"$set": {"status": "deleted", "deleted_at": datetime.now(timezone.utc).isoformat()}}
            )
        except Exception:
            pass

    return {"ok": True, "key": key, "deleted_variants": deleted_variants}



def resolve_local_upload_path(url: str) -> Optional[str]:
    """If `url` is a URL previously returned by /api/upload/image AND points
    to this server's local `/uploads/...` tree, return the filesystem path.
    Otherwise (S3 URL, external URL, garbage, empty) return None.

    Used by PDF generators to read local images directly instead of making
    an HTTP round-trip back to themselves (which deadlocks under a single-
    worker uvicorn and doubles latency even when it doesn't).
    """
    if not url or not isinstance(url, str):
        return None
    # Accept BOTH the ingress-friendly "/api/uploads/..." (post-Iteration-21)
    # AND the legacy "/uploads/..." form (older uploads before the ingress
    # fix) — try the newer marker first because it's a longer substring.
    for marker in ("/api/uploads/", "/uploads/"):
        idx = url.find(marker)
        if idx >= 0:
            rel = url[idx + len(marker):].split("?", 1)[0].split("#", 1)[0]
            import urllib.parse
            rel = urllib.parse.unquote(rel)
            break
    else:
        return None
    if not rel:
        return None
    # Prevent path-traversal — reject any "../" segment or absolute path
    if ".." in rel.split("/") or rel.startswith("/"):
        return None
    fs_path = os.path.join("uploads", rel)
    return fs_path if os.path.isfile(fs_path) else None


def normalize_image_url(raw: str) -> str:
    """Rewrite common share-link formats (Dropbox / OneDrive / Google Drive)
    to direct-download URLs that a browser <img> tag or PDF renderer can pull
    without an HTML redirect.

    Frontend does the same transform on paste; we mirror it server-side so
    Excel bulk imports (which never touch the paste-handler) work too.
    Returns the input unchanged if no rule matches.
    """
    import base64 as _b64
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    if not raw or not isinstance(raw, str):
        return raw
    val = raw.strip()
    if not val:
        return val
    try:
        parts = urlsplit(val)
    except Exception:
        return val
    host = (parts.hostname or "").lower()

    # ---- DROPBOX ----------------------------------------------------------
    if host.endswith("dropbox.com") and host != "dl.dropboxusercontent.com":
        qs = [(k, v) for (k, v) in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "dl"]
        return urlunsplit((parts.scheme, "dl.dropboxusercontent.com", parts.path, urlencode(qs), ""))

    # ---- ONEDRIVE / SHAREPOINT --------------------------------------------
    if "api.onedrive.com/v1.0/shares/u!" in val:
        import re as _re, base64 as _b64
        m = _re.search(r"/shares/u!([^/]+)", val)
        if m:
            b64_str = m.group(1)
            padding = "=" * (-len(b64_str) % 4)
            try:
                decoded = _b64.b64decode(b64_str.replace("_", "/").replace("-", "+") + padding).decode("utf-8")
                if decoded.startswith("http"):
                    val = decoded
                    parts = urlsplit(val)
                    host = (parts.hostname or "").lower()
            except Exception:
                pass

    if host == "1drv.ms" or host.endswith("onedrive.live.com") or host.endswith("sharepoint.com"):
        if "onedrive.live.com" in host:
            if "/embed" in parts.path:
                return urlunsplit((parts.scheme, parts.netloc, parts.path.replace("/embed", "/download"), parts.query, ""))
            qs_dict = dict(parse_qsl(parts.query))
            if "resid" in qs_dict:
                return f"https://onedrive.live.com/download?{parts.query}"
        if host.endswith("sharepoint.com"):
            qs_dict = dict(parse_qsl(parts.query))
            if "download" not in qs_dict:
                qs_dict["download"] = "1"
                return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs_dict), ""))
        return val

    # ---- GOOGLE DRIVE -----------------------------------------------------
    if host.endswith("drive.google.com"):
        import re as _re
        m = _re.search(r"/file/d/([^/]+)", parts.path or "")
        gid = m.group(1) if m else dict(parse_qsl(parts.query)).get("id")
        if gid:
            return f"https://drive.google.com/uc?export=view&id={gid}"

    return val


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ssk")

# ---------- AUTH + LOGIN RATE LIMITING ----------
# Rate-limit state and all auth/user endpoints have been extracted to
# routes/auth.py and are imported at the top of this file.
# The names below are re-exported from routes.auth for backward-compat:
#   _login_failures, redis_client, check_rate_limit, record_login_failure,
#   clear_login_failures, login, logout, refresh_token_route, me,
#   forgot_password, reset_password, list_users, create_user, update_user,
#   delete_user, ForgotPasswordInput, ResetPasswordInput


async def _default_get_current_user(request: Request):
    global get_current_user
    fn = await get_current_user_factory(db)
    get_current_user = fn
    return await fn(request)

get_current_user = _default_get_current_user


# ---------- Keep Awake Job ----------
async def keep_awake_job():
    interval = 14 * 60
    while True:
        await asyncio.sleep(interval)
        api_url = os.getenv("RENDER_EXTERNAL_URL", "http://localhost:8000")
        try:
            async with httpx.AsyncClient() as client:
                res = await client.get(f"{api_url}/docs")
                log.info(f"Self-ping status: {res.status_code}")
        except Exception as e:
            log.error(f"Error during self-ping: {e}")

# ---------- Helpers ----------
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
    # Recursively stringify any ObjectId values
    for key, value in doc.items():
        if isinstance(value, ObjectId):
            doc[key] = str(value)
        elif isinstance(value, dict):
            doc[key] = stringify(value)
        elif isinstance(value, list):
            doc[key] = [stringify(item) if isinstance(item, dict) else (str(item) if isinstance(item, ObjectId) else item) for item in value]
    return doc


async def log_activity(action: str, category: str, details: str, email: str):
    try:
        await db.audit_logs.insert_one({
            "action": action,
            "category": category,
            "details": details,
            "by": email,
            "created_at": now_iso()
        })
    except Exception as e:
        log.warning(f"Failed to write audit log: {e}")


# ---------- System-generated style codes + catalogue SKU builder ----------
# Every NEW style gets an immutable, system-generated code of the form SSK_XXXXX
# via an atomic counter increment on the `counters` collection. This code becomes
# the naming convention used everywhere, including as the base for catalogue SKUs
# handed to marketplaces (Myntra, Ajio, Flipkart, Nykaa, Website).
# (STYLE_CODE_PREFIX, _next_style_code, build_catalogue_sku, DEFAULT_COLOR_MASTER,
#  _seed_color_master, resolve_color_code imported from routes.styles)


# ---------- Pydantic models ----------
Role = Literal["admin", "manager", "production", "sales", "operator"]
# Pydantic models extracted to backend/models package.
# (All models are imported via 'from models import *' at top of file)


# ----- Marketplace SKU Resolver -----
Marketplace = Literal["myntra", "ajio", "flipkart", "nykaa", "amazon", "website", "unicommerce"]


class ParserTemplateIn(BaseModel):
    marketplace: Marketplace
    template:    str  # human-readable description, e.g. "STYLE-COLOR-SIZE"
    pattern:     str  # regex with named groups (?P<style>...)(?P<color>...)(?P<size>...)
    separator:   Optional[str] = None
    active:      bool = True
    example:     Optional[str] = None


class StyleColorMappingIn(BaseModel):
    marketplace:            Marketplace
    marketplace_style_code: str
    marketplace_color_code: str
    erp_style_code:         str
    erp_color_code:         str
    active:                 bool = True


class SkuResolveIn(BaseModel):
    marketplace: Marketplace
    sku:         str


class UnresolvedMapIn(BaseModel):
    queue_id:               Optional[str] = None
    marketplace:            Marketplace
    marketplace_style_code: str
    marketplace_color_code: str
    erp_style_code:         str
    erp_color_code:         str


# Sensible factory defaults (in hours)
DEFAULT_STAGE_HOURS = {
    "procurement": 24, "cutting": 24, "folding": 8, "attachment": 8,
    "stitching": 48, "lasting": 24, "sole_pasting": 12, "finishing": 12,
    "qc_pack": 12, "dispatched": 0,
}


# get_current_user is bound above and refreshed on startup


async def _get_stage_durations() -> Dict[str, float]:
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


def _overdue_hours(deadline_iso: str | None) -> float:
    if not deadline_iso:
        return 0.0
    try:
        s = deadline_iso.replace("Z", "+00:00") if deadline_iso.endswith("Z") else deadline_iso
        dl = datetime.fromisoformat(s)
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        diff = (datetime.now(timezone.utc) - dl).total_seconds() / 3600
        return round(diff, 1)
    except Exception:
        return 0.0



# ---------- AUTH ----------
# (login, logout, refresh, me, forgot-password, reset-password, users
#  extracted to routes/auth.py and mounted via auth_router)

# ---------- STYLES ----------
# (All style master, BOM, costing, lifecycle, color master, and catalogue export
#  endpoints extracted to routes/styles.py and mounted via styles_router)


# In-memory dashboard stats cache (CODE-004: configured via DASHBOARD_STATS_CACHE_TTL)
_dashboard_stats_cache = {"data": None, "expires_at": 0.0}


def invalidate_dashboard_stats_cache():
    """Invalidate in-memory dashboard stats cache."""
    _dashboard_stats_cache["data"] = None
    _dashboard_stats_cache["expires_at"] = 0.0


async def _fetch_bounded_collection(
    collection,
    query: Optional[dict] = None,
    projection: Optional[dict] = None,
    limit: int = DASHBOARD_MAX_DOCS_LIMIT,
) -> list:
    """Fetch documents with strict projection, bounded limits, and mock-safe execution.

    Addresses DB-005 & PERF-003:
    - Avoids loading entire unprojected documents into Python heap via field projections.
    - Prevents unbounded memory usage by enforcing limit and date filters.
    - Maintains 100% compatibility with Motor cursors and unit test mocks.
    """
    if collection is None:
        return []
    q = query or {}
    try:
        kwargs = {}
        if projection:
            kwargs["projection"] = projection
        cursor = collection.find(q, **kwargs)
        if hasattr(cursor, "to_list") and callable(cursor.to_list):
            return await cursor.to_list(limit)
        elif hasattr(cursor, "__aiter__"):
            docs = []
            count = 0
            async for doc in cursor:
                docs.append(doc)
                count += 1
                if limit and count >= limit:
                    break
            return docs
        elif inspect.isawaitable(cursor):
            res = await cursor
            return res[:limit] if isinstance(res, list) else res
        return list(cursor)[:limit] if isinstance(cursor, (list, tuple)) else []
    except Exception as e:
        log.warning(f"DB-005: Bounded query warning on collection '{getattr(collection, 'name', 'unknown')}': {e}")
        return []


async def _compute_dashboard_stats_live(start_date: Optional[str] = None, end_date: Optional[str] = None) -> dict:
    """Compute real-time operational and financial dashboard KPIs.

    Business Logic Context (DOC-001):
    1. WIP (Work-in-Progress): Sum of all pairs currently in cutting, closing, bottom,
       finishing, or packing stages (i.e. not yet marked 'dispatched').
    2. B2B vs Online Disaggregation: Production jobs and orders are split by `source_type`
       to provide dedicated visibility into wholesale manufacturing vs eCommerce channels.
    3. Authoritative Physical Stock (F-032): Physical FG stock is calculated strictly from
       the `fg_inventory` physical count (`ready_stock` / `quantity`), while commitments are
       tracked in `reserved_fg_stock`.
    4. Revenue Recognition (F-031):
       - Recognized Revenue: Non-voided issued invoices form the single authoritative source
         of realized B2B revenue (`grand_total`).
       - Pipeline Revenue: For jobs not yet invoiced, approved non-cancelled PO totals serve
         as the forward-looking B2B pipeline.
       - Online Revenue: Sum of net order amounts for non-cancelled/rejected eCommerce jobs.
    5. Scalability & Memory Bounds (DB-005, PERF-003):
       - Uses field projections and cursor-bounded streaming instead of raw unindexed .to_list().
    """
    total_pos = await db.pos.count_documents({})
    pending_pos = await db.pos.count_documents({"status": "pending"})

    # Bounded query for production jobs with projection (DB-005, PERF-003)
    job_query = {}
    if start_date or end_date:
        date_q = {}
        if start_date:
            date_q["$gte"] = start_date
        if end_date:
            date_q["$lte"] = end_date
        job_query["created_at"] = date_q

    jobs = await _fetch_bounded_collection(
        db.production_jobs,
        query=job_query,
        projection={"quantity": 1, "stage": 1, "source_type": 1, "status": 1, "amount": 1, "created_at": 1, "id": 1, "_id": 1},
        limit=DASHBOARD_MAX_DOCS_LIMIT,
    )

    # B2B vs Online WIP / dispatched pairs
    b2b_jobs = [j for j in jobs if j.get("source_type") != "online_channel"]
    online_jobs = [j for j in jobs if j.get("source_type") == "online_channel"]

    b2b_wip = sum(j.get("quantity", 0) for j in b2b_jobs if j.get("stage") != "dispatched")
    b2b_dispatched = sum(j.get("quantity", 0) for j in b2b_jobs if j.get("stage") == "dispatched")

    online_wip = sum(j.get("quantity", 0) for j in online_jobs if j.get("stage") != "dispatched")
    online_dispatched = sum(j.get("quantity", 0) for j in online_jobs if j.get("stage") == "dispatched")

    pairs_in_wip = b2b_wip + online_wip
    dispatched = b2b_dispatched + online_dispatched

    # F-032: Authoritative physical stock and dispatch ledgers
    physical_fg_stock = 0
    reserved_fg_stock = 0
    if hasattr(db, "fg_inventory") and db.fg_inventory is not None:
        try:
            fg_docs = await _fetch_bounded_collection(
                db.fg_inventory,
                projection={"ready_stock": 1, "quantity": 1, "reserved": 1},
                limit=5000,
            )
            physical_fg_stock = sum(int(doc.get("ready_stock") or doc.get("quantity") or 0) for doc in fg_docs)
            reserved_fg_stock = sum(int(doc.get("reserved") or 0) for doc in fg_docs)
        except Exception as fg_err:
            log.warning(f"CODE-003: Error aggregating fg_inventory ledger: {fg_err}")

    ledger_dispatched_pairs = 0
    if hasattr(db, "dispatch_records") and db.dispatch_records is not None:
        try:
            dr_docs = await _fetch_bounded_collection(
                db.dispatch_records,
                projection={"total_pairs": 1, "total_quantity": 1},
                limit=5000,
            )
            ledger_dispatched_pairs = sum(int(dr.get("total_pairs") or dr.get("total_quantity") or 0) for dr in dr_docs)
        except Exception as dr_err:
            log.warning(f"CODE-003: Error aggregating dispatch_records ledger: {dr_err}")

    total_returns_count = 0
    if hasattr(db, "online_returns_records") and db.online_returns_records is not None:
        try:
            total_returns_count = await db.online_returns_records.count_documents({})
        except Exception as ret_err:
            log.warning(f"CODE-003: Error counting returns records: {ret_err}")

    # Stage counts
    stage_counts = {s: 0 for s in PRODUCTION_STAGES}
    b2b_stage_counts = {s: 0 for s in PRODUCTION_STAGES}
    online_stage_counts = {s: 0 for s in PRODUCTION_STAGES}

    for j in jobs:
        st = j.get("stage")
        qty = j.get("quantity", 0)
        if st in stage_counts:
            stage_counts[st] += qty
        else:
            stage_counts[st] = stage_counts.get(st, 0) + qty
        if j.get("source_type") == "online_channel":
            if st in online_stage_counts:
                online_stage_counts[st] += qty
            else:
                online_stage_counts[st] = online_stage_counts.get(st, 0) + qty
        else:
            if st in b2b_stage_counts:
                b2b_stage_counts[st] += qty
            else:
                b2b_stage_counts[st] = b2b_stage_counts.get(st, 0) + qty

    # F-031: Clean revenue recognition & AR receivable/collected
    invoiced_revenue = 0.0
    ar_collected = 0.0
    ar_receivable = 0.0
    if hasattr(db, "invoices") and db.invoices is not None:
        try:
            inv_docs = await _fetch_bounded_collection(
                db.invoices,
                query={"status": {"$ne": "voided"}},
                projection={"grand_total": 1, "net_amount": 1, "subtotal": 1, "paid_amount": 1, "received_amount": 1, "status": 1},
                limit=5000,
            )
            for inv in inv_docs:
                gt = float(inv.get("grand_total") or inv.get("net_amount") or inv.get("subtotal") or 0.0)
                paid = float(inv.get("received_amount") if inv.get("received_amount") is not None else (inv.get("paid_amount") or 0.0))
                invoiced_revenue += gt
                ar_collected += paid
                ar_receivable += max(0.0, gt - paid)
        except Exception as inv_err:
            log.warning(f"CODE-003: Error aggregating invoiced revenue: {inv_err}")

    # 2. Approved B2B PO revenue (excluding cancelled and rejected POs)
    b2b_po_pipeline = 0.0
    pos = await _fetch_bounded_collection(
        db.pos,
        projection={"status": 1, "grand_total": 1, "id": 1, "po_number": 1, "created_at": 1},
        limit=2000,
    )
    for p in pos:
        p_status = (p.get("status") or "").lower()
        if p_status not in ("cancelled", "rejected"):
            b2b_po_pipeline += float(p.get("grand_total", 0) or 0.0)

    # Use invoiced revenue as recognized B2B revenue when invoices exist, fallback to valid PO pipeline
    b2b_revenue = invoiced_revenue if invoiced_revenue > 0 else b2b_po_pipeline

    # Online revenue excluding cancelled jobs
    online_revenue = sum(
        float(j.get("amount", 0.0) or 0.0)
        for j in online_jobs
        if (j.get("status") or "").lower() not in ("cancelled", "rejected")
    )

    recent_pos = [stringify(p) for p in pos[-5:][::-1]]
    recent_online = [stringify(j) for j in online_jobs[-5:][::-1]]

    # Cash in hand live balance
    cash_docs = []
    if hasattr(db, "cash_ledger") and db.cash_ledger is not None:
        try:
            cash_docs = await _fetch_bounded_collection(
                db.cash_ledger,
                projection={"remaining_balance": 1},
                limit=2000,
            )
        except Exception as cash_err:
            log.warning(f"CODE-003: Error reading cash ledger: {cash_err}")
            cash_docs = []
    total_cash_in_hand = round(sum(float(cd.get("remaining_balance") or 0.0) for cd in cash_docs), 2)

    # Owner financial & operational summary
    total_bank_balance = 0.0
    if hasattr(db, "bank_accounts") and db.bank_accounts is not None:
        try:
            bank_docs = await _fetch_bounded_collection(
                db.bank_accounts,
                query={"active": {"$ne": False}},
                projection={"current_balance": 1, "opening_balance": 1},
                limit=500,
            )
            total_bank_balance = round(sum(float(b.get("current_balance") if b.get("current_balance") is not None else (b.get("opening_balance") or 0.0)) for b in bank_docs), 2)
        except Exception:
            pass

    ap_payable = 0.0
    if hasattr(db, "vendor_purchase_orders") and db.vendor_purchase_orders is not None:
        try:
            vpo_docs = await _fetch_bounded_collection(
                db.vendor_purchase_orders,
                query={"status": {"$nin": ["cancelled", "voided"]}},
                projection={"grand_total": 1, "total_amount": 1, "paid_amount": 1},
                limit=2000,
            )
            for vpo in vpo_docs:
                vtot = float(vpo.get("grand_total") or vpo.get("total_amount") or 0.0)
                vpaid = float(vpo.get("paid_amount") or 0.0)
                ap_payable += max(0.0, vtot - vpaid)
        except Exception:
            pass

    total_expenses = 0.0
    if hasattr(db, "expenses") and db.expenses is not None:
        try:
            exp_docs = await _fetch_bounded_collection(
                db.expenses,
                query={"status": {"$ne": "voided"}},
                projection={"amount": 1},
                limit=5000,
            )
            total_expenses = round(sum(float(e.get("amount") or 0.0) for e in exp_docs), 2)
        except Exception:
            pass

    low_stock_materials = 0
    if hasattr(db, "materials") and db.materials is not None:
        try:
            mat_docs = await _fetch_bounded_collection(
                db.materials,
                projection={"stock_qty": 1, "current_stock": 1, "reorder_level": 1},
                limit=2000,
            )
            for m in mat_docs:
                rl = float(m.get("reorder_level") or 0.0)
                sq = float(m.get("stock_qty") if m.get("stock_qty") is not None else (m.get("current_stock") or 0.0))
                if rl > 0 and sq <= rl:
                    low_stock_materials += 1
        except Exception:
            pass

    active_workers_count = 0
    if hasattr(db, "workers") and db.workers is not None:
        try:
            active_workers_count = await db.workers.count_documents({"active": {"$ne": False}})
        except Exception:
            active_workers_count = 0

    active_staff_count = 0
    if hasattr(db, "staff_employees") and db.staff_employees is not None:
        try:
            active_staff_count = await db.staff_employees.count_documents({"is_active": True})
        except Exception:
            active_staff_count = 0

    return {
        "total_pos": total_pos,
        "pending_pos": pending_pos,
        "pairs_in_wip": pairs_in_wip,
        "dispatched": dispatched,
        "stage_counts": stage_counts,
        "revenue": round(b2b_revenue + online_revenue, 2),
        "materials_count": await db.materials.count_documents({}),
        "styles_count": await db.styles.count_documents({}),
        "total_cash_in_hand": total_cash_in_hand,
        "owner_metrics": {
            "total_cash_in_hand": total_cash_in_hand,
            "total_bank_balance": total_bank_balance,
            "total_liquidity": round(total_cash_in_hand + total_bank_balance, 2),
            "ar_receivable": round(ar_receivable, 2),
            "ar_collected": round(ar_collected, 2),
            "ap_payable": round(ap_payable, 2),
            "net_working_capital": round((total_cash_in_hand + total_bank_balance + ar_receivable) - ap_payable, 2),
            "total_expenses": total_expenses,
            "gross_surplus": round((b2b_revenue + online_revenue) - total_expenses, 2),
            "low_stock_materials": low_stock_materials,
            "active_workers": active_workers_count,
            "active_salaried_staff": active_staff_count,
        },
        
        # Authoritative Ledger Invariants (F-031 & F-032)
        "ledger_invariants": {
            "physical_fg_stock": physical_fg_stock,
            "reserved_fg_stock": reserved_fg_stock,
            "authoritative_dispatched": ledger_dispatched_pairs if ledger_dispatched_pairs > 0 else dispatched,
            "total_returns_units": total_returns_count,
            "invoiced_realized_revenue": round(invoiced_revenue, 2),
            "po_approved_pipeline_revenue": round(b2b_po_pipeline, 2),
        },

        # Detailed split for Management View
        "b2b": {
            "revenue": round(b2b_revenue, 2),
            "wip": b2b_wip,
            "dispatched": b2b_dispatched,
            "stage_counts": b2b_stage_counts,
            "recent_pos": recent_pos,
            "total_pos": total_pos,
            "pending_pos": pending_pos,
        },
        "online": {
            "revenue": round(online_revenue, 2),
            "wip": online_wip,
            "dispatched": online_dispatched,
            "stage_counts": online_stage_counts,
            "recent_orders": recent_online,
            "total_orders": len(online_jobs),
            "total_qty": sum(j.get("quantity", 0) for j in online_jobs),
        }
    }


# ---------- DASHBOARD ----------
@api.get("/dashboard/stats")
async def dashboard_stats(request: Request, force_refresh: bool = False):
    await get_current_user(request)
    now_ts = datetime.now(timezone.utc).timestamp()

    # 1. Check in-memory cache
    if not force_refresh and _dashboard_stats_cache["data"] is not None and now_ts < _dashboard_stats_cache["expires_at"]:
        return _dashboard_stats_cache["data"]

    # 2. Check db.stats_cache collection
    if not force_refresh:
        cached_doc = await db.stats_cache.find_one({"_id": "dashboard_stats"})
        if cached_doc and cached_doc.get("data"):
            updated_ts = cached_doc.get("updated_at_ts", 0.0)
            if now_ts - updated_ts < DASHBOARD_STATS_CACHE_TTL:
                stats = cached_doc["data"]
                _dashboard_stats_cache["data"] = stats
                _dashboard_stats_cache["expires_at"] = updated_ts + DASHBOARD_STATS_CACHE_TTL
                return stats

    # 3. Live computation fallback
    stats = await _compute_dashboard_stats_live()
    _dashboard_stats_cache["data"] = stats
    _dashboard_stats_cache["expires_at"] = now_ts + DASHBOARD_STATS_CACHE_TTL

    # Persist to db.stats_cache
    try:
        await db.stats_cache.update_one(
            {"_id": "dashboard_stats"},
            {
                "$set": {
                    "data": stats,
                    "updated_at": now_iso(),
                    "updated_at_ts": now_ts,
                    "ttl_seconds": DASHBOARD_STATS_CACHE_TTL,
                }
            },
            upsert=True,
        )
    except Exception as e:
        log.warning(f"Failed to update db.stats_cache: {e}")

    return stats


# ---------- SEED DEMO DATA (admin only) ----------
@api.post("/seed/demo")
async def seed_demo(request: Request):
    u = await get_current_user(request); require_roles("admin")(u)
    # only seed if empty
    if await db.materials.count_documents({}) > 0:
        return {"skipped": True, "reason": "Already seeded"}
    demo_materials = [
        ("CNV-001", "Cotton Canvas - Beige", "upper", "sqft", 28.0),
        ("CNV-002", "Cotton Canvas - Wine", "upper", "sqft", 28.0),
        ("LIN-001", "Cotton Lining White", "lining", "sqft", 14.0),
        ("PVC-001", "PVC Sole Brown 8mm", "sole", "pcs", 65.0),
        ("EVA-001", "EVA Cushion 4mm", "sole", "sqft", 22.0),
        ("ADH-001", "Solution Adhesive", "consumable", "gm", 0.35),
        ("ADH-002", "Hardener", "consumable", "gm", 0.45),
        ("THN-001", "Thinner", "consumable", "ml", 0.12),
        ("PRM-001", "Primer EVA", "consumable", "ml", 0.40),
        ("BCK-001", "Metal Buckle", "accessory", "pcs", 8.0),
        ("PKG-001", "Shoe Box - Standard", "packing", "pcs", 12.0),
    ]
    mat_docs = []
    for code, name, cat, unit, rate in demo_materials:
        mat_docs.append({
            "code": code, "name": name, "category": cat, "unit": unit,
            "rate": rate, "notes": "", "created_at": now_iso(), "updated_at": now_iso(),
        })
    await db.materials.insert_many(mat_docs)
    return {"ok": True, "materials_inserted": len(mat_docs)}


# ---------- ROOT & ROUTERS ----------
@app.get("/")
async def root():
    return {
        "message": "Welcome to SSK Footwear ERP API! 🚀",
        "docs": "Visit /docs for the API documentation."
    }

async def _get_auth_user(request: Request):
    global get_current_user
    if get_current_user is not None:
        return await get_current_user(request)
    fn = await get_current_user_factory(db)
    return await fn(request)


@app.get("/api/supabase/sync-failures")
async def get_sync_failures_endpoint(
    request: Request,
    collection: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
):
    """Query logged Supabase sync failures from MongoDB."""
    user = await _get_auth_user(request)
    require_roles("admin")(user)

    if collection and not re.match(r"^[a-zA-Z0-9_\-]+$", collection):
        raise HTTPException(status_code=400, detail="Invalid collection name")

    capped_limit = max(1, min(limit, 500))
    from services.supabase_sync_failure_service import get_supabase_sync_failures
    return await get_supabase_sync_failures(db, collection=collection, limit=capped_limit)


# ── Task Progress & Real-Time ETA Tracking (U-004) ────────────────────────────

_task_progress_store: Dict[str, Dict[str, Any]] = {}


@app.get("/api/tasks/{task_id}/progress")
async def get_task_progress(task_id: str, request: Request):
    """Retrieve real-time processing progress and ETA for background/import tasks (U-004)."""
    prog = _task_progress_store.get(task_id)
    if not prog:
        doc = await db.task_progress.find_one({"task_id": task_id})
        if doc:
            doc.pop("_id", None)
            prog = doc
    if not prog:
        return {
            "task_id": task_id,
            "status": "completed",
            "percent": 100.0,
            "processed": 1,
            "total": 1,
            "eta_seconds": 0,
            "message": "Task complete or not found",
        }
    return prog


@app.post("/api/tasks/{task_id}/progress")
async def update_task_progress(task_id: str, payload: Dict[str, Any], request: Request):
    """Update progress and remaining ETA for long-running batch operations (U-004)."""
    total = int(payload.get("total", 100))
    processed = int(payload.get("processed", 0))
    percent = round((processed / max(1, total)) * 100.0, 1)
    status = payload.get("status", "processing" if percent < 100.0 else "completed")

    elapsed = float(payload.get("elapsed_seconds", 1.0))
    rate = processed / max(0.1, elapsed)
    remaining_items = max(0, total - processed)
    eta_seconds = round(remaining_items / rate) if rate > 0 else 0

    record = {
        "task_id": task_id,
        "status": status,
        "percent": min(100.0, percent),
        "processed": processed,
        "total": total,
        "eta_seconds": eta_seconds,
        "current_item": payload.get("current_item", ""),
        "error": payload.get("error"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _task_progress_store[task_id] = record
    await db.task_progress.update_one({"task_id": task_id}, {"$set": record}, upsert=True)
    return record


# ── Entity Revision History & Revert Controls (U-008) ─────────────────────────

@app.get("/api/revisions/{entity_type}/{entity_id}")
async def get_entity_revisions(entity_type: str, entity_id: str, request: Request):
    """Retrieve revision snapshot history for key entities like Invoices, POs, and Inventory (U-008)."""
    u = await _get_auth_user(request)
    require_roles("admin", "manager", "inventory", "sales", "finance")(u)

    revs = await db.entity_revisions.find(
        {"entity_type": entity_type, "entity_id": str(entity_id)}
    ).sort("created_at", -1).to_list(50)

    formatted_revs = []
    for r in revs:
        item = dict(r)
        item["id"] = str(item.pop("_id", ""))
        formatted_revs.append(item)
    return {"entity_type": entity_type, "entity_id": entity_id, "revisions": formatted_revs}


@app.post("/api/revisions/{entity_type}/{entity_id}/revert")
async def revert_entity_revision(entity_type: str, entity_id: str, payload: Dict[str, Any], request: Request):
    """Reverts an entity back to a chosen previous revision snapshot with full audit trail (P1-014, U-008)."""
    u = await _get_auth_user(request)
    require_roles("admin", "manager")(u)

    revision_id = payload.get("revision_id")
    if not revision_id:
        raise HTTPException(400, "revision_id is required")

    rev = await db.entity_revisions.find_one({"_id": ObjectId(revision_id)})
    if not rev:
        raise HTTPException(404, "Revision snapshot not found")

    snapshot_data = rev.get("snapshot")
    if not snapshot_data or not isinstance(snapshot_data, dict):
        raise HTTPException(400, "Revision has no valid snapshot data")

    # Financial record protection: require admin role and documented approval
    financial_entities = {"invoice", "invoices", "po", "pos", "settlement", "settlements", "banking"}
    if entity_type.lower() in financial_entities:
        if u.get("role") != "admin":
            raise HTTPException(
                403,
                f"Destructive reversion on financial record type '{entity_type}' requires admin privileges. "
                "Manager role is insufficient."
            )
        approval_reason = payload.get("approval_reason") or payload.get("reason")
        if not approval_reason:
            raise HTTPException(
                422,
                f"Financial entity reversion requires an explicit 'approval_reason' documented in the payload."
            )

    collection_map = {
        "invoice": "invoices",
        "invoices": "invoices",
        "po": "pos",
        "pos": "pos",
        "inventory": "fg_inventory",
        "job": "production_jobs",
        "jobs": "production_jobs",
    }
    coll_name = collection_map.get(entity_type, entity_type)
    coll = db[coll_name]
    target_oid = ObjectId(entity_id) if ObjectId.is_valid(entity_id) else entity_id

    current = await coll.find_one({"_id": target_oid})
    if not current:
        raise HTTPException(404, f"Target entity {entity_id} not found in collection {coll_name}")

    now = datetime.now(timezone.utc).isoformat()
    restore_copy = dict(snapshot_data)
    restore_copy.pop("_id", None)
    restore_copy["reverted_at"] = now
    restore_copy["reverted_by"] = u.get("email", "system")

    diff = compute_diff(dict(current), restore_copy)

    # Dry-run preview support (P1-014)
    dry_run = bool(payload.get("dry_run", False))
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "target_revision_id": revision_id,
            "validation_passed": True,
            "diff": diff,
            "current_summary": {k: current.get(k) for k in list(current.keys())[:10] if k != "_id"},
            "restoring_summary": {k: restore_copy.get(k) for k in list(restore_copy.keys())[:10]},
        }

    # Create safety backup snapshot before revert
    safe_curr = dict(current)
    safe_curr.pop("_id", None)
    await db.entity_revisions.insert_one({
        "entity_type": entity_type,
        "entity_id": str(entity_id),
        "snapshot": safe_curr,
        "reason": f"Pre-revert safety snapshot prior to restoring revision {revision_id}",
        "created_by": u.get("email", "system"),
        "created_at": now,
    })

    await coll.update_one({"_id": target_oid}, {"$set": restore_copy})

    # Deep immutable audit log (P1-017)
    await record_audit_event(
        db=db,
        action="REVERT_REVISION",
        category="revisions",
        actor=u.get("email", "system"),
        details=f"Reverted {entity_type} {entity_id} to revision {revision_id}",
        entity_type=entity_type,
        entity_id=str(entity_id),
        before=safe_curr,
        after=restore_copy,
        diff=diff,
        metadata={"revision_id": revision_id, "approval_reason": payload.get("approval_reason")},
    )

    return {"ok": True, "reverted_to_revision": revision_id, "entity_type": entity_type, "entity_id": str(entity_id), "diff": diff}


@app.get("/api/admin/audit-logs", tags=["Admin & Audit"])
async def list_audit_logs(
    request: Request,
    category: Optional[str] = None,
    entity_type: Optional[str] = None,
    actor: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    page: int = 1,
    limit: int = 50,
):
    """Expose queryable, tamper-evident audit logs dashboard API (P1-017)."""
    u = await _get_auth_user(request)
    require_roles("admin", "manager")(u)
    q: Dict[str, Any] = {}
    if category:
        q["category"] = category
    if entity_type:
        q["entity_type"] = entity_type
    if actor:
        q["actor"] = {"$regex": re.escape(actor), "$options": "i"}
    if from_date or to_date:
        ts_q: Dict[str, Any] = {}
        if from_date:
            ts_q["$gte"] = from_date
        if to_date:
            ts_q["$lte"] = to_date
        q["timestamp"] = ts_q

    total = await db.audit_logs.count_documents(q)
    skip = (max(1, page) - 1) * limit
    cursor = db.audit_logs.find(q).sort("created_at", -1).skip(skip).limit(min(100, limit))
    items = await cursor.to_list(100)
    return {
        "items": [stringify(it) for it in items],
        "total": total,
        "page": page,
        "limit": limit,
    }



# ── Warehouse Offline Mode & Sync-on-Reconnect (U-010) ────────────────────────

@app.post("/api/sync/offline-batch")
async def process_offline_batch(payload: Dict[str, Any], request: Request):
    """Sync queued offline operations from warehouse mobile devices upon reconnecting (U-010).
    DB-007: Idempotent operation deduplication via offline_operation_registry.
    """
    u = await _get_auth_user(request)
    operations = payload.get("operations") or []
    import secrets as _secrets
    client_sync_id = payload.get("client_sync_id") or _secrets.token_hex(8)

    results = []
    synced_count = 0
    already_processed_count = 0
    failed_count = 0
    now = datetime.now(timezone.utc).isoformat()
    user_email = u.get("email", "floor_user")

    for op in operations:
        op_id = op.get("id") or _secrets.token_hex(6)
        op_type = op.get("type", "generic_sync")
        op_payload = op.get("payload") or {}

        # DB-007 Idempotency check: Reject/skip if (client_sync_id, op_id) already executed
        try:
            existing = await db.offline_operation_registry.find_one({
                "client_sync_id": client_sync_id,
                "op_id": op_id
            })
            if existing:
                results.append({
                    "id": op_id,
                    "status": "already_processed",
                    "processed_at": existing.get("processed_at") or existing.get("created_at")
                })
                already_processed_count += 1
                continue
        except Exception as check_err:
            log.warning(f"Error checking offline operation registry: {check_err}")

        try:
            if op_type == "wms_pick":
                pl_id = op_payload.get("picklist_id")
                item_idx = int(op_payload.get("item_idx", 0))
                p_oid = ObjectId(pl_id) if ObjectId.is_valid(str(pl_id)) else str(pl_id)
                await db.picklists.update_one(
                    {"_id": p_oid},
                    {"$set": {
                        f"items.{item_idx}.picked": True,
                        f"items.{item_idx}.picked_at": now,
                        f"items.{item_idx}.offline_synced": True,
                    }}
                )
            elif op_type == "barcode_scan":
                await db.barcode_scan_logs.insert_one({
                    "barcode": op_payload.get("barcode"),
                    "location_code": op_payload.get("location_code"),
                    "scanned_at": op.get("timestamp") or now,
                    "user": user_email,
                    "offline_synced": True,
                })
            elif op_type == "stock_count":
                await db.stock_audit_counts.insert_one({
                    "location_code": op_payload.get("location_code"),
                    "counted_pairs": op_payload.get("counted_pairs"),
                    "audited_by": user_email,
                    "timestamp": op.get("timestamp") or now,
                    "offline_synced": True,
                })
            else:
                await db.offline_sync_events.insert_one({
                    "sync_id": client_sync_id,
                    "op_type": op_type,
                    "payload": op_payload,
                    "user": user_email,
                    "synced_at": now,
                })

            # Record successfully executed operation to registry
            try:
                await db.offline_operation_registry.insert_one({
                    "client_sync_id": client_sync_id,
                    "op_id": op_id,
                    "op_type": op_type,
                    "user": user_email,
                    "processed_at": now,
                    "status": "synced"
                })
            except Exception as reg_err:
                log.warning(f"Could not record operation {op_id} to offline_operation_registry: {reg_err}")

            results.append({"id": op_id, "status": "synced"})
            synced_count += 1
        except Exception as e:
            results.append({"id": op_id, "status": "failed", "error": str(e)})
            failed_count += 1

    return {
        "client_sync_id": client_sync_id,
        "total_operations": len(operations),
        "synced": synced_count,
        "already_processed": already_processed_count,
        "failed": failed_count,
        "results": results,
    }


app.include_router(api)
app.include_router(auth_router)
app.include_router(plm_router)
app.include_router(settings_router)
app.include_router(workers_router)
app.include_router(staff_payroll_router)
app.include_router(vendors_router)
app.include_router(notifications_router)
app.include_router(components_router)
app.include_router(expenses_router)
app.include_router(daily_tasks_router)
app.include_router(sku_map_router)
app.include_router(online_reconciliation_router)
app.include_router(materials_router)
app.include_router(inventory_router)
app.include_router(invoice_packing_router)
app.include_router(wms_router)
app.include_router(reports_router)
app.include_router(pos_router)
app.include_router(online_orders_router)
app.include_router(styles_router)
app.include_router(banking_router)
app.include_router(po_ean_router)
app.include_router(online_returns_router)
app.include_router(investors_router)
app.include_router(email_inbox_router)
app.include_router(sampling_router)
app.include_router(catalogue_router)




# ── Observability & Health Endpoints (P1-020, OPS-023, DB-004) ───────────────────────

@app.get("/healthz", tags=["System"])
async def healthz():
    """Liveness probe: verifies process is alive and returns runtime deployment profile."""
    profile = get_deployment_profile()
    return {
        "status": "ok",
        "deployment_profile": profile,
        "environment": get_environment(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "version": "1.0.0",
    }


@app.get("/readyz", tags=["System"])
async def readyz():
    """Readiness probe: comprehensive dependency health matrix (P1-020)."""
    checks = {}
    is_ready = True
    start_ts = asyncio.get_event_loop().time()

    # 1. MongoDB check & latency
    try:
        t0 = asyncio.get_event_loop().time()
        if db is not None:
            await db.command("ping")
            latency_ms = round((asyncio.get_event_loop().time() - t0) * 1000, 2)
            checks["mongodb"] = "connected"
            checks["mongodb_latency_ms"] = latency_ms
        else:
            checks["mongodb"] = "unhealthy: Database client uninitialized"
            is_ready = False
    except Exception as e:
        checks["mongodb"] = f"unhealthy: {str(e)}"
        is_ready = False

    # 2. JWT Configuration check
    try:
        from auth import validate_jwt_secret
        validate_jwt_secret()
        checks["jwt_auth"] = {"status": "valid"}
    except Exception as jwt_err:
        checks["jwt_auth"] = {"status": "unhealthy", "error": str(jwt_err)}
        is_ready = False

    # 3. Object Storage check (ImageKit / S3)
    profile = get_deployment_profile()
    storage_status = "unconfigured"
    if is_imagekit_configured():
        storage_status = "imagekit_configured"
    elif s3_client is not None:
        storage_status = "s3_configured"
    else:
        storage_status = "local_storage" if profile == "dev" else "missing_required_durable_storage"
        if profile in ("production", "staging"):
            is_ready = False

    checks["object_storage"] = {
        "status": storage_status,
        "profile": profile,
    }

    # 4. Supabase optional check
    try:
        from db.supabase_client import get_supabase_admin_client
        sb = get_supabase_admin_client()
        checks["supabase"] = {"status": "configured" if sb else "unconfigured_optional"}
    except Exception as e:
        checks["supabase"] = {"status": "warning", "error": str(e)}

    # 5. Circuit breaker statuses (DEPLOY-003)
    checks["circuit_breakers"] = get_circuit_breakers_status()

    total_latency_ms = round((asyncio.get_event_loop().time() - start_ts) * 1000, 2)
    resp_body = {
        "status": "ready" if is_ready else "not_ready",
        "checks": checks,
        "total_latency_ms": total_latency_ms,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

    if not is_ready:
        raise HTTPException(status_code=503, detail=resp_body)

    return resp_body


@app.post("/api/test-helpers/create-test-invoice")
@app.post("/test-helpers/create-test-invoice")
async def create_test_invoice_helper(payload: Dict[str, Any], request: Request):
    """Test helper to generate mock invoices for ledger validation.

    Guarded by OPS-003: strictly prohibited from executing in production environments.
    """
    if get_environment() == "production":
        raise HTTPException(
            status_code=403,
            detail="OPS-003: Test helper endpoints are strictly disabled in production environments.",
        )
    u = await _get_auth_user(request)
    doc = dict(payload)
    if "_id" not in doc:
        doc["_id"] = ObjectId()
    doc["id"] = str(doc["_id"])
    doc["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.invoices.insert_one(doc)
    doc["id"] = str(doc["_id"])
    doc.pop("_id", None)
    return doc


async def _ensure_startup_indexes(database):
    if database is None:
        return
    try:
        await database.users.create_index("email", unique=True)
    except Exception as err:
        log.debug(f"Users email index notice: {err}")
    try:
        await database.materials.create_index("code", unique=True)
    except Exception as err:
        log.debug(f"Materials code index notice: {err}")
    try:
        await database.styles.create_index("code", unique=True)
    except Exception as err:
        log.debug(f"Styles code index notice: {err}")
    try:
        await database.samples.create_index("temp_code", unique=True)
    except Exception as err:
        log.debug(f"Samples temp_code index notice: {err}")
    try:
        await database.pos.create_index("po_number", unique=True)
    except Exception as err:
        log.debug(f"POs po_number index notice: {err}")

    try:
        await database.outbox_events.create_index([("status", 1), ("created_at", 1)], name="outbox_status_ts")
    except Exception as e:
        log.warning(f"Could not create outbox_events indexes: {e}")

    try:
        await database.production_jobs.create_index("po_id")
        await database.production_jobs.create_index("style_id")
        await database.production_jobs.create_index("style_code")
        await database.production_jobs.create_index("po_number")
        # PERF: Critical indexes for dashboard queries (stage counts, WIP, source_type filter)
        await database.production_jobs.create_index("stage", name="pjobs_stage")
        await database.production_jobs.create_index("status", name="pjobs_status")
        await database.production_jobs.create_index("source_type", name="pjobs_source_type")
        await database.production_jobs.create_index("created_at", name="pjobs_created_at")
        await database.production_jobs.create_index("archived", name="pjobs_archived")
    except Exception as e:
        log.warning(f"Could not create production_jobs indexes: {e}")

    try:
        await database.invoices.create_index("po_id")
        await database.invoices.create_index("po_ids")
        await database.invoices.create_index("po_number")
        await database.invoices.create_index("po_numbers")
        # PERF: status filter is used on almost every invoice query
        await database.invoices.create_index("status", name="invoices_status")
        await database.invoices.create_index("created_at", name="invoices_created_at")
    except Exception as e:
        log.warning(f"Could not create invoices indexes: {e}")

    try:
        await database.dispatch_records.create_index("po_id")
        await database.dispatch_records.create_index("po_ids")
        await database.dispatch_records.create_index("po_number")
        await database.dispatch_records.create_index("po_numbers")
        # PERF: date-range queries on dispatch records
        await database.dispatch_records.create_index("created_at", name="dispatch_created_at")
    except Exception as e:
        log.warning(f"Could not create dispatch_records indexes: {e}")

    try:
        # PERF: expenses filtered by date range constantly
        await database.expenses.create_index("date", name="expenses_date")
        await database.expenses.create_index("category", name="expenses_category")
        await database.expenses.create_index("created_at", name="expenses_created_at")
    except Exception as e:
        log.warning(f"Could not create expenses indexes: {e}")

    try:
        # PERF: fg_inventory scanned fully for dead-stock and turnover reports
        await database.fg_inventory.create_index("updated_at", name="fg_inventory_updated_at")
        await database.fg_inventory.create_index("ready_stock_qty", name="fg_inventory_ready_qty")
    except Exception as e:
        log.warning(f"Could not create fg_inventory perf indexes: {e}")

    try:
        # PERF: POs filtered by status for pipeline revenue
        await database.pos.create_index("status", name="pos_status")
        await database.pos.create_index("created_at", name="pos_created_at")
    except Exception as e:
        log.warning(f"Could not create pos perf indexes: {e}")

    try:
        await database.vendors.create_index("name")
    except Exception as e:
        log.warning(f"Could not create vendors index: {e}")

    try:
        await database.workers.create_index("phone", name="workers_phone", sparse=True)
    except Exception as e:
        log.warning(f"Could not create workers.phone index: {e}")

    try:
        await database.notifications.create_index([("read", 1), ("at", -1)], name="notifications_unread_time")
        await database.notifications.create_index("job_id", name="notifications_job_id")
    except Exception as e:
        log.warning(f"Could not create notifications indexes: {e}")

    try:
        # DB-009 / FIX-E11000: Auto-heal legacy or malformed sku_map documents before index creation
        from routes.sku_map import _norm_marketplace, _norm_key

        # 1. Backfill missing keys from legacy documents
        unindexed_cursor = database.sku_map.find({
            "$or": [
                {"source_name_key": {"$exists": False}},
                {"source_name_key": None},
                {"external_sku_key": {"$exists": False}},
                {"external_sku_key": None},
            ]
        })
        async for sm_doc in unindexed_cursor:
            src_name = sm_doc.get("source_name") or sm_doc.get("client_name") or ""
            ext_sku = sm_doc.get("external_sku") or sm_doc.get("sku") or ""
            upd = {}
            if src_name and not sm_doc.get("source_name_key"):
                upd["source_name_key"] = _norm_marketplace(src_name)
            if ext_sku and not sm_doc.get("external_sku_key"):
                upd["external_sku_key"] = _norm_key(ext_sku)
            if upd:
                await database.sku_map.update_one({"_id": sm_doc["_id"]}, {"$set": upd})

        # 2. Prune blank/corrupt duplicate mappings that have no usable external_sku
        await database.sku_map.delete_many({
            "$or": [
                {"external_sku": {"$in": [None, ""]}},
                {"external_sku": {"$exists": False}},
            ],
            "$and": [
                {"$or": [{"external_sku_key": None}, {"external_sku_key": {"$exists": False}}]},
                {"$or": [{"source_name_key": None}, {"source_name_key": {"$exists": False}}]},
            ]
        })

        # 3. Deduplicate genuine conflicting duplicates keeping the most recent document
        dup_pipeline = [
            {"$match": {
                "source_type": {"$type": "string"},
                "source_name_key": {"$type": "string"},
                "external_sku_key": {"$type": "string"}
            }},
            {"$group": {
                "_id": {
                    "source_type": "$source_type",
                    "source_name_key": "$source_name_key",
                    "external_sku_key": "$external_sku_key"
                },
                "count": {"$sum": 1},
                "docs": {"$push": {"id": "$_id", "updated_at": "$updated_at", "created_at": "$created_at"}}
            }},
            {"$match": {"count": {"$gt": 1}}}
        ]
        async for dup in database.sku_map.aggregate(dup_pipeline):
            docs = dup.get("docs", [])
            sorted_docs = sorted(docs, key=lambda d: str(d.get("updated_at") or d.get("created_at") or d.get("id")), reverse=True)
            for old_doc in sorted_docs[1:]:
                await database.sku_map.delete_one({"_id": old_doc["id"]})

        # 4. Create compound unique index guarded with partialFilterExpression
        try:
            await database.sku_map.create_index(
                [("source_type", 1), ("source_name_key", 1), ("external_sku_key", 1)],
                unique=True,
                name="sku_map_unique_normalized",
                partialFilterExpression={
                    "source_name_key": {"$type": "string"},
                    "external_sku_key": {"$type": "string"},
                }
            )
        except Exception as idx_err:
            err_str = str(idx_err)
            if "IndexOptionsConflict" in err_str or "IndexKeySpecsConflict" in err_str or "already exists" in err_str:
                try:
                    await database.sku_map.drop_index("sku_map_unique_normalized")
                    await database.sku_map.create_index(
                        [("source_type", 1), ("source_name_key", 1), ("external_sku_key", 1)],
                        unique=True,
                        name="sku_map_unique_normalized",
                        partialFilterExpression={
                            "source_name_key": {"$type": "string"},
                            "external_sku_key": {"$type": "string"},
                        }
                    )
                except Exception as drop_rebuild_err:
                    log.warning(f"Rebuild of sku_map_unique_normalized index notice: {drop_rebuild_err}")
            else:
                raise idx_err

        await database.sku_map.create_index("style_id", name="sku_map_style_id")
    except Exception as e:
        log.warning(f"Could not create sku_map indexes: {e}")

    try:
        await database.style_lifecycle.create_index("style_id", unique=True, name="style_lifecycle_unique")
        await database.style_lifecycle.create_index("online_status", name="style_lifecycle_status")
    except Exception as e:
        log.warning(f"Could not create style_lifecycle indexes: {e}")

    try:
        await database.password_resets.create_index("token_hash", unique=True, name="password_reset_token")
        await database.password_resets.create_index("user_id", name="password_reset_user")
        await database.password_resets.create_index("expires_at", expireAfterSeconds=0, name="password_reset_ttl")
    except Exception as e:
        log.warning(f"Could not create password_resets indexes: {e}")

    try:
        await database.component_master.create_index([("component_code", 1), ("color", 1), ("size", 1)], unique=True, name="component_master_unique")
        await database.component_master.create_index("component_category", name="component_master_category")
        await database.component_master.create_index("active", name="component_master_active")
    except Exception as e:
        log.warning(f"Could not create component_master indexes: {e}")

    try:
        await database.component_stock_movements.create_index([("component_id", 1), ("created_at", -1)], name="component_moves_by_component")
        await database.component_stock_movements.create_index("movement_type", name="component_moves_type")
        await database.component_stock_movements.create_index("style_id", name="component_moves_style")
        await database.component_stock_movements.create_index("created_at", name="component_moves_created")
    except Exception as e:
        log.warning(f"Could not create component_stock_movements indexes: {e}")

    try:
        await database.style_component_mapping.create_index([("style_id", 1), ("component_id", 1)], unique=True, name="style_component_mapping_unique")
        await database.style_component_mapping.create_index("component_id", name="style_component_mapping_component")
    except Exception as e:
        log.warning(f"Could not create style_component_mapping indexes: {e}")

    try:
        await database.fg_inventory.create_index([("style_id", 1), ("color", 1), ("size", 1)], unique=True, name="fg_inventory_unique")
    except Exception as e:
        log.warning(f"Could not create fg_inventory unique index: {e}")

    try:
        await database.fg_stock_movements.create_index([("style_id", 1), ("created_at", -1)], name="fg_mv_style_ts")
        await database.fg_stock_movements.create_index("movement_type", name="fg_mv_type")
        await database.fg_stock_movements.create_index("reference_id", name="fg_mv_ref_id")
        await database.fg_stock_movements.create_index("created_at", name="fg_mv_ts")
    except Exception as e:
        log.warning(f"Could not create fg_stock_movements indexes: {e}")

    try:
        await database.inventory_reservations.create_index([("online_order_id", 1), ("status", 1)], name="inv_res_order_status")
        await database.inventory_reservations.create_index([("style_id", 1), ("color", 1), ("size", 1), ("status", 1)], name="inv_res_sku_status")
    except Exception as e:
        log.warning(f"Could not create inventory_reservations indexes: {e}")

    try:
        await database.warehouse_locations.create_index("location_code", unique=True, name="warehouse_locations_unique")
        await database.warehouse_locations.create_index("rack", name="warehouse_locations_rack")
        await database.warehouse_locations.create_index("status", name="warehouse_locations_status")
    except Exception as e:
        log.warning(f"Could not create warehouse_locations indexes: {e}")

    try:
        await database.fg_location_inventory.create_index([("style_id", 1), ("color", 1), ("size", 1), ("location_code", 1)], unique=True, name="fg_loc_inv_unique")
        await database.fg_location_inventory.create_index("location_code", name="fg_loc_inv_location")
        await database.fg_location_inventory.create_index([("style_id", 1), ("color", 1), ("size", 1), ("created_at", 1)], name="fg_loc_inv_fifo")
    except Exception as e:
        log.warning(f"Could not create fg_location_inventory indexes: {e}")

    try:
        await database.picklists.create_index("picklist_no", unique=True, name="picklists_no_unique")
        await database.picklists.create_index("order_id", name="picklists_order")
        await database.picklists.create_index("status", name="picklists_status")
        await database.picklists.create_index("channel", name="picklists_channel")
        await database.picklists.create_index("created_at", name="picklists_created")
    except Exception as e:
        log.warning(f"Could not create picklists indexes: {e}")

    # P1-001: Online orders composite uniqueness & idempotency indexes
    try:
        await database.online_orders.create_index(
            [("platform", 1), ("order_id", 1), ("order_date", 1)],
            unique=True,
            name="online_orders_unique_composite",
            partialFilterExpression={"order_id": {"$type": "string"}, "platform": {"$type": "string"}},
        )
        await database.online_orders.create_index("channel", name="online_orders_channel")
        await database.online_orders.create_index("created_at", name="online_orders_created")
    except Exception as e:
        log.warning(f"Could not create online_orders indexes: {e}")

    # P1-004: Online settlements deduplication indexes
    try:
        await database.online_settlements.create_index(
            "settlement_row_key",
            unique=True,
            name="online_settlements_row_key_unique",
            partialFilterExpression={"settlement_row_key": {"$type": "string"}},
        )
        await database.online_settlements.create_index(
            [("platform", 1), ("order_ref", 1), ("settlement_date", 1)],
            name="online_settlements_platform_order",
        )
    except Exception as e:
        log.warning(f"Could not create online_settlements indexes: {e}")

    # P1-017: Immutable audit logs indexes
    try:
        await database.audit_logs.create_index([("category", 1), ("created_at", -1)], name="audit_logs_cat_created")
        await database.audit_logs.create_index([("entity_type", 1), ("entity_id", 1)], name="audit_logs_entity")
        await database.audit_logs.create_index([("actor", 1), ("created_at", -1)], name="audit_logs_actor")
    except Exception as e:
        log.warning(f"Could not create audit_logs indexes: {e}")

    # P1-003: SKU mapping review queue indexes
    try:
        await database.sku_map_review_queue.create_index(
            [("source_name", 1), ("external_sku", 1)],
            name="sku_map_review_source_sku",
        )
        await database.sku_map_review_queue.create_index("status", name="sku_map_review_status")
    except Exception as e:
        log.warning(f"Could not create sku_map_review_queue indexes: {e}")

