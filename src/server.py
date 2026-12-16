import os
import datetime
import io
import json
import pandas as pd
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Body, Request
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
from .batch_processor import process_leads_dataframe, find_col
from .evaluator import evaluate_lead_profile
from .market_intelligence import get_all_curricula_catalog
from .lead_store import (
    init_db, save_evaluated_lead, bulk_save_evaluated_leads,
    find_lead_by_query, get_recent_leads, get_total_leads_count, get_connection,
    fetch_export_rows, get_storage_info, USE_PG, purge_expired, delete_source, enforce_bulk_cap
)
import asyncio
from starlette.concurrency import run_in_threadpool
from .csv_watcher import (
    sync_watched_csv,
    get_watched_csv_status,
    append_lead_to_csv,
    WATCHED_CSV_PATH
)
from .metabase_client import (
    is_metabase_configured,
    fetch_leads_from_metabase,
    fetch_lead_by_email_from_metabase,
    load_metabase_config,
    MetabaseUnavailable,
    fetch_leads_by_emails,
    is_safe_email,
)

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
WEB_DIR = os.path.join(BASE_DIR, 'web')
OUTPUT_DIR = os.path.join(BASE_DIR, 'output')
EXPORT_CSV_PATH = os.path.join(OUTPUT_DIR, 'crm_evaluated_master.csv')

# Initialize SQLite database on startup
init_db()

app = FastAPI(title="Scaler Program Evaluator - Sales Decision Engine")

# Bulk all-batch ingest/evaluation is an offline analysis tool (multi-GB, long-running). It is OFF by default so it
# can never run on a small/free host; enable it only on a machine that has the disk and memory for it.
if os.getenv("ENABLE_BULK_INGEST", "0") == "1" and USE_PG:
    print("ENABLE_BULK_INGEST is not supported with DATABASE_URL (Postgres); it stays off.")
elif os.getenv("ENABLE_BULK_INGEST", "0") == "1":
    from .mb_ingest import router as mb_ingest_router
    app.include_router(mb_ingest_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
async def startup_event():
    # Initial sync from watched CSV
    try:
        res = sync_watched_csv(force=True, memory_cache_ref=CACHED_LEADS)
        print(f">> Watched CSV Initial Sync: {res.get('new_leads_synced', 0)} new leads loaded from {res.get('file_path')}")
    except Exception as e:
        print(f"Warning during initial CSV watcher sync: {e}")
        
    # Start background polling task (checks every 5 seconds for newly added rows)
    async def poll_watched_csv_loop():
        while True:
            await asyncio.sleep(5)
            try:
                sync_res = sync_watched_csv(force=False, memory_cache_ref=CACHED_LEADS)
                new_count = sync_res.get('new_leads_synced', 0)
                if new_count > 0:
                    print(f">> Watched CSV Update Detected: Auto-evaluated and synced {new_count} new leads!")
            except Exception:
                pass
                
    if not os.getenv("VERCEL"):               # a serverless function cannot keep a background loop running
        asyncio.create_task(poll_watched_csv_loop())

@app.get("/health")
@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "service": "scaler-program-evaluator",
        "version": "1.0.0"
    }


@app.get("/api/curriculum-catalog")
async def get_curriculum_catalog_endpoint():
    """Returns the complete official Scaler curriculum track modules catalog."""
    return {
        "status": "success",
        "catalog": get_all_curricula_catalog()
    }

@app.get("/scaler_logo.png")
@app.get("/scaler_logo_full.png")
async def serve_scaler_logo():
    logo_path = os.path.join(WEB_DIR, 'scaler_logo.png')
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/png")
    raise HTTPException(status_code=404, detail="Logo not found")

@app.get("/avatar_male.png")
async def serve_avatar_male():
    avatar_path = os.path.join(WEB_DIR, 'avatar_male.png')
    if os.path.exists(avatar_path):
        return FileResponse(avatar_path, media_type="image/png")
    raise HTTPException(status_code=404, detail="Male avatar not found")

@app.get("/avatar_female.png")
async def serve_avatar_female():
    avatar_path = os.path.join(WEB_DIR, 'avatar_female.png')
    if os.path.exists(avatar_path):
        return FileResponse(avatar_path, media_type="image/png")
    raise HTTPException(status_code=404, detail="Female avatar not found")

# Global in-memory store of uploaded/evaluated leads (Starts 100% EMPTY)
CACHED_LEADS = []
CACHED_DF = None

class SingleLeadInput(BaseModel):
    name: Optional[str] = ""
    email: Optional[str] = ""
    phone: Optional[str] = ""
    role: str
    experience: str
    education: Optional[str] = "Graduated / Degree"
    company_type: Optional[str] = ""
    previous_org: Optional[str] = ""
    previous_org_year: Optional[str] = ""
    program: Optional[str] = "Academy"
    set_score: Optional[str] = None
    set_status: Optional[str] = None
    sat_score: Optional[str] = "N/A"
    sat_status: Optional[str] = "SET Not Attempted"

class CRMWebhookLead(BaseModel):
    lead_id: Optional[str] = None   # the CRM's own lead id, if it sends one
    name: Optional[str] = ""
    email: str
    phone: Optional[str] = ""
    role: Optional[str] = ""
    experience: Optional[str] = ""
    education: Optional[str] = "Graduated / Degree"
    company_type: Optional[str] = ""
    previous_org: Optional[str] = ""
    program: Optional[str] = "Academy"
    event_name: Optional[str] = "Direct CRM Inbound Registration"
    attended: Optional[str] = "Attended"
    duration: Optional[str] = "N/A"
    set_score: Optional[str] = None
    set_status: Optional[str] = None
    sat_score: Optional[str] = "N/A"
    sat_status: Optional[str] = "SET Attempted"
    channel: Optional[str] = "CRM Webhook / Inbound"

@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_path = os.path.join(WEB_DIR, 'index.html')
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="Frontend UI not found")
    with open(index_path, 'r', encoding='utf-8') as f:
        return HTMLResponse(
            content=f.read(),
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )


# ---------------------------------------------------------------------------------------------
# Bulk upload guardrails (enforced on the server; the browser checks are only a convenience)
# ---------------------------------------------------------------------------------------------
MAX_UPLOAD_ROWS = int(os.getenv("MAX_UPLOAD_ROWS", "10000"))   # ~180 MB peak RAM at 10k rows (measured); 50k rows exceeds 512 MB
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
# On Vercel every request is a short-lived function: no background threads, nothing kept in memory between requests, and
# responses are capped at about 4.5 MB. So an email-only upload is sent in small batches by the page, and the results are
# read back from the database in small pages.
SERVERLESS = bool(os.getenv("VERCEL"))
BATCHED_LOOKUP = SERVERLESS or os.getenv("BATCHED_EMAIL_LOOKUP", "0") == "1"
EMAIL_BATCH_SIZE = int(os.getenv("EMAIL_BATCH_SIZE", "200"))
EMAIL_BATCH_MAX = 500
LEADS_PAGE_MAX = int(os.getenv("LEADS_PAGE_MAX", "200" if SERVERLESS else "1000"))   # a stored lead is about 12 KB, so 200 is about 2.5 MB

# Per-upload isolation: with batched lookups (Vercel, or BATCHED_EMAIL_LOOKUP=1) every upload gets its own random label,
# so two people uploading at once never overwrite each other. A browser only sees the upload whose label it holds.
ISOLATED_UPLOADS = BATCHED_LOOKUP
import re as _re
_SOURCE_RE = _re.compile(r"^(CSV|CSV \(Metabase lookup\)): [\w .()\-]{1,120} #[0-9a-f]{12}$")   # only characters _new_upload_source can produce


def _new_upload_source(kind: str, filename) -> str:
    import uuid as _uuid
    name = _re.sub(r"[^\w .()\-]+", "_", str(filename or "upload"))[:120].strip() or "upload"
    return f"{kind}: {name} #{_uuid.uuid4().hex[:12]}"


def _valid_upload_source(source) -> str:
    """Returns the label when it has exactly the format this server hands out, else an empty string."""
    return source if isinstance(source, str) and _SOURCE_RE.match(source) else ""
_REQUIRED_UPLOAD_COLUMNS = {
    'email': ['email', 'email id', 'lead email', 'contact email'],
    'role': ['role', 'current role', 'designation', 'job title', 'title', 'current designation', 'profile'],
}
_EXPERIENCE_COLUMNS = ['experience', 'yoe', 'total experience', 'work experience', 'total work experience', 'years of experience', 'exp']


def _validate_upload_structure(df: pd.DataFrame) -> pd.DataFrame:
    """Drops fully empty rows, then enforces the row limit and the required columns. Raises HTTPException(400)."""
    df = df.dropna(how="all")
    if len(df) == 0:
        raise HTTPException(status_code=400, detail="The file has no data rows.")
    if len(df) > MAX_UPLOAD_ROWS:
        raise HTTPException(
            status_code=400,
            detail=(f"The file has {len(df):,} rows, which is more than the {MAX_UPLOAD_ROWS:,}-row limit per upload. "
                    f"Please split it into files of up to {MAX_UPLOAD_ROWS:,} rows."),
        )
    if find_col(df, _REQUIRED_UPLOAD_COLUMNS['email']) is None:
        found = ", ".join(str(c) for c in list(df.columns)[:15])
        raise HTTPException(
            status_code=400,
            detail=f"Missing required column: email. Columns found in your file: {found}.",
        )
    return df


def _count(n: int, singular: str, plural: Optional[str] = None) -> str:
    return f"{n:,} {singular if n == 1 else (plural or singular + 's')}"


def _upload_warning_counts(df: pd.DataFrame, stats: Optional[dict] = None) -> dict:
    """Counts behind the non-blocking data-quality notes (kept separate so a file sent in parts can add them up)."""
    counts = {}
    role_col = find_col(df, _REQUIRED_UPLOAD_COLUMNS['role'])
    exp_col = find_col(df, _EXPERIENCE_COLUMNS)
    if stats:
        counts["rows_without_email"] = int(stats.get("no_email", 0))
        counts["duplicate_emails"] = int(stats.get("duplicates", 0))
    if role_col is not None:
        counts["missing_role"] = int(df[role_col].astype(str).str.strip().str.lower().isin(["", "nan", "none", "null"]).sum())
    if exp_col is not None:
        raw = df[exp_col].astype(str).str.strip()
        plain = raw[raw.str.fullmatch(r"\d+(\.\d+)?")]
        counts["experience_read_as_months"] = int(((plain.astype(float) >= 6) & (plain.astype(float) <= 480)).sum()) if len(plain) else 0
    return counts


def _warnings_from_counts(counts: dict) -> list:
    warnings = []
    n = counts.get("rows_without_email", 0)
    if n:
        warnings.append({"code": "rows_without_email", "count": n,
                         "message": f"{_count(n, 'row')} without an email {'was' if n == 1 else 'were'} skipped. Leads are identified by their email."})
    n = counts.get("duplicate_emails", 0)
    if n:
        warnings.append({"code": "duplicate_emails", "count": n,
                         "message": f"{_count(n, 'duplicate email')} {'was' if n == 1 else 'were'} merged. Only the last row for each email is kept."})
    n = counts.get("missing_role", 0)
    if n:
        warnings.append({"code": "missing_role", "count": n,
                         "message": f"{_count(n, 'row')} {'has' if n == 1 else 'have'} no role, so the recommendation for {'it' if n == 1 else 'them'} is low confidence."})
    n = counts.get("experience_read_as_months", 0)
    if n:
        warnings.append({"code": "experience_read_as_months", "count": n,
                         "message": (f"{_count(n, 'row')} {'has' if n == 1 else 'have'} experience written as a plain number of 6 or more, "
                                     f"which is read as months (for example, 8 is 8 months). Write 8 years if you mean years.")})
    return warnings


def _upload_warnings(df: pd.DataFrame, stats: Optional[dict] = None) -> list:
    """Non-blocking data-quality notes about the uploaded file, shown to the user after evaluation."""
    return _warnings_from_counts(_upload_warning_counts(df, stats))


UPLOAD_CHUNK_ROWS = int(os.getenv("UPLOAD_CHUNK_ROWS", "1000"))
UPLOAD_DISPLAY_LEADS = int(os.getenv("UPLOAD_DISPLAY_LEADS", "2000"))


def _evaluate_upload_in_chunks(df: pd.DataFrame, source_label: str, replace_first: bool = True, display_cap: int = None):
    """Evaluates the dataframe chunk by chunk, saving each chunk to SQLite and keeping only the first few leads."""
    display, total = [], len(df)
    for start in range(0, total, UPLOAD_CHUNK_ROWS):
        part = df.iloc[start:start + UPLOAD_CHUNK_ROWS].reset_index(drop=True)
        evaluated, _ = process_leads_dataframe(part, include_export_df=False, index_offset=start)
        for r in evaluated:
            r['source'] = source_label
        try:
            # the first chunk clears the previous upload; later chunks append
            bulk_save_evaluated_leads(evaluated, source=source_label, replace_existing=(replace_first and start == 0))
        except Exception as db_err:
            print(f"Warning during SQLite persistence: {db_err}")
        cap_n = UPLOAD_DISPLAY_LEADS if display_cap is None else display_cap
        if len(display) < cap_n:
            display.extend(evaluated[:cap_n - len(display)])
        del evaluated, part
    return display, total


# ---------------------------------------------------------------------------------------------------------------
# Email-only uploads: the lead details are fetched from Metabase (background job with progress)
# ---------------------------------------------------------------------------------------------------------------
import threading
import time as _time
import uuid

EMAIL_LOOKUP_CHUNK = int(os.getenv("EMAIL_LOOKUP_CHUNK", "2000"))
_EMAIL_JOBS: dict = {}
_EMAIL_JOBS_LOCK = threading.Lock()


def _email_lookup_warnings(stats: dict, invalid_count: int, not_found: list) -> list:
    warnings = []
    if stats.get("no_email"):
        warnings.append({"code": "rows_without_email", "count": stats["no_email"],
                         "message": f"{_count(stats['no_email'], 'row')} without an email {'was' if stats['no_email'] == 1 else 'were'} skipped."})
    if stats.get("duplicates"):
        warnings.append({"code": "duplicate_emails", "count": stats["duplicates"],
                         "message": f"{_count(stats['duplicates'], 'duplicate email')} {'was' if stats['duplicates'] == 1 else 'were'} merged."})
    if invalid_count:
        warnings.append({"code": "invalid_emails", "count": invalid_count,
                         "message": f"{_count(invalid_count, 'value')} in the email column {'is' if invalid_count == 1 else 'are'} not a valid email address and {'was' if invalid_count == 1 else 'were'} skipped."})
    if not_found:
        sample = ", ".join(not_found[:5]) + (" and more" if len(not_found) > 5 else "")
        warnings.append({"code": "emails_not_found", "count": len(not_found),
                         "message": f"{_count(len(not_found), 'email')} {'was' if len(not_found) == 1 else 'were'} not found in Metabase, so there is no recommendation for {'it' if len(not_found) == 1 else 'them'}: {sample}."})
    return warnings


def _run_email_lookup_job(job_id: str, emails: list, filename: str, stats: dict):
    """Looks every email up in Metabase, evaluates the leads found, and stores the result in the job."""
    global CACHED_LEADS

    def update(**kw):
        with _EMAIL_JOBS_LOCK:
            _EMAIL_JOBS[job_id].update(kw)

    try:
        invalid = [e for e in emails if not is_safe_email(e)]
        valid = [e for e in emails if is_safe_email(e)]
        frames = []
        for i in range(0, len(valid), EMAIL_LOOKUP_CHUNK):
            chunk = valid[i:i + EMAIL_LOOKUP_CHUNK]
            update(message=f"Looking up emails in Metabase: {min(i + len(chunk), len(valid)):,} of {len(valid):,}")
            part = fetch_leads_by_emails(chunk, chunk_size=EMAIL_LOOKUP_CHUNK)
            if len(part):
                frames.append(part)
            update(done=min(i + len(chunk), len(valid)))
        found = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        if len(found) == 0:
            update(status="error", detail="None of the emails were found in Metabase, so there is nothing to recommend.")
            return
        # keep the order of the uploaded file
        order = {e: n for n, e in enumerate(valid)}
        found["_order"] = found["email"].astype(str).str.strip().str.lower().map(order)
        found = found.sort_values("_order").drop(columns=["_order"]).reset_index(drop=True)
        found_set = set(found["email"].astype(str).str.strip().str.lower())
        not_found = [e for e in valid if e not in found_set]

        update(message=f"Evaluating {len(found):,} leads")
        display, total = _evaluate_upload_in_chunks(found, f"CSV (Metabase lookup): {filename}")
        CACHED_LEADS = display

        warnings = _email_lookup_warnings(stats, len(invalid), not_found)
        result = {
            "status": "success", "mode": "email_lookup", "filename": filename, "total": total, "displayed": len(display),
            "leads": display, "warnings": warnings, "limits": {"max_rows": MAX_UPLOAD_ROWS, "max_mb": MAX_UPLOAD_MB},
        }
        update(status="success", result=result, done=len(valid), message="Done")
    except Exception as e:
        import traceback
        traceback.print_exc()
        update(status="error", detail=f"Metabase lookup failed: {str(e)[:300]}")


def _start_email_lookup_job(emails: list, filename: str, stats: dict) -> dict:
    if not is_metabase_configured():
        raise HTTPException(status_code=400, detail="A file with only emails needs Metabase to look the leads up, but Metabase is not configured.")
    with _EMAIL_JOBS_LOCK:
        # forget finished jobs older than 30 minutes; allow one running lookup at a time
        for jid in [k for k, v in _EMAIL_JOBS.items() if _time.time() - v["started"] > 1800]:
            _EMAIL_JOBS.pop(jid, None)
        if any(v["status"] == "processing" for v in _EMAIL_JOBS.values()):
            raise HTTPException(status_code=409, detail="Another email lookup is still running. Please wait for it to finish.")
        job_id = uuid.uuid4().hex
        _EMAIL_JOBS[job_id] = {"status": "processing", "done": 0, "total": sum(1 for e in emails if is_safe_email(e)), "message": "Starting", "started": _time.time()}
    threading.Thread(target=_run_email_lookup_job, args=(job_id, emails, filename, stats), daemon=True).start()
    return {"status": "processing", "mode": "email_lookup", "job_id": job_id, "total": sum(1 for e in emails if is_safe_email(e))}


def _prepare_email_batches(emails: list, filename: str, stats: dict) -> dict:
    """Serverless flow: hand the page the clean email list; the page sends it back in small batches."""
    if not is_metabase_configured():
        raise HTTPException(status_code=400, detail="A file with only emails needs Metabase to look the leads up, but Metabase is not configured.")
    valid = [e for e in emails if is_safe_email(e)]
    invalid = [e for e in emails if not is_safe_email(e)]
    return {"status": "batches", "mode": "email_lookup_batches", "filename": filename, "total": len(valid),
            "source": _new_upload_source("CSV (Metabase lookup)", filename),
            "batch_size": EMAIL_BATCH_SIZE, "emails": valid, "invalid_count": len(invalid), "stats": stats}


def _email_source(filename: str) -> str:
    return f"CSV (Metabase lookup): {str(filename or 'upload')[:200]}"


@app.post("/api/lookup-batch")
async def lookup_batch(payload: dict = Body(...)):
    """One batch of an email-only upload: look the emails up in Metabase, evaluate them and store them. Returns counts only."""
    if not is_metabase_configured():
        raise HTTPException(status_code=400, detail="Metabase is not configured.")
    raw = payload.get("emails") or []
    if not isinstance(raw, list) or len(raw) > EMAIL_BATCH_MAX:
        raise HTTPException(status_code=400, detail=f"Send at most {EMAIL_BATCH_MAX} emails per batch.")
    valid = [e for e in (str(x).strip().lower() for x in raw) if is_safe_email(e)]
    first = bool(payload.get("first"))
    if ISOLATED_UPLOADS:
        source = _valid_upload_source(payload.get("source"))
        if not source:
            raise HTTPException(status_code=400, detail="This page is out of date. Please refresh it and upload the file again.")
    else:
        source = _email_source(payload.get("filename"))
    try:
        offset = max(0, int(payload.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0

    def work():
        found_set, saved = set(), 0
        if ISOLATED_UPLOADS and first:
            delete_source(source)                       # a retried first batch starts clean
        part = fetch_leads_by_emails(valid, chunk_size=max(1, len(valid))) if valid else pd.DataFrame()
        if len(part):
            order = {e: n for n, e in enumerate(valid)}
            part["_order"] = part["email"].astype(str).str.strip().str.lower().map(order)
            part = part.sort_values("_order").drop(columns=["_order"]).reset_index(drop=True)
            found_set = set(part["email"].astype(str).str.strip().str.lower())
            evaluated, _ = process_leads_dataframe(part, include_export_df=False, index_offset=offset)
            for r in evaluated:
                r["source"] = source
            saved = bulk_save_evaluated_leads(evaluated, source=source, replace_existing=(first and not ISOLATED_UPLOADS))
        elif first and not ISOLATED_UPLOADS:
            bulk_save_evaluated_leads([], source=source, replace_existing=True)    # the first batch clears the previous upload
        return found_set, saved

    try:
        found_set, saved = await run_in_threadpool(work)
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=502, detail=f"Metabase lookup failed: {str(e)[:300]}")
    return {"status": "success", "requested": len(raw), "valid": len(valid), "found": len(found_set),
            "not_found": [e for e in valid if e not in found_set]}


@app.post("/api/lookup-batch/finish")
async def lookup_batch_finish(payload: dict = Body(...)):
    """After the last batch: totals, warnings and the first page of results, in the same shape as the background-job result."""
    if ISOLATED_UPLOADS:
        source = _valid_upload_source(payload.get("source"))
        if not source:
            raise HTTPException(status_code=400, detail="This page is out of date. Please refresh it and upload the file again.")
    else:
        source = _email_source(payload.get("filename"))
    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
    not_found = [str(e) for e in (payload.get("not_found") or [])][:20000]
    total = get_total_leads_count(source)
    if total == 0:
        return {"status": "error", "detail": "None of the emails were found in Metabase, so there is nothing to recommend."}
    if ISOLATED_UPLOADS:
        old = _valid_upload_source(payload.get("replaces"))
        if old and old != source:
            delete_source(old)                          # this person's previous upload, removed only after this one succeeded
        enforce_bulk_cap(keep_source=source)
    page = get_recent_leads(limit=LEADS_PAGE_MAX, offset=0, source=source)
    return {"status": "success", "mode": "email_lookup", "filename": payload.get("filename"), "source": source,
            "total": total, "displayed": len(page), "leads": page,
            "warnings": _email_lookup_warnings(stats, int(payload.get("invalid_count") or 0), not_found),
            "limits": {"max_rows": MAX_UPLOAD_ROWS, "max_mb": MAX_UPLOAD_MB}}


@app.get("/api/storage/status")
def storage_status():
    return {**get_storage_info(), "chunked_upload": ISOLATED_UPLOADS, "max_rows": MAX_UPLOAD_ROWS}


@app.post("/api/upload-abort")
async def upload_abort(payload: dict = Body(...)):
    """The page calls this when an upload stops half way, so the rows saved so far are removed. Needs the upload's own label."""
    source = _valid_upload_source(payload.get("source"))
    if not ISOLATED_UPLOADS or not source:
        return {"status": "ignored", "removed": 0}
    return {"status": "success", "removed": await run_in_threadpool(delete_source, source)}


@app.api_route("/api/maintenance/purge", methods=["GET", "POST"])
def maintenance_purge(request: Request):
    """Deletes saved leads past the retention period. Meant for a daily scheduled call (a Vercel cron job sends
    'Authorization: Bearer <CRON_SECRET>'). Switched off until the CRON_SECRET environment variable is set."""
    import hmac
    secret = os.getenv("CRON_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Scheduled clean-up is not set up (CRON_SECRET is not set).")
    sent = request.headers.get("authorization", "")
    if not hmac.compare_digest(sent.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(status_code=401, detail="Not authorised.")
    result = purge_expired(force=True)
    return {"status": "success", "retention_enabled": result is not None, "deleted": result}


@app.get("/api/upload-job/{job_id}")
def upload_job_status(job_id: str):
    with _EMAIL_JOBS_LOCK:
        job = _EMAIL_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Unknown or expired lookup.")
        if job["status"] == "success":
            return _EMAIL_JOBS.pop(job_id)["result"]       # delivered once, then forgotten
        if job["status"] == "error":
            detail = job.get("detail", "Lookup failed.")
            _EMAIL_JOBS.pop(job_id, None)
            return {"status": "error", "detail": detail}
        return {"status": "processing", "done": job["done"], "total": job["total"], "message": job["message"]}


def _gunzip_limited(data: bytes, limit: int) -> bytes:
    """Unpacks a gzip upload, refusing anything that grows past `limit` bytes (guards against a decompression bomb)."""
    import zlib
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data, limit + 1)
    except zlib.error:
        raise HTTPException(status_code=400, detail="The compressed file could not be read. Please upload the original CSV.")
    if len(out) > limit or d.unconsumed_tail:
        raise HTTPException(status_code=413, detail=f"The file is larger than {MAX_UPLOAD_MB} MB once unpacked.")
    return out


def _explain_csv_error(e, rows_before=0, part=-1, parts=0):
    """Plain-words reason a CSV could not be read, with the row number when the parser gives one."""
    msg = str(e)
    where = ""
    m = _re.search(r"Expected (\d+) fields in line (\d+), saw (\d+)", msg)
    if m:
        exp_n, line_n, saw_n = int(m.group(1)), int(m.group(2)), int(m.group(3))
        row = rows_before + max(1, line_n - 1)             # line 1 is the header
        where = f" (part {part + 1} of {parts})" if parts > 1 else ""
        return (f"Row {row:,} of the file{where} has {saw_n} columns but the header has {exp_n}. "
                f"A text cell probably contains a comma or a line break that is not inside quotes. Fix that row, or re-export the file as CSV from Excel, and upload it again.")
    if "EOF inside string" in msg or "unexpected end of data" in msg.lower():
        return ("A text cell opens a double quote that is never closed, so the rest of the file is read as one cell. "
                "Look for a stray \" character, fix it, and upload again.")
    if type(e).__name__ == "EmptyDataError" or "No columns to parse" in msg:
        return "The file is empty or has no header row. The first line must be the column names, including email."
    return f"The file could not be read as CSV ({msg[:160]})."


@app.post("/api/upload-csv")
async def upload_csv(file: UploadFile = File(...), replaces: str = Form(""), part: int = Form(-1), parts: int = Form(0),
                     upload: str = Form(""), carry: str = Form("")):
    """
    Accepts user-uploaded CSV, evaluates all rows dynamically, stores in database, and returns evaluated leads.
    Includes multi-encoding fallback and memory protection.
    """
    global CACHED_LEADS, CACHED_DF
    try:
        contents = await file.read()
        display_name = file.filename or 'upload'
        if len(contents) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"File is {len(contents) / (1024 * 1024):.1f} MB, which exceeds the {MAX_UPLOAD_MB} MB limit.")
        if contents[:2] == b"\x1f\x8b":       # the page compresses large CSVs so they fit a serverless host's request limit
            contents = await run_in_threadpool(_gunzip_limited, contents, MAX_UPLOAD_MB * 1024 * 1024)
            if display_name.lower().endswith(".gz"):
                display_name = display_name[:-3]
        df = None
        fname = display_name.lower()
        if fname.endswith(('.xlsx', '.xls')):
            try:
                df = pd.read_excel(io.BytesIO(contents))
            except Exception as e_xl:
                print(f"Excel read error: {e_xl}")

        csv_err = None
        if df is None:
            encodings = ['utf-8', 'utf-8-sig', 'latin-1', 'cp1252']
            if contents[:2] in (b"\xff\xfe", b"\xfe\xff"):         # Excel's "Unicode Text" export
                encodings = ['utf-16'] + encodings
            for enc in encodings:
                try:
                    df = pd.read_csv(io.BytesIO(contents), encoding=enc, low_memory=False)
                    break
                except UnicodeDecodeError:
                    continue
                except Exception as e_csv:
                    csv_err = csv_err or e_csv                 # a real parse error, not just the wrong encoding
                    continue

        if df is None:
            try:
                df = pd.read_csv(io.BytesIO(contents), encoding='latin-1', sep=None, engine='python')
            except Exception:
                try:
                    df = pd.read_excel(io.BytesIO(contents))
                except Exception as final_e:
                    if csv_err is not None and not fname.endswith(('.xlsx', '.xls')):
                        try: rows_before = int((json.loads(carry or "{}") or {}).get("_rows", 0)) if part > 0 else 0
                        except Exception: rows_before = 0
                        raise ValueError(_explain_csv_error(csv_err, rows_before, part, parts))
                    raise ValueError(f"Could not parse file as CSV or Excel: {final_e}")
        
        df = _validate_upload_structure(df)
        # Leads are identified by their real email only: drop rows without one, merge duplicates (keep the last row).
        email_col = find_col(df, _REQUIRED_UPLOAD_COLUMNS['email'])
        norm = df[email_col].astype(str).str.strip().str.lower()
        has_email = ~norm.isin(["", "nan", "none", "null"])
        stats = {"no_email": int((~has_email).sum())}
        df = df[has_email].copy()
        df[email_col] = norm[has_email]
        stats["duplicates"] = int(df.duplicated(subset=[email_col], keep="last").sum())
        df = df.drop_duplicates(subset=[email_col], keep="last").reset_index(drop=True)
        if len(df) == 0:
            raise HTTPException(status_code=400, detail="No rows with an email were found. Leads are identified by their real email.")
        if find_col(df, _REQUIRED_UPLOAD_COLUMNS['role']) is None:
            # No role column: the file only identifies leads, so fetch each lead's details from Metabase and recommend for those.
            if BATCHED_LOOKUP:
                return _prepare_email_batches(df[email_col].tolist(), display_name, stats)
            return _start_email_lookup_job(df[email_col].tolist(), display_name, stats)
        part_counts = _upload_warning_counts(df, stats)
        part_counts["_rows"] = len(df)          # rows sent in this part, so duplicates that straddle two parts can be counted
        upload_warnings = _warnings_from_counts(part_counts)
        del contents
        in_parts = part >= 0
        if in_parts and not (1 <= parts <= 500 and part < parts):
            raise HTTPException(status_code=400, detail="This page is out of date. Please refresh it and upload the file again.")
        if in_parts and not ISOLATED_UPLOADS:
            raise HTTPException(status_code=400, detail="Sending a file in parts is not supported on this server. Upload the whole file.")
        if in_parts and part > 0:
            source_label = _valid_upload_source(upload)
            if not source_label:
                raise HTTPException(status_code=400, detail="This page is out of date. Please refresh it and upload the file again.")
        else:
            source_label = _new_upload_source("CSV", display_name) if ISOLATED_UPLOADS else f"CSV: {display_name}"
        old_source = _valid_upload_source(replaces) if (ISOLATED_UPLOADS and (not in_parts or part == parts - 1)) else ""
        # Evaluate + store in chunks so peak memory stays small (a full 10,000-lead result set is ~400 MB in Python
        # objects, which would not fit a 512 MB instance). Runs in a worker thread so other users are not blocked.
        display_leads, total_count = await run_in_threadpool(
            _evaluate_upload_in_chunks, df, source_label, not ISOLATED_UPLOADS,
            LEADS_PAGE_MAX if ISOLATED_UPLOADS else None)
        if in_parts:
            saved_so_far = get_total_leads_count(source_label)
            if saved_so_far > MAX_UPLOAD_ROWS:          # the row limit applies to the whole file, not to each part
                await run_in_threadpool(delete_source, source_label)
                raise HTTPException(status_code=400, detail=f"The file has more than {MAX_UPLOAD_ROWS:,} rows. Please split it into smaller files.")
        if in_parts and part < parts - 1:
            # a middle part of a larger file: report what was saved and the counts for the data-quality notes
            return {"status": "part", "source": source_label, "part": part, "saved": total_count, "counts": part_counts}
        if old_source and old_source != source_label:
            await run_in_threadpool(delete_source, old_source)      # this person's previous upload, removed only after this one succeeded
        if ISOLATED_UPLOADS:
            await run_in_threadpool(enforce_bulk_cap, source_label)
        if in_parts:
            # last part: the totals, the first page and the data-quality notes cover the whole file
            try:
                carried = json.loads(carry) if carry else {}
                carried = {str(k): int(v) for k, v in carried.items()} if isinstance(carried, dict) else {}
            except (ValueError, TypeError):
                carried = {}
            merged = {k: carried.get(k, 0) + part_counts.get(k, 0) for k in set(carried) | set(part_counts)}
            total_count = get_total_leads_count(source_label)
            merged["duplicate_emails"] = merged.get("duplicate_emails", 0) + max(0, merged.get("_rows", 0) - total_count)
            upload_warnings = _warnings_from_counts(merged)
            display_leads = get_recent_leads(limit=LEADS_PAGE_MAX, offset=0, source=source_label)
        del df
        import gc
        gc.collect()

        # Only the first UPLOAD_DISPLAY_LEADS are kept in memory / returned; the page streams the rest from SQLite.
        if not ISOLATED_UPLOADS:
            CACHED_LEADS = display_leads
        initial_leads = display_leads

        return {
            "status": "success",
            "filename": display_name,
            "source": source_label if ISOLATED_UPLOADS else "",
            "total": total_count,
            "displayed": len(initial_leads),
            "leads": initial_leads,
            "warnings": upload_warnings,
            "limits": {"max_rows": MAX_UPLOAD_ROWS, "max_mb": MAX_UPLOAD_MB},
            "curriculum_catalog": get_all_curricula_catalog()
        }
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=400, detail=f"Failed to process CSV: {str(e)}")


@app.get("/api/leads/more")
async def get_more_leads(offset: int = 0, limit: int = 1000, source: str = ""):
    """
    Progressive chunked loader: Fetches the next batch of evaluated leads.
    Serves from memory cache if populated, else falls back to SQLite.
    """
    global CACHED_LEADS
    limit = max(1, min(limit, LEADS_PAGE_MAX))   # small pages keep memory flat on a 512 MB instance (and under Vercel's response cap)
    if ISOLATED_UPLOADS:
        source = _valid_upload_source(source)
        if not source:                                   # no label, no results: a browser only sees its own upload
            return {"status": "success", "offset": offset, "limit": limit, "total": 0, "returned": 0, "leads": []}
    if CACHED_LEADS and not ISOLATED_UPLOADS and not source and len(CACHED_LEADS) > offset:
        leads_slice = CACHED_LEADS[offset:offset + limit]
        return {
            "status": "success",
            "offset": offset,
            "limit": limit,
            "total": len(CACHED_LEADS),
            "returned": len(leads_slice),
            "leads": leads_slice
        }

    total = get_total_leads_count(source or None)
    leads = get_recent_leads(limit=limit, offset=offset, source=source or None)
    return {
        "status": "success",
        "offset": offset,
        "limit": limit,
        "total": total,
        "returned": len(leads),
        "leads": leads
    }


@app.post("/api/crm/webhook")
async def crm_webhook(lead: CRMWebhookLead):
    """
    Dynamic Inbound CRM Webhook: Receives a new lead from Salesforce / HubSpot / LeadSquared in real time,
    evaluates program recommendation + track + duration + academic eligibility, captures touchpoints,
    saves to SQLite, and returns full dossier.
    """
    global CACHED_LEADS
    import time
    lead_dict = {
        'name': lead.name or "",
        'email': lead.email,
        'phone': lead.phone or "",
        'role': lead.role or "",
        'experience': lead.experience or "",
        'education': lead.education or "Graduated / Degree",
        'company type': lead.company_type or "",
        'previous org name': lead.previous_org or "",
        'program': lead.program or "Academy",
        'set_score': lead.set_score or lead.sat_score or "N/A",
        'set_status': (lead.set_status or lead.sat_status or "SET Not Attempted").replace('SAT', 'SET').replace('sat', 'set'),
        'sat_score': lead.set_score or lead.sat_score or "N/A",
        'sat_status': (lead.set_status or lead.sat_status or "SET Not Attempted").replace('SAT', 'SET').replace('sat', 'set')
    }
    
    real_id = (lead.lead_id or "").strip() or (lead.email or "").strip().lower()
    if not real_id:
        raise HTTPException(status_code=400, detail="A lead id or an email is required; identifiers are never generated.")
    eval_res = evaluate_lead_profile(lead_dict)
    eval_res['lead_id'] = (lead.lead_id or "").strip()
    eval_res['_uid'] = real_id
    
    touchpoint_dict = {
        'summary': f"{lead.attended} - {lead.event_name[:40]}",
        'event_name': lead.event_name,
        'attended': lead.attended,
        'duration': lead.duration,
        'sat_status': lead_dict['sat_status'],
        'sat_score': lead_dict['sat_score'],
        'set_status': lead_dict['set_status'],
        'set_score': lead_dict['set_score'],
        'channel': lead.channel,
        'campaign': "Live CRM Inbound",
        'platform': "Web / CRM API",
        'geography': "Not available",
        'signup_date': datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        'lead_score': "Not available",
        'landing_page': "Not available"
    }
    eval_res['touchpoints'] = touchpoint_dict
    
    # Save to SQLite database for instant search
    save_evaluated_lead(eval_res, source="CRM_WEBHOOK")
    
    # Prepend to memory cache so UI live updates
    CACHED_LEADS.insert(0, eval_res)
    
    return {
        "status": "success",
        "message": "Lead ingested, evaluated, and indexed successfully",
        "lead": eval_res
    }

@app.post("/api/evaluate-single")
async def evaluate_single(lead_input: SingleLeadInput):
    """
    Evaluates a single lead entered directly by the sales counselor on the UI.
    """
    global CACHED_LEADS, CACHED_DF
    single_set_status = (lead_input.set_status or lead_input.sat_status or "SET Not Attempted").replace('SAT', 'SET').replace('sat', 'set')
    single_set_score = lead_input.set_score or lead_input.sat_score or "N/A"
    lead_dict = {
        'name': lead_input.name or "",
        'email': (lead_input.email or "").strip(),
        'phone': lead_input.phone or "",
        'role': lead_input.role,
        'experience': lead_input.experience,
        'education': lead_input.education or "Graduated / Degree",
        'company type': lead_input.company_type or "",
        'previous org name': lead_input.previous_org or "",
        'previous org year': lead_input.previous_org_year or "",
        'program': lead_input.program or "Academy",
        'set_score': single_set_score,
        'set_status': single_set_status,
        'sat_score': single_set_score,
        'sat_status': single_set_status
    }
    
    eval_res = evaluate_lead_profile(lead_dict)
    manual_email = (lead_input.email or "").strip().lower()
    eval_res['lead_id'] = ""
    eval_res['_uid'] = manual_email   # empty when no email was typed: the result is shown but not stored
    
    touchpoint_dict = {
        'summary': "Manual Counselor Ingestion",
        'event_name': "Direct Counselor Intake",
        'attended': "Phone Inbound",
        'duration': "N/A",
        'sat_status': single_set_status,
        'sat_score': single_set_score,
        'set_status': single_set_status,
        'set_score': single_set_score,
        'channel': "Sales Inbound Desk",
        'campaign': "Direct Counselor Inquiry",
        'platform': "Counselor Console",
        'geography': "Not available",
        'signup_date': datetime.datetime.utcnow().strftime("%Y-%m-%d"),
        'lead_score': "Not available",
        'landing_page': "Not available"
    }
    eval_res['touchpoints'] = touchpoint_dict

    if manual_email:   # without a real identifier nothing is saved or cached
        save_evaluated_lead(eval_res, source="MANUAL_INTAKE")
        CACHED_LEADS.insert(0, eval_res)
    
    return {
        "status": "success",
        "lead": eval_res
    }

@app.get("/api/lookup")
async def lookup_lead(q: str, scope: Optional[str] = None):
    """
    Looks up a lead by email, phone, name, or lead ID.
    When scope='mis', it strictly queries Marketing MIS / Metabase / live CRM lookups
    and isolates from bulk CSV upload data.
    """
    global CACHED_LEADS
    q_clean = q.strip().lower()
    is_mis_only = (scope == "mis")
    
    # 1. Pure On-Demand: When searching by email for Marketing MIS, query Metabase live directly
    if is_mis_only:
        try:
            mb_row = await run_in_threadpool(fetch_lead_by_email_from_metabase, q_clean)
            if mb_row:
                mb_email = str(mb_row.get('email') or mb_row.get('Email') or q_clean).strip().lower()
                mb_org = mb_row.get('orgname') or mb_row.get('previous org name') or ''
                mb_role = mb_row.get('role') or mb_row.get('Role') or ''
                raw_mb_exp = mb_row.get('experience') if mb_row.get('experience') is not None else mb_row.get('Experience')
                if raw_mb_exp is not None and str(raw_mb_exp).strip() not in ['', 'None', 'nan', 'null']:
                    mb_exp_clean = str(raw_mb_exp).strip()
                    try:
                        exp_num = float(mb_exp_clean)
                        # In Metabase temp.marketing_mis, the experience column is stored as total MONTHS
                        # (Common multiples: 6, 12, 18, 24, 30, 36, 48, 60, 72, 84, 96, 108, 120, etc.)
                        # Values >= 6 are treated as months unless they are an unrealistic number (> 480 mos = 40 yrs)
                        if 6.0 <= exp_num <= 480.0:
                            years_val = round(exp_num / 12.0, 1)
                            mb_exp = f"{int(years_val) if years_val.is_integer() else years_val} yrs ({int(exp_num)} mos)"
                        elif exp_num > 480.0:
                            # Garbled number in MIS (e.g. phone number or timestamp passed into exp)
                            mb_exp = "Not Specified"
                        elif 0.0 < exp_num < 6.0:
                            # 1 to 5: could be months or years; express clearly
                            mb_exp = f"{int(exp_num) if exp_num.is_integer() else exp_num} yrs"
                        else:
                            mb_exp = "0 years"
                    except ValueError:
                        mb_exp = mb_exp_clean
                else:
                    mb_exp = ''
                mb_comp = mb_row.get('company_type') or mb_row.get('Company Type') or ''

                normalized_lead = {
                    'name': mb_row.get('name') or mb_row.get('Name') or '',
                    'email': mb_email,
                    'phone': str(mb_row.get('phone') or mb_row.get('Phone') or 'N/A'),
                    'role': mb_role,
                    'experience': mb_exp,
                    'education': mb_row.get('education') or mb_row.get('Education') or 'Graduated / Degree',
                    'education_missing': not (mb_row.get('education') or mb_row.get('Education')),
                    'company type': mb_comp,
                    'previous org name': mb_org,
                    'previous org year': str(mb_row.get('orgyear') or mb_row.get('previous org year') or ''),
                    'program': mb_row.get('program_type') or mb_row.get('program') or mb_row.get('which_bda_team') or 'Academy',
                    'set_status': 'SET Passed' if str(mb_row.get('test_passed_flag')) == '1' else ('SET Attempted' if str(mb_row.get('test_launched_flag')) == '1' else 'SET Not Attempted'),
                    'set_score': 'Passed (Cleared)' if str(mb_row.get('test_passed_flag')) == '1' else 'Attempted',
                    'crm': {k: mb_row.get(k) for k in ('program_type', 'which_bda_team', 'event_name', 'event_type', 'landing_page_url', 'utm_source', 'country_type',
                                                       'orgname', 'orgyear', 'test_passed_flag', 'company_type', 'role', 'attended', 'minutes_in_event', 'event_rank_registraion')},
                }
                eval_res = evaluate_lead_profile(normalized_lead)
                raw_mb_id = str(mb_row.get('lead_id') or mb_row.get('Lead ID') or '').strip()
                lead_id = "" if raw_mb_id.lower() in ['nan', 'none', 'null', 'n/a', ''] else raw_mb_id
                eval_res['lead_id'] = lead_id
                eval_res['_uid'] = lead_id or mb_email   # real Metabase lead id if present, else the lead's email
                eval_res['source'] = "METABASE_LIVE"
                # Metabase holds no education value, so graduation is an assumption. Say so wherever the lead is shown.
                _basis = eval_res.get('person', {}).get('education_basis')
                eval_res['data_quality_flags'] = [] if mb_row.get('education') else (['education_inferred_from_experience'] if _basis == 'inferred' else ['education_assumed_graduate'])
                eval_res['touchpoints'] = {
                    'summary': f"Marketing MIS - {mb_row.get('event_name') or mb_row.get('event_type') or mb_row.get('program_type') or 'Live MIS Inquiry'}",
                    'event_name': mb_row.get('event_name') or mb_row.get('event_type') or 'Direct MIS Query',
                    'attended': 'Attended' if str(mb_row.get('attended_before_payment_flag')) == '1' else 'Registered',
                    'duration': str(mb_row.get('duration') or 'N/A'),
                    'sat_status': normalized_lead['set_status'],
                    'sat_score': normalized_lead['set_score'],
                    'set_status': normalized_lead['set_status'],
                    'set_score': normalized_lead['set_score'],
                    'channel': " / ".join(x for x in [str(mb_row.get('utm_source') or '').strip(), str(mb_row.get('utm_medium') or '').strip()] if x) or 'Not available',
                    'campaign': str(mb_row.get('utm_campaign') or mb_row.get('batch') or 'Not available'),
                    'platform': str(mb_row.get('platform') or 'Not available'),
                    'geography': str(mb_row.get('country_type') or 'Not available'),
                    'signup_date': str(mb_row.get('signed_up_date') or mb_row.get('lead_created_at') or 'Not available'),
                    'lead_score': str(mb_row.get('lead_score') or 'Not available'),
                    'landing_page': str(mb_row.get('landing_page_url') or 'Not available')
                }
                # A single-lead lookup is shown to the counselor and nothing more: it is not added to the results list
                # (which is for uploaded files) and it is not stored, so no lead data is kept beyond the request.
                return {"status": "success", "source": "metabase_live", "lead": eval_res}
        except MetabaseUnavailable as e:
            print(f"[MIS Lookup] Metabase unavailable: {e}")
            return {"status": "unavailable", "message": "Metabase did not respond, so we cannot tell whether this lead exists. Please try again."}
        except Exception as e:
            print(f"[MIS Lookup Error] {e}")
            import traceback
            traceback.print_exc()
        return {"status": "not_found", "message": f"No record found in Marketing MIS matching '{q}'."}

    # 2. General CRM / Search lookup (checks RAM & local database)
    for lead in CACHED_LEADS:
        p = lead.get('person', {})
        if (p.get('email', '').strip().lower() == q_clean or
            p.get('name', '').strip().lower() == q_clean or
            lead.get('lead_id', '').strip().lower() == q_clean or
            q_clean in p.get('email', '').lower() or
            q_clean in str(p.get('phone', ''))):
            return {"status": "success", "source": lead.get('source', 'memory_cache'), "lead": lead}

    db_lead = find_lead_by_query(q_clean)
    if db_lead:
        return {"status": "success", "source": "crm_database", "lead": db_lead}

    # 3. Fallback: If not found in cache/db and query looks like an email or phone, check live Marketing MIS
    if "@" in q_clean or (q_clean.replace("+", "").replace("-", "").isdigit() and len(q_clean) >= 10):
        try:
            return await lookup_lead(q=q, scope="mis")
        except Exception:
            pass

    return {"status": "not_found", "message": f"No lead found in CRM matching '{q}'."}

class AppendLeadInput(BaseModel):
    name: str = "Prospective Learner"
    email: str
    phone: Optional[str] = "N/A"
    role: str = "Software Professional"
    experience: str = "Not Specified"
    education: Optional[str] = "Graduated / Degree"
    company_type: Optional[str] = "IT Services / Technology"
    previous_org: Optional[str] = "Current Company"
    program: Optional[str] = "Academy"
    set_status: Optional[str] = "Passed"
    set_score: Optional[str] = "80"

@app.get("/api/csv-stream/status")
async def get_csv_stream_status():
    """Returns status and file details for the incoming watched CSV file."""
    return {
        "status": "success",
        "details": get_watched_csv_status()
    }

@app.post("/api/csv-stream/sync")
async def trigger_csv_stream_sync():
    """Forces an immediate sync of the incoming watched CSV file."""
    global CACHED_LEADS
    res = sync_watched_csv(force=True, memory_cache_ref=CACHED_LEADS)
    return res

@app.get("/api/csv-stream/leads")
async def get_csv_stream_leads(source: str = ""):
    """
    Returns initial batch of evaluated leads with total count so dashboard retains
    complete state across browser refresh without proxy timeout / 502 payload size issues.
    """
    global CACHED_LEADS
    if ISOLATED_UPLOADS:
        source = _valid_upload_source(source)
        if not source:
            return {"status": "success", "total": 0, "leads": []}
        return {"status": "success", "total": get_total_leads_count(source),
                "leads": get_recent_leads(limit=LEADS_PAGE_MAX, offset=0, source=source)}
    # 1. If memory cache has evaluated leads, return initial batch with full total
    if CACHED_LEADS and len(CACHED_LEADS) > 0:
        return {
            "status": "success",
            "total": len(CACHED_LEADS),
            "leads": CACHED_LEADS[:5000]
        }

    # 2. Query database for initial batch and true total
    total = get_total_leads_count()
    leads = get_recent_leads(limit=5000, offset=0)
    if leads:
        CACHED_LEADS = leads
        
    return {
        "status": "success",
        "total": total,
        "leads": leads
    }

@app.post("/api/csv-stream/append")
async def append_lead_to_csv_endpoint(lead_input: AppendLeadInput):
    """
    Appends a new lead to the incoming watched CSV file and triggers auto-evaluation.
    """
    res = append_lead_to_csv(lead_input.dict())
    return res

@app.post("/api/metabase/sync")
async def sync_metabase(force: bool = False):
    """
    Dynamically pulls latest query results from Metabase API, evaluates all records,
    persists them in SQLite database, updates memory cache, and updates master CSV.
    """
    global CACHED_LEADS, CACHED_DF
    if not is_metabase_configured():
        return {
            "status": "not_configured",
            "message": "Metabase connection is not configured yet. Open metabase_config.json to add your Metabase URL and Card ID or Public UUID."
        }
        
    try:
        df = await run_in_threadpool(fetch_leads_from_metabase, force)
        if df.empty:
            return {"status": "empty", "message": "Metabase query returned 0 rows."}
            
        evaluated_all, _ = await run_in_threadpool(process_leads_dataframe, df, False)
        await run_in_threadpool(bulk_save_evaluated_leads, evaluated_all, "METABASE_SYNC")
        CACHED_LEADS = evaluated_all
        
        return {
            "status": "success",
            "total_synced": len(evaluated_all),
            "message": f"Successfully pulled and evaluated {len(evaluated_all)} leads from Metabase.",
            "leads": CACHED_LEADS
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Metabase sync failed: {str(e)}")

@app.get("/api/metabase/status")
async def metabase_status():
    cfg = load_metabase_config()
    configured = is_metabase_configured()
    return {
        "configured": configured,
        "metabase_url": cfg.get("metabase_url", ""),
        "card_id": cfg.get("card_id", ""),
        "has_public_uuid": bool(cfg.get("public_uuid")),
        "has_api_key": bool(cfg.get("api_key"))
    }

from fastapi.responses import Response, StreamingResponse
import csv as csv_module

CSV_EXPORT_HEADERS = [
    'Lead ID', 'Candidate Name', 'Email', 'Phone', 'Current Role',
    'Total Experience', 'Education', 'Company Type', 'Previous Organization',
    'Enquired Program', 'Primary Program', 'Primary Track', 'Primary Fit Tier',
    'Primary Duration', 'Retention Rate (%)', 'Refund Risk (%)', 'Primary Rationale',
    'Fallback Program', 'Fallback Track', 'Fallback Rationale',
    'Also Consider Program', 'Also Consider Chance (%)', 'Also Consider Program Refund (%)',
    'Call Opening Pitch', 'Program Pitch', 'Inbound Handling',
    'Diagnostic SET Status', 'Diagnostic SET Score', 'Ingestion Source', 'Evaluated At'
]

def _lead_to_row(data: dict, src: str = '', dt: str = '') -> dict:
    """Converts an evaluated lead dict to a flat export row."""
    p = data.get('person', {})
    prim = data.get('primary', {}) or {}
    fall = data.get('fallback', {}) or {}
    tp = data.get('touchpoints', {}) or {}
    ss = data.get('sales_script', {}) or {}
    return {
        'Lead ID': data.get('lead_id', ''),
        'Candidate Name': p.get('name', ''),
        'Email': p.get('email', ''),
        'Phone': p.get('phone', ''),
        'Current Role': p.get('role', ''),
        'Total Experience': p.get('experience', ''),
        'Education': p.get('education', ''),
        'Company Type': p.get('company_type', ''),
        'Previous Organization': p.get('previous_org', ''),
        'Enquired Program': p.get('enquired_program', p.get('program', 'N/A')),
        'Primary Program': prim.get('program', ''),
        'Primary Track': prim.get('track', ''),
        'Primary Fit Tier': prim.get('fit_tier', ''),
        'Primary Duration': prim.get('duration', ''),
        'Retention Rate (%)': prim.get('retention_rate', ''),
        'Refund Risk (%)': prim.get('refund_rate', ''),
        'Primary Rationale': prim.get('why', ''),
        'Fallback Program': fall.get('program', ''),
        'Fallback Track': fall.get('track', ''),
        'Fallback Rationale': fall.get('why', ''),
        'Also Consider Program': (data.get('also_consider') or {}).get('program', ''),
        'Also Consider Chance (%)': (data.get('also_consider') or {}).get('chance_pct', ''),
        'Also Consider Program Refund (%)': (data.get('also_consider') or {}).get('program_refund_rate', ''),
        'Call Opening Pitch': ss.get('call_opening', ''),
        'Program Pitch': ss.get('program_pitch', ''),
        'Inbound Handling': ss.get('inbound_handling', ''),
        'Diagnostic SET Status': tp.get('set_status', tp.get('sat_status', 'SET Not Attempted')),
        'Diagnostic SET Score': tp.get('set_score', tp.get('sat_score', 'N/A')),
        'Ingestion Source': src or data.get('source', ''),
        'Evaluated At': dt
    }

@app.get("/api/export")
async def export_crm_data(format: str = "csv", source: str = ""):
    """
    Exports evaluated leads as a streaming CSV or Excel file.
    Reads from in-memory cache first (immediate after upload),
    then falls back to chunked SQLite reads to prevent OOM and proxy timeouts.
    """
    global CACHED_LEADS
    format_clean = format.lower().strip()
    if ISOLATED_UPLOADS:
        source = _valid_upload_source(source)
        if not source:
            raise HTTPException(status_code=400, detail="Choose an upload first: upload a file, then download its results.")
    use_memory = bool(CACHED_LEADS) and not ISOLATED_UPLOADS and not source   # on Vercel, or for one upload, read the database

    # --- EXCEL: load from memory or SQLite (small-medium datasets) ---
    if format_clean in ('xlsx', 'excel'):
        records = []
        if use_memory:
            for data in CACHED_LEADS:
                try:
                    records.append(_lead_to_row(data))
                except Exception:
                    continue
        else:
            offset = 0
            while True:
                chunk = fetch_export_rows(500, offset, source or None)
                if not chunk:
                    break
                for row in chunk:
                    try:
                        records.append(_lead_to_row(json.loads(row['evaluated_json']), row['source'], row['created_at']))
                    except Exception:
                        continue
                offset += 500
        if not records:
            raise HTTPException(status_code=404, detail="No evaluated leads found. Please upload a CSV first.")
        df_export = pd.DataFrame(records, columns=CSV_EXPORT_HEADERS)
        return create_export_response(df_export, 'xlsx')

    # --- CSV: true streaming generator - never loads all rows into RAM ---
    def csv_row_generator():
        """Yields UTF-8 BOM + header + rows from memory cache or SQLite in chunks."""
        buf = io.StringIO()
        writer = csv_module.DictWriter(buf, fieldnames=CSV_EXPORT_HEADERS, extrasaction='ignore', lineterminator='\n')
        # UTF-8 BOM so Excel opens correctly
        yield '\ufeff'
        writer.writeheader()
        yield buf.getvalue()

        if use_memory:
            for data in CACHED_LEADS:
                try:
                    row_dict = _lead_to_row(data)
                    buf = io.StringIO()
                    writer = csv_module.DictWriter(buf, fieldnames=CSV_EXPORT_HEADERS, extrasaction='ignore', lineterminator='\n')
                    writer.writerow(row_dict)
                    yield buf.getvalue()
                except Exception:
                    continue
        else:
            # Chunked database read - 500 rows at a time
            offset = 0
            chunk_size = 500
            while True:
                chunk = fetch_export_rows(chunk_size, offset, source or None)
                if not chunk:
                    break
                for db_row in chunk:
                    try:
                        row_dict = _lead_to_row(json.loads(db_row['evaluated_json']), db_row['source'], db_row['created_at'])
                        buf = io.StringIO()
                        writer = csv_module.DictWriter(buf, fieldnames=CSV_EXPORT_HEADERS, extrasaction='ignore', lineterminator='\n')
                        writer.writerow(row_dict)
                        yield buf.getvalue()
                    except Exception:
                        continue
                offset += chunk_size

    from datetime import date
    filename = f"scaler_evaluated_leads_{date.today().isoformat()}.csv"
    return StreamingResponse(
        csv_row_generator(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "Access-Control-Expose-Headers": "Content-Disposition",
            "X-Content-Type-Options": "nosniff"
        }
    )


def create_export_response(df_export: pd.DataFrame, format_clean: str):
    if format_clean in ['xlsx', 'excel']:
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df_export.to_excel(writer, index=False, sheet_name='Evaluated Leads')
        output.seek(0)
        return Response(
            content=output.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": "attachment; filename=scaler_evaluated_leads.xlsx",
                "Access-Control-Expose-Headers": "Content-Disposition"
            }
        )
    else:
        csv_buffer = io.StringIO()
        df_export.to_csv(csv_buffer, index=False, encoding='utf-8')
        return Response(
            content=csv_buffer.getvalue().encode('utf-8-sig'),
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=scaler_evaluated_leads.csv",
                "Access-Control-Expose-Headers": "Content-Disposition"
            }
        )


@app.post("/api/export/active")
async def export_active_leads(payload: dict = Body(...), format: str = "csv"):
    """
    Exports leads sent directly from the client's current session/filters.
    Works seamlessly with Option 2 (zero server disk storage for on-demand leads).
    """
    leads = payload.get("leads", [])
    if not leads:
        raise HTTPException(status_code=400, detail="No leads provided in export payload.")

    records = []
    for data in leads:
        try:
            p = data.get('person', {})
            prim = data.get('primary', {})
            fall = data.get('fallback', {})
            tp = data.get('touchpoints', {})
            records.append({
                'Lead ID': data.get('lead_id', ''),
                'Candidate Name': p.get('name', ''),
                'Email': p.get('email', ''),
                'Phone': p.get('phone', ''),
                'Current Role': p.get('role', ''),
                'Total Experience': p.get('experience', ''),
                'Education': p.get('education', ''),
                'Company Type': p.get('company_type', ''),
                'Previous Organization': p.get('previous_org', ''),
                'Enquired Program': p.get('enquired_program', p.get('program', 'N/A')),
                'Primary Program': prim.get('program', ''),
                'Primary Track': prim.get('track', ''),
                'Primary Fit Tier': prim.get('fit_tier', ''),
                'Primary Duration': prim.get('duration', ''),
                'Retention Rate (%)': prim.get('retention_rate', ''),
                'Refund Risk (%)': prim.get('refund_rate', ''),
                'Primary Logic': prim.get('fit_rationale', ''),
                'Fallback Program': fall.get('program', ''),
                'Fallback Track': fall.get('track', ''),
                'Fallback Logic': fall.get('fit_rationale', ''),
                'Also Consider Program': (data.get('also_consider') or {}).get('program', ''),
                'Also Consider Chance (%)': (data.get('also_consider') or {}).get('chance_pct', ''),
                'Diagnostic SET Status': tp.get('set_status', tp.get('sat_status', 'SET Not Attempted')),
                'Diagnostic SET Score': tp.get('set_score', tp.get('sat_score', 'N/A')),
                'Ingestion Source': data.get('source', 'MIS On-Demand'),
                'Evaluated At': data.get('evaluated_at', datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            })
        except Exception:
            continue

    df_export = pd.DataFrame(records)
    return create_export_response(df_export, format.lower().strip())

if __name__ == '__main__':
    import uvicorn
    uvicorn.run("Program_Evaluator_Sales.src.server:app", host="127.0.0.1", port=8000, reload=True)
