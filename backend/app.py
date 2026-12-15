"""
RESOLVIT API
Production-ready FastAPI entry point
"""

import os
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
import logging
from slowapi.errors import RateLimitExceeded

# Load .env locally (NOT on Render)
if os.getenv("RENDER") is None:
    load_dotenv()

# -----------------------------
# Import internal modules
# -----------------------------
from core.exceptions import (
    global_exception_handler, value_error_handler, http_exception_handler
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from core.security import limiter, rate_limit_exceeded_handler
from core.config import settings

from routes.auth_routes import router as auth_router
from routes.issues import router as issues_router
from routes.audit_metrics import audit_router, metrics_router
from routes.admin_routes import router as admin_router
from routes.credits_routes import router as credits_router
from routes.simulation import router as simulation_router
from routes.export_routes import router as export_router
from routes.admin_export_routes import router as admin_export_router
from routes.feedback_routes import router as feedback_router
from routes.image_routes import router as image_router
from routes.chat import router as chat_router
from routes.ngo_routes import router as ngo_router
from routes.ngo_workflow import router as ngo_workflow_router
from routes.care_reports import router as care_reports_router
from routes.push_routes import router as push_router
# from routes.twitter_auth import router as twitter_router
from database import execute_schema

logger = logging.getLogger("resolvit.scheduler")


def _run_job_with_advisory_lock(job_id: str, job):
    """Prevent duplicate scheduled work across multiple web-worker instances."""
    from database import get_db
    with get_db() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired", (job_id,))
        acquired = cursor.fetchone()["acquired"]
        if not acquired:
            logger.info("Skipping scheduler job %s: another instance owns the lock.", job_id)
            return
        try:
            job()
        except Exception:
            logger.exception("Scheduled job %s failed.", job_id)
        finally:
            cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (job_id,))


# -----------------------------
# Lifecycle (Startup/Shutdown)
# -----------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- STARTUP ---
    
    # 1. Sync Schema
    try:
        execute_schema()
        print("[DB] Schema initialization finished.")
    except Exception:
        logger.exception("Database schema initialization failed.")
        raise

    # 2. Validate Email Config
    from services.email_service import RESEND_API_KEY, RESEND_FROM_EMAIL, is_placeholder
    if not RESEND_API_KEY or is_placeholder(RESEND_API_KEY) or not RESEND_FROM_EMAIL:
        print("[EMAIL-FAILURE] Email system misconfigured")
    else:
        print("[EMAIL-TRACE] Email system ready")

    # 3. Validate AI Config
    from services.ai_service import GROQ_API_KEY
    if not GROQ_API_KEY:
        print("[AI-ERROR] Groq API Key is MISSING from environment variables.")
    else:
        print("[AI-TRACE] Groq API key configured. Ready.")

    # 4. Start Scheduler
    from services.escalation import run_escalation_check
    from services.priority import recalculate_all_priorities
    from services.pressure import recalculate_all_pressure_scores, run_anomaly_detection

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(lambda: _run_job_with_advisory_lock("resolvit:escalation", run_escalation_check),
                      "interval", minutes=10, id="escalation_job", max_instances=1, coalesce=True)
    scheduler.add_job(lambda: _run_job_with_advisory_lock("resolvit:priority", recalculate_all_priorities),
                      "interval", minutes=30, id="priority_job", max_instances=1, coalesce=True)
    scheduler.add_job(lambda: _run_job_with_advisory_lock("resolvit:pressure", recalculate_all_pressure_scores),
                      "interval", minutes=15, id="pressure_job", max_instances=1, coalesce=True)
    scheduler.add_job(lambda: _run_job_with_advisory_lock("resolvit:anomaly", run_anomaly_detection),
                      "interval", minutes=60, id="anomaly_job", max_instances=1, coalesce=True)
    scheduler.start()
    print("[Scheduler] Started with PostgreSQL advisory locks")

    # 5. Route Registry Trace (Production Debug)
    print("\n[ROUTING-AUDIT] Registered Endpoints:")
    for route in app.routes:
        methods = ", ".join(getattr(route, "methods", []))
        path = getattr(route, "path", "")
        if "/api/chat" in path:
            print(f"  {methods.ljust(8)} {path}")
    print("[ROUTING-AUDIT] End of Registry Trace\n")

    yield
    
    # --- SHUTDOWN ---
    scheduler.shutdown(wait=True)
    from database import close_connection_pool
    close_connection_pool()
    print("[Scheduler] Shutdown complete; database pool closed.")

# -----------------------------
# FastAPI App
# -----------------------------
app = FastAPI(
    title="RESOLVIT API",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    lifespan=lifespan
)

# -----------------------------
# Rate Limiter
# -----------------------------
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

# -----------------------------
# Global Exception Handlers
# -----------------------------
app.add_exception_handler(Exception, global_exception_handler)
app.add_exception_handler(ValueError, value_error_handler)
app.add_exception_handler(StarletteHTTPException, http_exception_handler)

# -----------------------------
# CORS Middleware
# -----------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)

os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

# -----------------------------
# Routers
# -----------------------------
app.include_router(auth_router,       prefix="/api/auth",       tags=["Auth"])
app.include_router(auth_router,       prefix="/api/user",       tags=["User Profile Aliases"])

app.include_router(issues_router,     prefix="/api/issues",     tags=["Issues"])
app.include_router(issues_router,     prefix="/api/admin/issues", tags=["Admin Issue Aliases"])

app.include_router(export_router,     prefix="/api/export",     tags=["Exports"])
app.include_router(admin_export_router, prefix="/api/admin/export", tags=["Admin Exports"])
app.include_router(audit_router,      prefix="/api/audit",      tags=["Audit"])
app.include_router(metrics_router,    prefix="/api/metrics",    tags=["Metrics"])
app.include_router(admin_router,      prefix="/api/admin",      tags=["Admin"])
app.include_router(credits_router,    prefix="/api/credits",    tags=["Credits"])
app.include_router(simulation_router, prefix="/api/simulation", tags=["Demo/Simulation"])
app.include_router(feedback_router,   prefix="/api/feedback",   tags=["Feedback"])
app.include_router(image_router,      prefix="/api/images",     tags=["Images"])
app.include_router(chat_router,       prefix="/api",            tags=["Chatbot"])
app.include_router(ngo_router,        prefix="/api",            tags=["NGOs"])
app.include_router(ngo_workflow_router, prefix="/api",          tags=["NGO Assignment Workflow"])
app.include_router(care_reports_router, prefix="/api/care",       tags=["Care Reports"])
app.include_router(push_router,         prefix="/api/push",       tags=["Push Notifications"])
# app.include_router(twitter_router,    prefix="/api/auth/twitter", tags=["Twitter Auth"])

# -----------------------------
# Health Check
# -----------------------------
@app.get("/")
def root():
    return {"status": "RESOLVIT API running"}

@app.get("/api/health")
def health():
    """Readiness probe that verifies PostgreSQL connectivity."""
    from database import get_db
    try:
        with get_db() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        logger.exception("Health check database probe failed.")
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="Backend dependency unavailable.")
    return {
        "success": True,
        "service": "backend",
        "status": "ready",
        "version": "1.0.0",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }
