"""Auth helpers: password hashing, JWT, current user dependency, admin seed.

Environment-gated admin seeding
================================
The ``ENVIRONMENT`` env var (values: ``development`` | ``test`` | ``production``,
default ``development``) controls which admin accounts are seeded at startup:

+---------------------------+-------------+------+---------------+
| Account                   | development | test | production    |
+===========================+=============+======+===============+
| env-driven admin          | ✓           | ✓    | ✓ (required!) |
| admin@sskfootcare.com     | ✓           | ✓    | ✗  (skipped)  |
| admin@example.com         | ✓           | ✗    | ✗  (skipped)  |
+---------------------------+-------------+------+===============+

Production startup will raise ``RuntimeError`` if ``ADMIN_PASSWORD`` is unset,
preventing the server from booting with the insecure default credential.
"""
import os
import sys
import logging
import re
import bcrypt
import jwt
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from fastapi import HTTPException, Request
from bson import ObjectId

log = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"
JWT_ISSUER = "ssk-footcare-erp"
JWT_AUDIENCE = "ssk-footcare-erp-api"
ACCESS_TOKEN_HOURS = 12
REFRESH_TOKEN_DAYS = 7

# ── Valid values for ENVIRONMENT ──────────────────────────────────────────────
_VALID_ENVIRONMENTS = {"development", "test", "production"}

# ── Hardcoded test/dev seed accounts (never used in production) ───────────────
_SSK_SEED_EMAIL    = "admin@sskfootcare.com"
_SSK_SEED_PASSWORD = "Admin@123"
_EXAMPLE_SEED_EMAIL    = "admin@example.com"
_EXAMPLE_SEED_PASSWORD = "admin123"


def get_environment() -> str:
    """Return the normalised ENVIRONMENT value, defaulting to 'development'."""
    env = os.environ.get("ENVIRONMENT", "development").strip().lower()
    if env not in _VALID_ENVIRONMENTS:
        log.warning(
            f"ENVIRONMENT='{env}' is not a recognised value "
            f"({', '.join(sorted(_VALID_ENVIRONMENTS))}). Defaulting to 'development'."
        )
        return "development"
    return env


import secrets

_INSECURE_JWT_DEFAULTS = {
    "supersecretjwtkey12345!",
    "secret",
    "changeme",
    "jwtsecret",
    "password",
    "admin123",
}
MIN_JWT_SECRET_LENGTH = 32

_LOCAL_RANDOM_SECRET: Optional[str] = None


def _get_local_random_jwt_secret() -> str:
    """Generate and cache a cryptographically secure random secret for local development/test."""
    global _LOCAL_RANDOM_SECRET
    if not _LOCAL_RANDOM_SECRET:
        _LOCAL_RANDOM_SECRET = secrets.token_urlsafe(32)
    return _LOCAL_RANDOM_SECRET


def validate_jwt_secret() -> str:
    """Validate JWT_SECRET environment variable based on the current ENVIRONMENT.

    In production:
    - Raises RuntimeError if JWT_SECRET is unset or empty.
    - Raises RuntimeError if JWT_SECRET matches any known insecure default.
    - Raises RuntimeError if len(JWT_SECRET) < 32 characters.

    In non-production (development | test):
    - Warns if JWT_SECRET is weak or using default, but does not block startup.
    - Automatically generates a cryptographically random local secret if unset.
    """
    secret = os.environ.get("JWT_SECRET", "").strip()
    environment = get_environment()

    if environment == "production":
        if not secret:
            raise RuntimeError(
                "FATAL: JWT_SECRET environment variable is not set. "
                "The server refuses to start in production without an explicit "
                "cryptographically secure JWT secret. Set JWT_SECRET in your deployment secrets."
            )
        if secret in _INSECURE_JWT_DEFAULTS or secret.lower() in _INSECURE_JWT_DEFAULTS:
            raise RuntimeError(
                f"FATAL: JWT_SECRET is set to the known insecure default '{secret}'. "
                "The server refuses to start in production with a default secret. "
                "Generate a cryptographically random secret with at least 32 characters."
            )
        if len(secret) < MIN_JWT_SECRET_LENGTH:
            raise RuntimeError(
                f"FATAL: JWT_SECRET length ({len(secret)} characters) is below the minimum required "
                f"{MIN_JWT_SECRET_LENGTH} characters for production. "
                "Generate a cryptographically random secret with at least 32 characters."
            )
    else:
        if not secret:
            secret = _get_local_random_jwt_secret()
            log.warning(
                "[auth] JWT_SECRET is not set. Generated dynamic cryptographically secure local secret "
                "for development/test mode. Set explicit JWT_SECRET in production."
            )
        elif secret in _INSECURE_JWT_DEFAULTS or secret.lower() in _INSECURE_JWT_DEFAULTS:
            log.warning(
                f"[auth] JWT_SECRET is set to a known insecure default '{secret}'. "
                "Acceptable for development/test only."
            )
        elif len(secret) < MIN_JWT_SECRET_LENGTH:
            log.warning(
                f"[auth] JWT_SECRET is only {len(secret)} characters long "
                f"(recommended minimum: {MIN_JWT_SECRET_LENGTH})."
            )

    return secret


def get_jwt_secret() -> str:
    secret = os.environ.get("JWT_SECRET", "").strip()
    if not secret:
        if get_environment() != "production":
            return _get_local_random_jwt_secret()
        raise RuntimeError("FATAL: JWT_SECRET environment variable is not set.")
    return secret


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


def validate_password(password: str) -> None:
    """Enforce minimum password policy: at least 8 characters.
    Raises HTTPException 422 on violation.
    """
    if not password or len(password) < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters long.")


# ── ERP MODULE TAXONOMY & DISCRETE PERMISSIONS ────────────────────────────────
ERP_MODULES = {
    "production": {
        "key": "production",
        "name": "Production & Manufacturing",
        "description": "Kanban board, Stage tracking, Job cards, Style PLM, Pattern Manager, Tooling & Sole Moulds, Defects",
        "category": "Manufacturing",
    },
    "inventory": {
        "key": "inventory",
        "name": "Raw Materials & Inventory",
        "description": "Raw Material inventory, Stock receipts/issues, Component inventory, Ready Stock finished goods",
        "category": "Supply Chain",
    },
    "workers": {
        "key": "workers",
        "name": "Workforce & Karigar Payroll",
        "description": "Karigar master, skill assignment, piece-rate wages, attendance, weekly payroll calculations, advances",
        "category": "Workforce",
    },
    "orders_sales": {
        "key": "orders_sales",
        "name": "B2B Sales & Customer Orders",
        "description": "B2B Purchase Orders, Client master, Sales Invoices, Costing & BOM Calculator",
        "category": "Commercial",
    },
    "procurement": {
        "key": "procurement",
        "name": "Vendors & Procurement",
        "description": "Vendor directory, Vendor Purchase Orders, Material receiving (GRN), Vendor ledger",
        "category": "Commercial",
    },
    "online": {
        "key": "online",
        "name": "E-Commerce & Warehouse WMS",
        "description": "Marketplace sync (Myntra/Flipkart/Amazon/Ajio), SKU Mapping, Warehouse bins, Picklists, Packing validation",
        "category": "Supply Chain",
    },
    "reports": {
        "key": "reports",
        "name": "Business Reports & Analytics",
        "description": "Operational velocity, defect pareto, stock valuation, company P&L statements",
        "category": "Analytics",
    },
    "settings_admin": {
        "key": "settings_admin",
        "name": "Settings & Access Control",
        "description": "User creation, Role & Modular permissions matrix, Company profile, System setup",
        "category": "Administration",
    },
    "daily_tasks": {
        "key": "daily_tasks",
        "name": "Daily Tasks & Shopping Lists",
        "description": "Daily task assignment, approver sign-off, messaging, voice/photo updates, and expense-linked shopping lists",
        "category": "Operations",
    },
}

ROLE_DEFAULT_MODULES = {
    "admin": list(ERP_MODULES.keys()),
    "ca": ["orders_sales", "procurement", "reports"],
    "accountant": ["orders_sales", "procurement", "reports"],
    "production_manager": ["production", "inventory", "workers", "procurement", "daily_tasks"],
    "production": ["production", "inventory", "daily_tasks"],
    "inventory_manager": ["inventory", "procurement", "daily_tasks"],
    "sales_manager": ["orders_sales", "online", "reports", "daily_tasks"],
    "sales": ["orders_sales", "daily_tasks"],
    "online_manager": ["online", "daily_tasks"],
    "manager": ["production", "inventory", "workers", "orders_sales", "procurement", "online", "reports", "daily_tasks"],
    "custom": [],
}

ROLE_ALIASES = {
    "ca": ["ca", "accountant", "finance"],
    "accountant": ["accountant", "finance"],
    "production_manager": ["production_manager", "production", "manager"],
    "production": ["production"],
    "inventory_manager": ["inventory_manager", "inventory", "manager"],
    "sales_manager": ["sales_manager", "sales", "manager"],
    "sales": ["sales"],
    "online_manager": ["online_manager", "sales", "manager"],
    "manager": ["manager", "production", "sales"],
}


def get_user_modules(user: dict) -> list:
    """Resolve effective allowed modules for a user."""
    if not user:
        return []
    role = user.get("role", "")
    if role == "admin":
        return list(ERP_MODULES.keys())
    
    allowed = user.get("allowed_modules")
    if allowed is not None and isinstance(allowed, list):
        return allowed
    return ROLE_DEFAULT_MODULES.get(role, [])


def has_module_access(user: dict, module: str) -> bool:
    """Check whether user has access to a specific module."""
    if not user:
        return False
    if user.get("role") == "admin":
        return True
    return module in get_user_modules(user)


def require_module(*modules: str):
    """FastAPI dependency or checker ensuring user has at least one of the required modules."""
    def checker(user: dict):
        if not user:
            raise HTTPException(status_code=401, detail="Not authenticated")
        if user.get("role") == "admin":
            return user
        user_mods = set(get_user_modules(user))
        if not any(m in user_mods for m in modules):
            raise HTTPException(
                status_code=403,
                detail=f"Access denied: You do not have permission for the '{', '.join(modules)}' module."
            )
        return user
    return checker

ROUTE_MODULE_MAP = {
    "/api/dashboard": ["settings_admin"],
    "/api/daily-tasks": ["daily_tasks"],
    "/api/daily-lists": ["daily_tasks"],
    "/api/inventory": ["inventory"],
    "/api/materials": ["inventory", "procurement"],
    "/api/components": ["inventory", "production"],
    "/api/workers": ["workers"],
    "/api/payroll": ["workers", "settings_admin"],
    "/api/staff-payroll": ["workers", "settings_admin"],
    "/api/pos": ["orders_sales"],
    "/api/invoices": ["orders_sales"],
    "/api/clients": ["orders_sales"],
    "/api/costing": ["orders_sales", "production"],
    "/api/investors": ["reports", "settings_admin"],
    "/api/packing": ["orders_sales", "online"],
    "/api/vendors": ["procurement", "production"],
    "/api/purchase-orders": ["procurement"],
    "/api/vendor-pos": ["procurement"],
    "/api/grn": ["procurement"],
    "/api/wms": ["online", "inventory"],
    "/api/online-orders": ["online"],
    "/api/online-returns": ["online"],
    "/api/sku-map": ["online"],
    "/api/online-pipeline": ["online", "production"],
    "/api/ready-stock": ["online", "inventory"],
    "/api/picklists": ["online", "inventory"],
    "/api/reports": ["reports"],
    "/api/analytics": ["reports"],
    "/api/expenses": ["reports", "settings_admin"],
    "/api/banking": ["reports", "settings_admin"],
    "/api/email-inbox": ["orders_sales", "reports", "settings_admin"],
    "/api/plm": ["production"],
    "/api/jobs": ["production"],
    "/api/samples": ["production", "orders_sales"],
    "/api/patterns": ["production"],
    "/api/tooling": ["production"],
    "/api/defects": ["production"],
    "/api/styles": ["production", "orders_sales"],
    "/api/users": ["settings_admin"],
    "/api/settings": ["settings_admin"],
    "/api/listing-formats": ["settings_admin"],
    "/api/order-import-formats": ["settings_admin"],
}


def check_route_module_access(user: dict, path: str):
    """Enforce backend route-to-module authorization matrix (F-026)."""
    if not user or user.get("role") == "admin" or not isinstance(path, str):
        return
    user_mods = set(get_user_modules(user))
    for prefix, required_mods in ROUTE_MODULE_MAP.items():
        if path.startswith(prefix):
            if not any(m in user_mods for m in required_mods):
                raise HTTPException(
                    status_code=403,
                    detail=f"Access denied: Module '{'/'.join(required_mods)}' permission required for '{path}'."
                )
            break



def create_access_token(
    user_id: str, email: str, role: str, worker_id: str | None = None, allowed_modules: list | None = None
) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "role": role,
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "exp": datetime.now(timezone.utc) + timedelta(hours=ACCESS_TOKEN_HOURS),
        "type": "access",
    }
    if worker_id is not None:
        payload["worker_id"] = worker_id
    if allowed_modules is not None:
        payload["allowed_modules"] = allowed_modules
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


def create_refresh_token(user_id: str) -> str:
    import uuid
    payload = {
        "sub": user_id,
        "jti": str(uuid.uuid4()),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "exp": datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_DAYS),
        "type": "refresh",
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)



def set_auth_cookies(response, access_token: str, refresh_token: str = None):
    secure = True
    if (
        os.environ.get("COOKIE_SECURE", "").lower() in ("false", "0")
        or os.environ.get("ENVIRONMENT", "development").lower() in ("development", "test")
        or os.environ.get("JWT_SECRET") == "supersecretjwtkey12345!"
    ):
        secure = False
    samesite = "none" if secure else "lax"
    response.set_cookie(
        "access_token", access_token, httponly=True, secure=secure,
        samesite=samesite, max_age=ACCESS_TOKEN_HOURS * 3600, path="/"
    )
    if refresh_token:
        response.set_cookie(
            "refresh_token", refresh_token, httponly=True, secure=secure,
            samesite=samesite, max_age=REFRESH_TOKEN_DAYS * 24 * 3600, path="/"
        )


def clear_auth_cookies(response):
    secure = True
    if (
        os.environ.get("COOKIE_SECURE", "").lower() in ("false", "0")
        or os.environ.get("ENVIRONMENT", "development").lower() in ("development", "test")
        or os.environ.get("JWT_SECRET") == "supersecretjwtkey12345!"
    ):
        secure = False
    samesite = "none" if secure else "lax"
    response.delete_cookie("access_token", path="/", secure=secure, samesite=samesite)
    response.delete_cookie("refresh_token", path="/", secure=secure, samesite=samesite)


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    tok = request.cookies.get("access_token")
    if tok:
        return tok
    query_tok = request.query_params.get("token")
    if query_tok:
        return query_tok
    return None


async def get_current_user_factory(db):
    async def _get_current_user(request: Request) -> dict:
        token = _extract_token(request)
        if not token:
            raise HTTPException(status_code=401, detail="Not authenticated")

        # Resolve active database dynamically so test suites under pytest-xdist/anyio
        # that rebind server.db to new event loops do not encounter stale/closed event loop clients.
        # Preserve explicitly provided mock databases (e.g. in unit tests).
        from unittest.mock import NonCallableMock
        if isinstance(db, NonCallableMock) or hasattr(db, "_mock_return_value"):
            active_db = db
        else:
            import server
            server_db = getattr(server, "db", None)
            active_db = server_db if server_db is not None else db

        # ── 1. Fast path: Decode internal ERP JWT immediately (0.05ms, zero network overhead) ──
        is_internal_token = False
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
            if unverified.get("iss") == JWT_ISSUER:
                is_internal_token = True
        except Exception:
            pass

        if is_internal_token:
            try:
                payload = jwt.decode(
                    token,
                    get_jwt_secret(),
                    algorithms=[JWT_ALGORITHM],
                    issuer=JWT_ISSUER,
                    audience=JWT_AUDIENCE,
                )
                if payload.get("type") != "access":
                    raise HTTPException(status_code=401, detail="Invalid token type")

                # ── Worker tokens resolve from db.workers, not db.users ──────────
                if payload.get("role") == "worker":
                    worker = await active_db.workers.find_one({"_id": ObjectId(payload["sub"])})
                    if not worker or not worker.get("active", True):
                        raise HTTPException(status_code=401, detail="Worker not found or inactive")
                    w_user = {
                        "id": str(worker["_id"]),
                        "worker_id": str(worker["_id"]),
                        "name": worker.get("name", ""),
                        "phone": worker.get("phone", ""),
                        "role": "worker",
                        "email": payload.get("email", ""),  # synthetic — phone used as email in token
                        "skill": worker.get("skill", ""),
                        "modules": ["workers"],
                    }
                    path = getattr(request, "url", None) and getattr(request.url, "path", None)
                    if path:
                        check_route_module_access(w_user, path)
                    return w_user

                # ── Investor tokens resolve from db.investors, not db.users ───────
                if payload.get("role") == "investor":
                    investor = await active_db.investors.find_one({"_id": ObjectId(payload["sub"])})
                    if not investor or not investor.get("active", True):
                        raise HTTPException(status_code=401, detail="Investor not found or inactive")
                    inv_user = {
                        "id": str(investor["_id"]),
                        "investor_id": str(investor["_id"]),
                        "name": investor.get("name", ""),
                        "phone": investor.get("phone", ""),
                        "email": investor.get("email") or payload.get("email", ""),
                        "role": "investor",
                        "modules": ["investor_portal"],
                    }
                    return inv_user

                # ── Regular user token ────────────────────────────────────────────
                user = await active_db.users.find_one({"_id": ObjectId(payload["sub"])})
                if not user:
                    raise HTTPException(status_code=401, detail="User not found")
                if not user.get("active", True):
                    raise HTTPException(status_code=401, detail="Account is deactivated")
                user["id"] = str(user["_id"])
                user.pop("_id", None)
                user.pop("password_hash", None)
                user["modules"] = get_user_modules(user)
                path = getattr(request, "url", None) and getattr(request.url, "path", None)
                if path:
                    check_route_module_access(user, path)
                return user
            except jwt.ExpiredSignatureError:
                raise HTTPException(status_code=401, detail="Token expired")
            except jwt.InvalidTokenError:
                raise HTTPException(status_code=401, detail="Invalid token")

        # ── 2. External Supabase Auth token check (only for non-internal tokens) ──
        try:
            from services.supabase_auth_service import verify_supabase_token
            supa_user = verify_supabase_token(token)
            if supa_user:
                email = getattr(supa_user, "email", "").strip().lower()
                user = await active_db.users.find_one({"email": email})
                if user and user.get("active", True):
                    user["id"] = str(user["_id"])
                    user.pop("_id", None)
                    user.pop("password_hash", None)
                    user["supabase_uid"] = getattr(supa_user, "id", None)
                    user["modules"] = get_user_modules(user)
                    path = getattr(request, "url", None) and getattr(request.url, "path", None)
                    if path:
                        check_route_module_access(user, path)
                    return user
        except Exception as _supa_err:
            log.debug("Supabase token verification fallback: %s", _supa_err)

        # ── 3. Fallback to internal JWT decoding ──────────────────────────────
        try:
            payload = jwt.decode(
                token,
                get_jwt_secret(),
                algorithms=[JWT_ALGORITHM],
                issuer=JWT_ISSUER,
                audience=JWT_AUDIENCE,
            )
            if payload.get("type") != "access":
                raise HTTPException(status_code=401, detail="Invalid token type")

            if payload.get("role") == "worker":
                worker = await active_db.workers.find_one({"_id": ObjectId(payload["sub"])})
                if not worker or not worker.get("active", True):
                    raise HTTPException(status_code=401, detail="Worker not found or inactive")
                w_user = {
                    "id": str(worker["_id"]),
                    "worker_id": str(worker["_id"]),
                    "name": worker.get("name", ""),
                    "phone": worker.get("phone", ""),
                    "role": "worker",
                    "email": payload.get("email", ""),
                    "skill": worker.get("skill", ""),
                    "modules": ["workers"],
                }
                path = getattr(request, "url", None) and getattr(request.url, "path", None)
                if path:
                    check_route_module_access(w_user, path)
                return w_user

            user = await active_db.users.find_one({"_id": ObjectId(payload["sub"])})
            if not user:
                raise HTTPException(status_code=401, detail="User not found")
            if not user.get("active", True):
                raise HTTPException(status_code=401, detail="Account is deactivated")
            user["id"] = str(user["_id"])
            user.pop("_id", None)
            user.pop("password_hash", None)
            user["modules"] = get_user_modules(user)
            path = getattr(request, "url", None) and getattr(request.url, "path", None)
            if path:
                check_route_module_access(user, path)
            return user
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token expired")
        except jwt.InvalidTokenError:
            raise HTTPException(status_code=401, detail="Invalid token")
    return _get_current_user


def require_roles(*allowed_roles: str):
    def checker(user: dict):
        if not user:
            raise HTTPException(status_code=401, detail="Not authenticated")
        user_role = user.get("role", "")
        if user_role == "admin":
            return user
        if user_role in allowed_roles:
            return user
        aliases = ROLE_ALIASES.get(user_role, [])
        if any(a in allowed_roles for a in aliases):
            return user
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return checker


async def _upsert_admin(db, email: str, password: str, name: str, label: str) -> str:
    """Insert or re-sync one admin account. Returns 'seeded', 'updated', or 'exists'."""
    # Ensure admin user is registered in Supabase Auth
    try:
        from services.supabase_auth_service import create_or_sync_supabase_user
        create_or_sync_supabase_user(email, password, name, "admin")
    except Exception as _supa_err:
        log.warning("Supabase admin sync warning for %s: %s", email, _supa_err)

    existing = await db.users.find_one({"email": email})
    if existing is None:
        await db.users.insert_one({
            "email": email,
            "password_hash": hash_password(password),
            "name": name,
            "role": "admin",
            "active": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        log.info(f"[seed_admin] Seeded {label} ({email})")
        return "seeded"
    elif not verify_password(password, existing["password_hash"]):
        await db.users.update_one(
            {"email": email},
            {"$set": {"password_hash": hash_password(password)}},
        )
        log.info(f"[seed_admin] Updated password for {label} ({email})")
        return "updated"
    else:
        log.debug(f"[seed_admin] {label} ({email}) already exists — skipped")
        return "exists"


async def seed_admin(db) -> None:
    """Environment-gated admin seeding.

    Reads ENVIRONMENT (development | test | production, default development).

    production
    ----------
    - ADMIN_PASSWORD *must* be set; if missing the process aborts with
      RuntimeError (boot-fail-fast rather than silently use a weak default).
    - Only the env-configured admin is seeded.
    - The two hardcoded dev/test accounts are never touched.

    test
    ----
    - Env-configured admin + admin@sskfootcare.com are seeded.
    - admin@example.com is skipped.

    development  (default)
    ----------------------
    - All three accounts are seeded (preserves previous behaviour).
    """
    environment = get_environment()
    log.info(f"[seed_admin] ENVIRONMENT={environment}")

    # ── Validate JWT Secret (enforce production strength) ────────────────────
    validate_jwt_secret()

    # ── Validate env-admin config ─────────────────────────────────────────────
    admin_email    = os.environ.get("ADMIN_EMAIL", "admin@example.com").lower().strip()
    admin_password = os.environ.get("ADMIN_PASSWORD", "")

    _INSECURE_ADMIN_PASSWORDS = {
        _EXAMPLE_SEED_PASSWORD.lower(),
        _SSK_SEED_PASSWORD.lower(),
        "admin123",
        "admin@123",
        "password",
        "12345678",
        "admin",
    }

    if environment == "production":
        if not admin_password:
            # Hard abort — do NOT start with a weak or missing password in prod.
            raise RuntimeError(
                "FATAL: ADMIN_PASSWORD environment variable is not set. "
                "The server refuses to start in production without an explicit "
                "admin password. Set ADMIN_PASSWORD in your deployment secrets."
            )
        if admin_password.lower().strip() in _INSECURE_ADMIN_PASSWORDS or len(admin_password) < 8:
            raise RuntimeError(
                f"FATAL: ADMIN_PASSWORD in production is set to an insecure default or weak password. "
                "Production requires a strong, dedicated admin password with at least 8 characters. "
                "Process boot aborted."
            )

    # Fall back to insecure default only in non-production environments
    if not admin_password:
        admin_password = _EXAMPLE_SEED_PASSWORD   # "admin123" — dev/test only

    # ── 1. Env-driven admin (all environments) ────────────────────────────────
    await _upsert_admin(db, admin_email, admin_password, "Admin", "env-admin")

    # ── 2. SSK pytest admin (development + test only) ─────────────────────────
    if environment in ("development", "test"):
        await _upsert_admin(
            db, _SSK_SEED_EMAIL, _SSK_SEED_PASSWORD,
            "Test Admin", "ssk-test-admin"
        )
    else:
        log.info(f"[seed_admin] SKIPPED ssk-test-admin ({_SSK_SEED_EMAIL}) — environment={environment}")

    # ── 3. Example/fallback admin (development only) ──────────────────────────
    if environment == "development" and admin_email != _EXAMPLE_SEED_EMAIL:
        await _upsert_admin(
            db, _EXAMPLE_SEED_EMAIL, _EXAMPLE_SEED_PASSWORD,
            "Example Admin", "example-admin"
        )
    elif environment != "development":
        log.info(f"[seed_admin] SKIPPED example-admin ({_EXAMPLE_SEED_EMAIL}) — environment={environment}")

    log.info(f"[seed_admin] Done for environment={environment}")
