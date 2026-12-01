"""
FastAPI REST API — Multi-Profile Edition.

Auth model:
  - Admin key (config.py → ADMIN_API_KEY): can create/delete/list profiles
  - Per-profile key (stored in DB): can only access that profile's data

Run with: uvicorn api:app --host 0.0.0.0 --port 8000 --reload
Swagger:   http://localhost:8000/docs
"""
import os
import sys
import io
import time
import json
import hmac
import functools
from typing import Optional, List

from fastapi import FastAPI, HTTPException, Depends, Query, Header, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import StreamingResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
import pandas as pd
from dashboard_html import get_dashboard_html


from database import (
    init_db,
    get_all_profiles, get_profile_by_slug, get_profile_by_api_key,
    delete_profile, update_profile,
    get_businesses, get_business_by_id, update_lead_status, bulk_update_lead_status,
    get_all_businesses_df, get_stats, get_scraped_jobs_df,
    get_distinct_states, get_distinct_niches,
    register_api_user, get_user_by_code, get_all_api_users,
    update_user_status, get_and_mark_unsent_batch, get_batch_delivery_stats, get_delivery_history,
    get_businesses_without_phone, clear_all_data, get_covered_summary,
    count_businesses,
    verify_admin_login, create_admin_token, verify_admin_token,
    register_portal_user, verify_portal_login, get_portal_user_by_email,
    get_portal_users, update_portal_user_access, delete_portal_user
)

from profiles_manager import create_new_profile, get_template_names, get_template
from niches import ALL_NICHES, ALL_INDUSTRY_NICHES, LEAD_STATUSES
from pincodes import get_states, get_pincodes_for_state
from config import ADMIN_API_KEY, DATA_DELETE_PASSWORD, APP_NAME, APP_VERSION, API_PORT
from phone_enricher import (
    start_enrichment_thread, stop_enrichment,
    get_enrich_status, is_enrichment_running,
)
from night_scheduler import (
    start_night_scheduler, get_night_scheduler_status, set_night_scheduler_enabled
)

# ── App setup ─────────────────────────────────────────────────────────────────
app = FastAPI(
    title=f"{APP_NAME} API",
    description=(
        "Multi-profile business data scraper REST API.\n\n"
        "**Admin endpoints** require `X-API-Key: <ADMIN_KEY>`.\n\n"
        "**Profile endpoints** (e.g. `/api/profiles/beauty-saloon/businesses`) "
        "require the profile's own API key."
    ),
    version=APP_VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Gzip compress all JSON responses > 1KB — saves ~80% bandwidth on lead/data tabs
app.add_middleware(GZipMiddleware, minimum_size=1024)

init_db()

# Launch Night Phone Extraction Scheduler (12:00 AM - 8:00 AM IST, defaults to idle)
start_night_scheduler()


# ── Auth helpers ──────────────────────────────────────────────────────────────

def _extract_bearer(
    authorization: Optional[str] = None,
    x_auth_token: Optional[str] = None,
) -> Optional[str]:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if x_auth_token:
        return x_auth_token.strip()
    return None


def _is_valid_admin_bearer(
    authorization: Optional[str] = None,
    x_auth_token: Optional[str] = None,
) -> bool:
    token = _extract_bearer(authorization, x_auth_token)
    if not token:
        return False
    payload = verify_admin_token(token)
    return bool(payload and payload.get("role", "admin") == "admin")


def get_current_actor(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_auth_token: Optional[str] = Header(None, alias="X-Auth-Token"),
):
    if x_api_key and hmac.compare_digest(x_api_key, ADMIN_API_KEY):
        return {"is_admin": True, "role": "admin", "permission": "admin"}

    token = _extract_bearer(authorization, x_auth_token)
    if token:
        payload = verify_admin_token(token)
        if not payload:
            raise HTTPException(status_code=401, detail="Token expired or invalid.")
        if payload.get("role", "admin") == "admin":
            return {"is_admin": True, "role": "admin", "permission": "admin", "email": payload.get("email")}
        user = get_portal_user_by_email(payload.get("email"))
        if not user:
            raise HTTPException(status_code=401, detail="User account not found.")
        if user["status"] != "APPROVED" or user["permission"] == "none":
            raise HTTPException(status_code=403, detail=f"Access {user['status'].lower()} or no permission granted.")
        return {"is_admin": False, "role": "user", "permission": user["permission"], "user": user}

    raise HTTPException(status_code=401, detail="Invalid or missing authentication credentials.")


def require_admin(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_auth_token: Optional[str] = Header(None, alias="X-Auth-Token"),
):
    actor = get_current_actor(x_api_key, authorization, x_auth_token)
    if not actor.get("is_admin"):
        raise HTTPException(status_code=403, detail="Administrator access required.")
    return x_api_key or "bearer"


def require_profile_key(
    slug: str,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_auth_token: Optional[str] = Header(None, alias="X-Auth-Token"),
):
    """Allow access via admin session token, approved portal user token, admin API key, or matching profile API key."""
    token = _extract_bearer(authorization, x_auth_token)
    if token or (x_api_key and hmac.compare_digest(x_api_key, ADMIN_API_KEY)):
        actor = get_current_actor(x_api_key, authorization, x_auth_token)
        if not actor["is_admin"]:
            allowed_slug = actor["user"].get("allowed_profile_slug") or ""
            if not allowed_slug or allowed_slug != slug:
                raise HTTPException(status_code=403, detail="You do not have access to this workspace.")
        profile = get_profile_by_slug(slug)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile '{slug}' not found.")
        profile["_actor"] = actor
        return profile
    elif x_api_key:
        profile = get_profile_by_api_key(x_api_key)
        if not profile or profile["slug"] != slug:
            raise HTTPException(status_code=401, detail="Invalid API key for this profile.")
        profile["_actor"] = {"is_admin": True, "role": "api_key", "permission": "admin"}
        return profile
    else:
        raise HTTPException(status_code=401, detail="Missing authentication credentials.")


def _require_extract_actor(profile: dict):
    actor = profile.get("_actor") or {}
    if not actor.get("is_admin") and actor.get("permission") != "extract_and_view":
        raise HTTPException(status_code=403, detail="View-only permission: you cannot modify or extract data.")
    return actor


def _resolve_niches_filter(profile: dict, requested_niche: Optional[str] = None) -> Optional[list]:
    actor = profile.get("_actor") or {}
    if actor.get("is_admin"):
        return None
    allowed = (actor.get("user") or {}).get("allowed_niches") or []
    if not allowed:
        return None
    if requested_niche and requested_niche not in allowed:
        raise HTTPException(status_code=403, detail=f"Niche '{requested_niche}' is not in your allowed niches.")
    return allowed


async def require_delete_password(
    request: Request,
    x_delete_password: Optional[str] = Header(None, alias="X-Delete-Password"),
    delete_password: Optional[str] = Query(None)
):
    """
    Strict security verification: requires DATA_DELETE_PASSWORD
    before allowing any data wipe or profile deletion.
    """
    provided = x_delete_password or delete_password
    if not provided:
        provided = request.query_params.get("delete_password") or request.headers.get("x-delete-password")
    if not provided:
        try:
            body = await request.json()
            if isinstance(body, dict):
                provided = body.get("delete_password") or body.get("password")
        except Exception:
            pass

    if not DATA_DELETE_PASSWORD or not provided or not hmac.compare_digest(str(provided).strip(), DATA_DELETE_PASSWORD):
        raise HTTPException(
            status_code=403,
            detail="Security Verification Failed: Incorrect deletion password. Data deletion requires authorization."
        )
    return True



def df_to_records(df: pd.DataFrame) -> list:
    records = df.fillna("").to_dict(orient="records")
    for r in records:
        web = r.get("website_link") or ""
        if not web or web == "N/A" or r.get("website_available") == "No":
            r["website"] = "N/A"
        else:
            r["website"] = web
    return records


# ── Admin Authentication ──────────────────────────────────────────────────────

class AdminLoginRequest(BaseModel):
    email: str
    password: str


class PortalRegisterRequest(BaseModel):
    name: str
    email: str
    password: str
    requested_note: str = ""


@app.post("/api/auth/login", tags=["Auth"])
def admin_login(req: AdminLoginRequest):
    user = verify_admin_login(req.email, req.password)
    if not user:
        user = verify_portal_login(req.email, req.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = create_admin_token(user)
    return {
        "success": True,
        "token": token,
        "user": user
    }


@app.post("/api/auth/register", tags=["Auth"])
def portal_register(req: PortalRegisterRequest):
    try:
        user = register_portal_user(req.name, req.email, req.password, req.requested_note)
        return {
            "success": True,
            "message": "Account created! Waiting for administrator approval.",
            "user": user
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/auth/verify", tags=["Auth"])
def admin_verify(
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_auth_token: Optional[str] = Header(None, alias="X-Auth-Token")
):
    token = _extract_bearer(authorization, x_auth_token)
    if not token:
        raise HTTPException(status_code=401, detail="Missing authentication token")

    payload = verify_admin_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Token expired or invalid")

    if payload.get("role", "admin") == "user":
        live_user = get_portal_user_by_email(payload.get("email"))
        if not live_user:
            raise HTTPException(status_code=401, detail="Account not found")
        return {"valid": True, "user": live_user}

    return {
        "valid": True,
        "user": {
            "email": payload.get("email"),
            "name": payload.get("name"),
            "role": "admin",
            "permission": "admin",
            "status": "APPROVED"
        }
    }


# ── Health Check (For UptimeRobot / Keep-Alive Bots) ──────────────────────────
@app.api_route("/health", methods=["GET", "HEAD"], tags=["Info"])
@app.api_route("/ping", methods=["GET", "HEAD"], tags=["Info"])
def health(request: Request):
    """Uptime bot health check endpoint — returns 200 OK for both GET and HEAD requests."""
    return Response(
        content=json.dumps({"status": "ok", "service": "data-scrapper", "timestamp": time.time()}),
        status_code=200,
        media_type="application/json"
    )


# ── Root ──────────────────────────────────────────────────────────────────────
@app.api_route("/", methods=["GET", "HEAD"], tags=["Info"])
def root(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)

    from database import get_connection
    try:
        _, is_mysql = get_connection()
        db_engine = "mysql" if is_mysql else "sqlite"
    except Exception:
        db_engine = "unknown"

    accept_header = request.headers.get("accept", "")
    if "application/json" in accept_header and "text/html" not in accept_header:
        return JSONResponse({
            "app": APP_NAME,
            "version": APP_VERSION,
            "docs": "/docs",
            "admin_endpoints": "/api/profiles",
            "status": "running",
            "db_engine": db_engine,
            "frontend": "https://data-scrapper-henna.vercel.app"
        })

    # Direct browser requests to the React Frontend on Vercel
    return RedirectResponse(url="https://data-scrapper-henna.vercel.app", status_code=302)


@app.api_route("/api/info", methods=["GET", "HEAD"], tags=["Info"])
def api_info(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)
    from database import get_connection
    try:
        _, is_mysql = get_connection()
        db_engine = "mysql" if is_mysql else "sqlite"
    except Exception:
        db_engine = "unknown"
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "docs": "/docs",
        "admin_endpoints": "/api/profiles",
        "status": "running",
        "db_engine": db_engine,
    }


# ════════════════════════════════════════════════════════════════════════════
# PROFILE MANAGEMENT  (admin key required)
# ════════════════════════════════════════════════════════════════════════════

class CreateProfileRequest(BaseModel):
    name: str
    description: str = ""
    icon: str = "📁"
    niches: list[str] = []
    template: Optional[str] = None  # use a pre-built template


@app.get("/api/profiles", tags=["Profiles (Admin)"])
def list_profiles(actor: dict = Depends(get_current_actor)):
    """List profiles accessible to the current user (all for admin, assigned only for portal users)."""
    profiles = get_all_profiles()
    if actor.get("is_admin"):
        return {"total": len(profiles), "profiles": profiles}

    u = actor["user"]
    allowed_slug = u.get("allowed_profile_slug") or ""
    allowed_niches = u.get("allowed_niches") or []
    filtered = []
    for p in profiles:
        if allowed_slug and p.get("slug") != allowed_slug:
            continue
        p_copy = dict(p)
        p_copy.pop("api_key", None)
        if allowed_niches:
            p_copy["niches"] = [n for n in (p_copy.get("niches") or []) if n in allowed_niches]
            if not p_copy["niches"]:
                p_copy["niches"] = list(allowed_niches)
        filtered.append(p_copy)
    return {"total": len(filtered), "profiles": filtered}


@app.post("/api/profiles", tags=["Profiles (Admin)"], dependencies=[Depends(require_admin)])
def create_profile_endpoint(body: CreateProfileRequest):
    """
    Create a new profile. Optionally use a `template` name to pre-fill niches.

    Available templates: Beauty & Saloon, Car Dealers, Restaurants & Food,
    Clinics & Healthcare, Real Estate, Education & Coaching, Hotels & Travel,
    Electronics & Repair
    """
    niches = body.niches
    description = body.description
    icon = body.icon

    if body.template:
        tmpl = get_template(body.template)
        if not tmpl:
            raise HTTPException(status_code=400, detail=f"Template '{body.template}' not found.")
        niches = niches or tmpl.get("niches", [])
        description = description or tmpl.get("description", "")
        icon = icon if icon != "📁" else tmpl.get("icon", "📁")

    if not body.name:
        raise HTTPException(status_code=400, detail="Profile name is required.")

    profile = create_new_profile(body.name, description, icon, niches)
    return {"success": True, "profile": profile}


@app.get("/api/profiles/templates", tags=["Profiles (Admin)"], dependencies=[Depends(require_admin)])
def list_templates():
    """List all available pre-built profile templates."""
    templates = {}
    for name in get_template_names():
        t = get_template(name)
        templates[name] = {"icon": t.get("icon"), "description": t.get("description"),
                           "niche_count": len(t.get("niches", []))}
    return {"templates": templates}


@app.patch("/api/profiles/{slug}", tags=["Profiles (Admin)"], dependencies=[Depends(require_admin)])
def update_profile_endpoint(slug: str, name: str = None, description: str = None,
                             icon: str = None, niches: list[str] = None):
    """Update a profile's metadata or niche list."""
    profile = get_profile_by_slug(slug)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{slug}' not found.")
    update_profile(slug, name=name, description=description, icon=icon, niches=niches)
    return {"success": True, "profile": get_profile_by_slug(slug)}


@app.delete("/api/profiles/{slug}", tags=["Profiles (Admin)"], dependencies=[Depends(require_admin), Depends(require_delete_password)])
def delete_profile_endpoint(slug: str):
    """
    ⚠️ Delete a profile AND all its scraped data permanently.
    Requires master admin key AND data deletion password 'Tushar@123delete'.
    """
    profile = get_profile_by_slug(slug)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile '{slug}' not found.")
    delete_profile(slug)
    return {"success": True, "message": f"Profile '{slug}' and all its data deleted."}


@app.delete("/api/profiles/{slug}/data", tags=["Profile Data"], dependencies=[Depends(require_delete_password)])
def clear_profile_data_endpoint(slug: str, profile: dict = Depends(require_profile_key)):
    """
    Clear all scraped businesses and jobs for a profile so you can start fresh.
    Requires profile API key or admin auth AND data deletion password.
    """
    clear_all_data(profile["id"])
    return {"success": True, "message": f"All data for profile '{slug}' cleared successfully."}




# ════════════════════════════════════════════════════════════════════════════
# PROFILE DATA  (per-profile key OR admin key)
# ════════════════════════════════════════════════════════════════════════════

@app.get("/api/profiles/{slug}/stats", tags=["Profile Data"])
def profile_stats(slug: str, profile: dict = Depends(require_profile_key)):
    """Stats for a specific profile."""
    return {**get_stats(profile_id=profile["id"]), "profile": profile["name"]}


@app.get("/api/profiles/{slug}/businesses", tags=["Profile Data"])
def profile_businesses(
    slug: str,
    state: Optional[str] = Query(None),
    pincode: Optional[str] = Query(None),
    niche: Optional[str] = Query(None),
    has_phone: Optional[bool] = Query(None),
    has_website: Optional[bool] = Query(None),
    lead_status: Optional[str] = Query(None),
    is_sent: Optional[int] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=1000),
    profile: dict = Depends(require_profile_key),
):
    """
    Get businesses for this profile with optional filters.

    Example: /api/profiles/beauty-saloon/businesses?state=Delhi&has_phone=true
    """
    niches_filter = _resolve_niches_filter(profile, niche)
    df = get_businesses(
        profile_id=profile["id"],
        state=state, pincode=pincode, niche=niche,
        has_phone=has_phone, has_website=has_website,
        lead_status=lead_status, is_sent=is_sent,
        page=page, limit=limit, niches_filter=niches_filter
    )
    total_count = count_businesses(
        profile_id=profile["id"],
        state=state, pincode=pincode, niche=niche,
        has_phone=has_phone, has_website=has_website,
        lead_status=lead_status, is_sent=is_sent,
        niches_filter=niches_filter
    )
    return {
        "profile": profile["name"],
        "page": page,
        "limit": limit,
        "total_returned": len(df),
        "total_records": total_count,
        "has_more": (page * limit) < total_count,
        "businesses": df_to_records(df),
    }



@app.get("/api/profiles/{slug}/businesses/{business_id}", tags=["Profile Data"])
def profile_get_business(slug: str, business_id: int,
                         profile: dict = Depends(require_profile_key)):
    """Get a single business profile by ID."""
    biz = get_business_by_id(business_id)
    if not biz or biz.get("profile_id") != profile["id"]:
        raise HTTPException(status_code=404, detail="Business not found in this profile.")
    return biz


class BatchStatusUpdate(BaseModel):
    business_ids: List[int]
    lead_status: str
    notes: Optional[str] = None


@app.patch("/api/profiles/{slug}/businesses/batch-status", tags=["Profile Data"])
def profile_bulk_update_lead_status(
    slug: str,
    payload: BatchStatusUpdate,
    profile: dict = Depends(require_profile_key),
):
    """Bulk update lead status and notes for multiple businesses in this profile."""
    _require_extract_actor(profile)
    if payload.lead_status not in LEAD_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Choose from: {LEAD_STATUSES}")
    if not payload.business_ids:
        return {"success": True, "updated_count": 0}

    count = bulk_update_lead_status(payload.business_ids, payload.lead_status, payload.notes)
    return {"success": True, "updated_count": count, "new_status": payload.lead_status}


@app.patch("/api/profiles/{slug}/businesses/{business_id}/status", tags=["Profile Data"])
def profile_update_lead_status(
    slug: str, business_id: int,
    lead_status: str = Query(...),
    notes: Optional[str] = Query(None),
    profile: dict = Depends(require_profile_key),
):
    """Update lead status and notes for a business in this profile."""
    _require_extract_actor(profile)
    if lead_status not in LEAD_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Choose from: {LEAD_STATUSES}")
    biz = get_business_by_id(business_id)
    if not biz or biz.get("profile_id") != profile["id"]:
        raise HTTPException(status_code=404, detail="Business not found in this profile.")
    update_lead_status(business_id, lead_status, notes)
    return {"success": True, "id": business_id, "new_status": lead_status}


@app.get("/api/profiles/{slug}/export/csv", tags=["Profile Data"])
def profile_export_csv(
    slug: str,
    state: Optional[str] = Query(None),
    pincode: Optional[str] = Query(None),
    niche: Optional[str] = Query(None),
    has_phone: Optional[bool] = Query(None),
    has_website: Optional[bool] = Query(None),
    is_sent: Optional[int] = Query(None),
    profile: dict = Depends(require_profile_key),
):
    """Download profile businesses as CSV."""
    niches_filter = _resolve_niches_filter(profile, niche)
    df = get_businesses(
        profile_id=profile["id"],
        state=state, pincode=pincode, niche=niche,
        has_phone=has_phone, has_website=has_website,
        is_sent=is_sent,
        limit=200000, niches_filter=niches_filter
    )
    if df.empty:
        raise HTTPException(status_code=404, detail="No data found.")
    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)
    target_part = pincode or niche or 'all'
    prefix = "unsent_" if is_sent == 0 else ""
    filename = f"{prefix}{slug}_{state or 'all'}_{target_part}.csv".replace(" ", "_")
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode()),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@app.get("/api/profiles/{slug}/jobs", tags=["Profile Data"])
def profile_jobs(slug: str, profile: dict = Depends(require_profile_key)):
    """Get scraping job history for this profile."""
    df = get_scraped_jobs_df(profile_id=profile["id"])
    return {"profile": profile["name"], "total_jobs": len(df), "jobs": df_to_records(df)}


@app.get("/api/profiles/{slug}/coverage", tags=["Profile Data"])
def profile_coverage(slug: str, profile: dict = Depends(require_profile_key)):
    """Get covered pincode/niche combinations for this profile."""
    return get_covered_summary(profile_id=profile["id"])


@app.get("/api/profiles/{slug}/pincode-stats", tags=["Profile Data"])
def profile_pincode_stats(slug: str, profile: dict = Depends(require_profile_key)):
    """
    Get per-pincode detailed stats: total, phones, websites, sent, unsent, lead status breakdown.
    Organized by state for the Job Logs view.
    """
    pid = profile["id"]
    from database import get_connection, execute_db
    conn, is_mysql = get_connection()
    try:
        # Get all businesses grouped by state + pincode
        cur = execute_db(conn, is_mysql, """
            SELECT
                state,
                pincode,
                COUNT(*) as total,
                SUM(CASE WHEN phone IS NOT NULL AND phone != '' AND phone != 'N/A' THEN 1 ELSE 0 END) as with_phone,
                SUM(CASE WHEN website_available = 'Yes' THEN 1 ELSE 0 END) as with_website,
                SUM(CASE WHEN is_sent = 1 THEN 1 ELSE 0 END) as sent_count,
                SUM(CASE WHEN is_sent = 0 OR is_sent IS NULL THEN 1 ELSE 0 END) as unsent_count,
                MAX(scraped_at) as last_scraped
            FROM businesses
            WHERE profile_id = ?
            GROUP BY state, pincode
            ORDER BY state ASC, pincode ASC
        """, (pid,))
        rows = [dict(r) for r in cur.fetchall()]

        # Get lead status breakdown per pincode
        cur2 = execute_db(conn, is_mysql, """
            SELECT pincode, lead_status, COUNT(*) as cnt
            FROM businesses
            WHERE profile_id = ?
            GROUP BY pincode, lead_status
        """, (pid,))
        lead_status_map = {}
        for r in cur2.fetchall():
            d = dict(r)
            pc = str(d["pincode"])
            if pc not in lead_status_map:
                lead_status_map[pc] = {}
            lead_status_map[pc][d["lead_status"]] = d["cnt"]

        # Get scraped niches per pincode from scraped_jobs
        cur3 = execute_db(conn, is_mysql, """
            SELECT pincode, GROUP_CONCAT(DISTINCT niche SEPARATOR '|||') as niches
            FROM scraped_jobs
            WHERE profile_id = ?
            GROUP BY pincode
        """, (pid,)) if is_mysql else execute_db(conn, is_mysql, """
            SELECT pincode, GROUP_CONCAT(niche, '|||') as niches
            FROM scraped_jobs
            WHERE profile_id = ?
            GROUP BY pincode
        """, (pid,))
        niches_map = {}
        for r in cur3.fetchall():
            d = dict(r)
            pc = str(d["pincode"])
            raw = d.get("niches") or ""
            niches_map[pc] = list(set([n.strip() for n in raw.split("|||") if n.strip()]))

        # Attach extras and group by state
        state_groups = {}
        for row in rows:
            pc = str(row["pincode"])
            state = row["state"] or "Unknown"
            row["lead_status_breakdown"] = lead_status_map.get(pc, {})
            row["scraped_niches"] = niches_map.get(pc, [])
            row["pincode"] = pc
            if state not in state_groups:
                state_groups[state] = []
            state_groups[state].append(row)

        return {
            "profile": profile["name"],
            "states": state_groups,
            "total_pincodes": len(rows),
            "total_businesses": sum(r["total"] for r in rows)
        }
    finally:
        conn.close()


class RescrapeRequest(BaseModel):
    pincode: str
    niches: list[str] = None  # if None, re-scrape all niches for that pincode
    max_scrolls: int = 3
    source: str = "google_maps"


@app.post("/api/profiles/{slug}/rescrape-pincode", tags=["Profile Data"])
def rescrape_pincode(slug: str, body: RescrapeRequest,
                     profile: dict = Depends(require_profile_key)):
    """
    Re-scrape a single pincode without touching existing is_sent flags or lead statuses.
    New businesses will be added; existing ones (matched by maps_url) will be UPDATED
    only for scraped data fields but NOT for is_sent, sent_at, lead_status.
    """
    actor = _require_extract_actor(profile)
    pid = profile["id"]

    from database import get_connection, execute_db
    conn, is_mysql = get_connection()
    niches_to_scrape = body.niches
    state = None
    try:
        # Get state for this pincode
        cur = execute_db(conn, is_mysql,
            "SELECT DISTINCT state FROM businesses WHERE profile_id=? AND pincode=? LIMIT 1",
            (pid, body.pincode))
        row = cur.fetchone()
        if row:
            state = dict(row).get("state", "Delhi")
        if not state:
            # Try scraped_jobs
            cur2 = execute_db(conn, is_mysql,
                "SELECT DISTINCT state FROM scraped_jobs WHERE profile_id=? AND pincode=? LIMIT 1",
                (pid, body.pincode))
            row2 = cur2.fetchone()
            if row2:
                state = dict(row2).get("state", "Delhi")
        if not state:
            state = "Delhi"

        if not niches_to_scrape:
            # Get all niches previously scraped for this pincode
            cur3 = execute_db(conn, is_mysql,
                "SELECT DISTINCT niche FROM scraped_jobs WHERE profile_id=? AND pincode=?",
                (pid, body.pincode))
            niches_to_scrape = [dict(r)["niche"] for r in cur3.fetchall()]
        if not niches_to_scrape:
            return {"success": False, "message": "No niches found for this pincode. Select niches manually."}
    finally:
        conn.close()

    from scrape_manager import start_scraping
    result = start_scraping(
        profile_id=pid,
        state=state,
        pincodes=[body.pincode],
        niches=niches_to_scrape,
        max_scrolls=body.max_scrolls,
        rescan_covered=True,  # Force re-scrape even if already done
        source=body.source
    )
    return result


# PHONE ENRICHMENT  (per-profile key or admin key)
# ════════════════════════════════════════════════════════════════════════════

class EnrichRequest(BaseModel):
    business_ids: list = None   # optional list of IDs; if omitted → all no-phone businesses


@app.post("/api/profiles/{slug}/enrich-phones", tags=["Phone Enrichment"])
def start_enrich(slug: str, body: EnrichRequest = None,
                 profile: dict = Depends(require_profile_key)):
    """
    Start phone enrichment for businesses with no phone number.
    Searches Google, JustDial, and Sulekha in the background.
    Optional body: { "business_ids": [1, 2, 3] } to enrich specific businesses only.
    """
    _require_extract_actor(profile)
    if is_enrichment_running():
        status = get_enrich_status()
        return {
            "success": False,
            "message": "Enrichment already running.",
            "status": status
        }
    business_ids = (body.business_ids if body else None) or None
    # Count how many businesses will be enriched
    no_phone = get_businesses_without_phone(profile["id"])
    if business_ids:
        count = len([b for b in no_phone if b["id"] in set(business_ids)])
    else:
        count = len(no_phone)
    if count == 0:
        return {"success": False, "message": "No businesses without phone numbers found."}
    err = start_enrichment_thread(profile["id"], business_ids)
    if err:
        return {"success": False, "message": err}
    return {
        "success": True,
        "message": f"Enrichment started for {count} businesses.",
        "total": count
    }


@app.get("/api/profiles/{slug}/enrich-phones/status", tags=["Phone Enrichment"])
def enrich_status(slug: str, _profile: dict = Depends(require_profile_key)):
    """Get current phone enrichment progress."""
    return get_enrich_status()


@app.post("/api/profiles/{slug}/enrich-phones/stop", tags=["Phone Enrichment"])
def stop_enrich(slug: str, _profile: dict = Depends(require_profile_key)):
    """Stop the running phone enrichment job."""
    stop_enrichment()
    return {"success": True, "message": "Stop signal sent."}


@app.get("/api/enrich/schedule", tags=["Phone Enrichment"])
def api_enrich_schedule():
    """Get status of the 12:00 AM to 8:00 AM IST Night Phone Extraction Scheduler."""
    return get_night_scheduler_status()


@app.post("/api/enrich/schedule/toggle", tags=["Phone Enrichment"], dependencies=[Depends(require_admin)])
def api_enrich_schedule_toggle(enabled: bool = Query(...)):
    """Enable or disable the Night Phone Extraction Scheduler."""
    return set_night_scheduler_enabled(enabled)



# ════════════════════════════════════════════════════════════════════════════
# GLOBAL REFERENCE ENDPOINTS  (admin key)
# ════════════════════════════════════════════════════════════════════════════

@app.get("/api/stats", tags=["Global (Admin)"], dependencies=[Depends(require_admin)])
def global_stats():
    """Overall stats across all profiles."""
    return get_stats()


@app.get("/api/niches", tags=["Global (Admin)"], dependencies=[Depends(require_admin)])
def all_niches():
    """All niches grouped by industry."""
    return {"industries": ALL_INDUSTRY_NICHES, "total": len(ALL_NICHES)}


# ── LRU-Cached pincode data (static — never changes at runtime) ───────────────
@functools.lru_cache(maxsize=1)
def _cached_all_states():
    return {"scraped_states": get_distinct_states(), "all_states": get_states()}

@functools.lru_cache(maxsize=64)
def _cached_pincodes(state: str):
    return get_pincodes_for_state(state)


@app.get("/api/states", tags=["Global (Admin)"], dependencies=[Depends(get_current_actor)])
def all_states():
    return {"scraped_states": get_distinct_states(), "all_states": get_states()}


@app.get("/api/states/{state}/pincodes", tags=["Global (Admin)"], dependencies=[Depends(get_current_actor)])
def pincodes_for_state(state: str):
    pincodes = _cached_pincodes(state)
    if not pincodes:
        raise HTTPException(status_code=404, detail=f"State '{state}' not found.")
    return {"state": state, "total": len(pincodes), "pincodes": pincodes}


@app.get("/api/lead-statuses", tags=["Global (Admin)"], dependencies=[Depends(get_current_actor)])
def lead_statuses():
    return {"lead_statuses": LEAD_STATUSES}



# ── User Registration & Batch Models ─────────────────────────────────────────

class UserRegisterRequest(BaseModel):
    username: str
    phone_number: str
    user_code: str
    profile_slug: Optional[str] = None


class UserStatusUpdateRequest(BaseModel):
    status: str  # APPROVED or REJECTED


# ════════════════════════════════════════════════════════════════════════════
# USER REGISTRATION & ACCESS SYSTEM
# ════════════════════════════════════════════════════════════════════════════

@app.post("/api/users/register", tags=["User Access & Registration"])
def api_register_user(body: UserRegisterRequest):
    """
    External users register with username, phone_number, and a unique user_code.
    User account is saved as PENDING until admin approves it.
    """
    if not body.username or not body.phone_number or not body.user_code:
        raise HTTPException(status_code=400, detail="username, phone_number, and user_code are required.")

    if get_user_by_code(body.user_code):
        raise HTTPException(status_code=400, detail=f"User code '{body.user_code}' is already registered.")

    profile_id = 1
    if body.profile_slug:
        p = get_profile_by_slug(body.profile_slug)
        if p:
            profile_id = p["id"]

    user = register_api_user(
        username=body.username.strip(),
        phone_number=body.phone_number.strip(),
        user_code=body.user_code.strip(),
        profile_id=profile_id
    )
    return {
        "success": True,
        "message": "Registration submitted successfully! Pending admin approval.",
        "user": user
    }


@app.get("/api/users/status/{user_code}", tags=["User Access & Registration"])
def api_user_status(user_code: str):
    """Check the status of a user registration code (PENDING, APPROVED, REJECTED)."""
    user = get_user_by_code(user_code)
    if not user:
        raise HTTPException(status_code=404, detail=f"User code '{user_code}' not found.")
    return {
        "user_code": user["user_code"],
        "username": user["username"],
        "status": user["status"],
        "created_at": user["created_at"],
        "approved_at": user["approved_at"]
    }


# ════════════════════════════════════════════════════════════════════════════
# 10-BATCH DATA DELIVERY ENDPOINT (APPROVED USERS ONLY)
# ════════════════════════════════════════════════════════════════════════════

@app.get("/api/data/batch", tags=["10-Batch Lead Delivery"])
def api_get_batch_data(
    x_user_code: Optional[str] = Header(None, alias="X-User-Code"),
    user_code: Optional[str] = Query(None),
):
    """
    Fetch a batch of max 10 FRESH (UNSENT) businesses.
    Requires header `X-User-Code: <user_code>` (or query param `user_code`).

    1. Validates that the user_code is APPROVED by the admin.
    2. Returns up to 10 businesses that have NEVER been sent to any user yet.
    3. Atomically marks those 10 businesses as SENT in the database.
    """
    code = x_user_code or user_code
    if not code:
        raise HTTPException(status_code=401, detail="User code required. Pass header 'X-User-Code' or query param 'user_code'.")

    user = get_user_by_code(code)
    if not user:
        raise HTTPException(status_code=401, detail=f"Invalid user code '{code}'. Register first at POST /api/users/register.")

    if user["status"] != "APPROVED":
        raise HTTPException(
            status_code=403,
            detail=f"Access denied. User status is '{user['status']}'. Wait for admin approval."
        )

    profile_id = user.get("profile_id", 1)

    # Fetch exactly 10 unsent leads & mark them sent in a single transaction
    batch = get_and_mark_unsent_batch(user_code=user["user_code"], profile_id=profile_id, limit=10)

    formatted_businesses = []
    for b in batch:
        item = dict(b)
        web = item.get("website_link") or ""
        if not web or web == "N/A" or item.get("website_available") == "No":
            item["website"] = "N/A"
        else:
            item["website"] = web
        item["website_link"] = item["website"]

        # If number was extracted through other medium, attach explicit notification message
        phone_source = str(item.get("phone_source") or "")
        notes = str(item.get("notes") or "")
        is_other_medium = (
            "other" in phone_source.lower()
            or "other medium" in notes.lower()
            or "justdial" in phone_source.lower()
            or ("google" in phone_source.lower() and "maps" not in phone_source.lower())
        )
        if is_other_medium:
            item["phone_source"] = "Extracted through other medium"
            item["extraction_message"] = "Extracted through other medium"
            item["message"] = "Extracted through other medium"
        else:
            item["phone_source"] = "Google Maps"
            item["extraction_message"] = ""
            item["message"] = ""

        # Prefix ID to prevent overlapping with old deduplication logic in the Java client's DB
        item["id"] = f"v2-{item['id']}"

        formatted_businesses.append(item)

    return {
        "success": True,
        "user_code": user["user_code"],
        "username": user["username"],
        "batch_size": len(formatted_businesses),
        "message": f"Successfully delivered {len(formatted_businesses)} fresh leads. Marked as sent." if formatted_businesses else "No unsent fresh leads available. Please scrape more leads first.",
        "businesses": formatted_businesses
    }



# ════════════════════════════════════════════════════════════════════════════
# ADMIN USER APPROVAL ENDPOINTS (Requires Admin Key)
# ════════════════════════════════════════════════════════════════════════════

@app.get("/api/admin/users", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_list_users(status: Optional[str] = Query(None)):
    """List all registered API users (filter by status PENDING, APPROVED, REJECTED)."""
    users = get_all_api_users(status=status)
    return {"total": len(users), "users": users}


@app.patch("/api/admin/users/{user_code}/status", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_update_user_status(user_code: str, body: UserStatusUpdateRequest):
    """Approve or reject a user's access request."""
    if body.status not in ["APPROVED", "REJECTED", "PENDING"]:
        raise HTTPException(status_code=400, detail="Status must be APPROVED, REJECTED, or PENDING.")

    user = get_user_by_code(user_code)
    if not user:
        raise HTTPException(status_code=404, detail=f"User code '{user_code}' not found.")

    update_user_status(user_code, body.status)
    return {
        "success": True,
        "user_code": user_code,
        "new_status": body.status,
        "user": get_user_by_code(user_code)
    }


@app.get("/api/admin/delivery-stats", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_delivery_stats():
    """Get lead delivery and inventory stats."""
    return get_batch_delivery_stats()


@app.get("/api/admin/delivery-history", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_delivery_history(limit: int = Query(1000)):
    """Get detailed log of all leads delivered to users."""
    history = get_delivery_history(limit=limit)
    return {"total": len(history), "history": history}


class PortalUserAccessUpdate(BaseModel):
    status: Optional[str] = None              # PENDING, APPROVED, REVOKED
    permission: Optional[str] = None          # none, view_only, extract_and_view
    allowed_profile_slug: Optional[str] = None
    allowed_niches: Optional[List[str]] = None


@app.get("/api/admin/portal-users", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_list_portal_users(status: Optional[str] = Query(None)):
    """List all registered portal users and their permissions."""
    users = get_portal_users(status=status)
    return {"total": len(users), "users": users}


@app.patch("/api/admin/portal-users/{user_id}/access", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_update_portal_user_access(user_id: int, body: PortalUserAccessUpdate):
    """Approve/revoke a portal user and assign their workspace, allowed niches, and permission level."""
    if body.status and body.status.upper() not in ("PENDING", "APPROVED", "REVOKED"):
        raise HTTPException(status_code=400, detail="status must be PENDING, APPROVED, or REVOKED")
    if body.permission and body.permission not in ("none", "view_only", "extract_and_view"):
        raise HTTPException(status_code=400, detail="permission must be none, view_only, or extract_and_view")
    updated = update_portal_user_access(
        user_id=user_id,
        status=body.status,
        permission=body.permission,
        allowed_profile_slug=body.allowed_profile_slug,
        allowed_niches=body.allowed_niches,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Portal user not found.")
    return {"success": True, "user": updated}


@app.delete("/api/admin/portal-users/{user_id}", tags=["User Access (Admin)"], dependencies=[Depends(require_admin)])
def admin_delete_portal_user(user_id: int):
    if not delete_portal_user(user_id):
        raise HTTPException(status_code=404, detail="Portal user not found.")
    return {"success": True}


# ════════════════════════════════════════════════════════════════════════════
# PLAYWRIGHT SCRAPING ENGINE ENDPOINTS
# ════════════════════════════════════════════════════════════════════════════

SCRAPER_PLATFORMS = [
    {
        "id": "google_maps",
        "name": "Google Maps",
        "icon": "🗺️",
        "status": "ready",
        "badge": "Active Engine",
        "description": "Extract business names, direct phones, verified websites, ratings & geo addresses."
    },
    {
        "id": "indiamart",
        "name": "IndiaMART",
        "icon": "🏭",
        "status": "ready",
        "badge": "Active Engine",
        "description": "B2B wholesale suppliers, manufacturers, GST numbers & verified seller inquiries."
    },
    {
        "id": "instagram",
        "name": "Instagram Business",
        "icon": "📸",
        "status": "ready",
        "badge": "Active Engine",
        "description": "Creator & business bios, public WhatsApp/call buttons, follower count & location tags."
    },
    {
        "id": "justdial",
        "name": "JustDial",
        "icon": "📞",
        "status": "ready",
        "badge": "Active Engine",
        "description": "Local service listings, verified mobile numbers, ratings & operating hours."
    }
]


@app.get("/api/scrape/sources", tags=["Scraping Engine"])
def api_scrape_sources():
    """Return available and upcoming scraping platforms/sources."""
    return {"sources": SCRAPER_PLATFORMS}


class ScrapeStartRequest(BaseModel):
    profile_id: int = 1
    state: Optional[str] = "Delhi"
    pincodes: list[str]
    niches: list[str]
    max_scrolls: int = 3
    rescan_covered: bool = False
    source: Optional[str] = "google_maps"


@app.post("/api/scrape/start", tags=["Scraping Engine"])
def api_start_scrape(body: ScrapeStartRequest, actor: dict = Depends(get_current_actor)):
    """
    Launch Playwright scraper in the background.
    Businesses are parsed with high-speed element clicking and
    saved instantly into Aiven MySQL database without data loss.
    """
    if not actor.get("is_admin") and actor.get("permission") != "extract_and_view":
        raise HTTPException(status_code=403, detail="You do not have permission to extract data.")

    requested_niches = [n.strip() for n in body.niches if n.strip()]
    if not actor.get("is_admin"):
        u = actor["user"]
        allowed_slug = u.get("allowed_profile_slug") or ""
        p = get_profile_by_slug(allowed_slug) if allowed_slug else None
        if not p or p["id"] != body.profile_id:
            raise HTTPException(status_code=403, detail="You can only extract data for your assigned workspace.")
        allowed_niches = u.get("allowed_niches") or []
        if allowed_niches:
            invalid = [n for n in requested_niches if n not in allowed_niches]
            if invalid:
                raise HTTPException(status_code=403, detail=f"Unauthorized niche(s): {', '.join(invalid)}")
            if not requested_niches:
                requested_niches = list(allowed_niches)

    from scrape_manager import start_scraping
    st = (body.state or "Delhi").strip()
    if not st:
        st = "Delhi"
    res = start_scraping(
        profile_id=body.profile_id,
        state=st,
        pincodes=[p.strip() for p in body.pincodes if p.strip()],
        niches=requested_niches,
        max_scrolls=body.max_scrolls,
        rescan_covered=body.rescan_covered,
        source=body.source or "google_maps"
    )
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message"))
    return res


@app.get("/api/scrape/status", tags=["Scraping Engine"], dependencies=[Depends(get_current_actor)])
def api_scrape_status():
    """
    Get live progress, counters, current pincode/niche, and recent items
    for the active or latest scraping job.
    """
    from scrape_manager import get_scrape_status
    return get_scrape_status()


@app.post("/api/scrape/stop", tags=["Scraping Engine"])
def api_scrape_stop(actor: dict = Depends(get_current_actor)):
    """Gracefully request the active scraper to stop."""
    if not actor.get("is_admin") and actor.get("permission") != "extract_and_view":
        raise HTTPException(status_code=403, detail="You do not have permission to stop extraction.")
    from scrape_manager import stop_scraping
    res = stop_scraping()
    return res


@app.get("/api/profiles/{slug}/scrape/session", tags=["Scraping Engine"])
def api_scrape_session(slug: str, profile: dict = Depends(require_profile_key)):
    """Check if there is a saved or interrupted scrape session that can be resumed."""
    from scrape_manager import get_last_session_info
    return get_last_session_info(profile["id"])


@app.post("/api/profiles/{slug}/scrape/resume", tags=["Scraping Engine"])
def api_scrape_resume(slug: str, profile: dict = Depends(require_profile_key)):
    """Resume an interrupted scrape job from where it left off, skipping already covered pincodes."""
    _require_extract_actor(profile)
    from scrape_manager import resume_scraping
    res = resume_scraping(profile["id"])
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message"))
    return res


