import time
from datetime import datetime, timedelta

from fastapi import Depends, FastAPI, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.audit import log_action
from app.audit_routes import router as audit_router
from app.config import settings
from app.models import AuditLogEntry
from app.analysis.status import recover_interrupted_analysis
from app.db import SessionLocal, get_db, init_db
from app.auth import AuthError, User, authenticate_demo_user, create_access_token, end_session, get_current_user, get_unlocked_user, start_session
from app.cleanup.routes import router as cleanup_router
from app.cleanup.wipe import start_sweeper, wipe_if_session_over
from app.orchestrator.jobs import recover_interrupted_jobs
from app.orchestrator.routes import router as orchestrator_router
from app.packaging.routes import router as packaging_router
from app.schemas import CurrentUserOut, LoginRequest, TokenResponse
from app.secrets_loader import install_log_redaction
from app.sources.routes import router as sources_router
from app.storage.routes import router as logs_router
from app.tasks.routes import router as tasks_router
from app.timeline.routes import router as timeline_router
from app.tasks.service import recover_interrupted_tasks
from app.downloads import router as downloads_router
from app.rti_image import router as rti_image_router
from app.viewer.routes import control_router as tsdb_viewer_router, proxy_router as tsdb_view_proxy_router, clear_cookie as clear_viewer_cookie

# Before anything logs, so every record (including startup) is masked. SCRUM-72.
install_log_redaction()

app = FastAPI(title=settings.app_name)
app.include_router(orchestrator_router, prefix="/api")
app.include_router(packaging_router, prefix="/api", tags=["export"])
app.include_router(sources_router, prefix="/api/sources")
app.include_router(logs_router, prefix="/api/logs")
app.include_router(tasks_router, prefix="/api/tasks", tags=["tasks"])
app.include_router(audit_router, prefix="/api/audit", tags=["audit"])
app.include_router(cleanup_router, prefix="/api/cleanup", tags=["cleanup"])
app.include_router(timeline_router, prefix="/api", tags=["timeline"])
# TSDB viewer (SCRUM-131): control API, and the reverse-proxy to the viewer pod's
# Grafana. Kept on distinct paths (tsdb-viewer vs tsdb-view) so they don't collide.
app.include_router(downloads_router, prefix="/api/downloads", tags=["downloads"])
app.include_router(rti_image_router, prefix="/api/downloads", tags=["downloads"])
app.include_router(tsdb_viewer_router, prefix="/api/tsdb-viewer", tags=["tsdb-viewer"])
app.include_router(tsdb_view_proxy_router, prefix="/api/tsdb-view", tags=["tsdb-viewer"])


@app.exception_handler(AuthError)
async def _auth_error_handler(_: Request, exc: AuthError) -> JSONResponse:
    return JSONResponse(
        {"detail": exc.detail, "code": exc.code},
        status_code=exc.status_code,
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's default 422 repeats the submitted values ("input", and
    sometimes "ctx"), which for login and connect include the password.
    Keep where and why each field failed, never what was sent. SCRUM-72."""
    errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in exc.errors()]
    return JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)


# Failed sign-ins from anyone who can reach the server are audited, but only this many per hour, so a
# password-guessing loop cannot fill the audit table (and the SQLite file) without limit.
FAILED_LOGIN_AUDIT_PER_HOUR = 100


def _audit_failed_login(db: Session) -> None:
    since = datetime.utcnow() - timedelta(hours=1)
    recent = (db.query(AuditLogEntry.id)
              .filter(AuditLogEntry.actor == "anonymous", AuditLogEntry.action == "login",
                      AuditLogEntry.timestamp >= since)
              .limit(FAILED_LOGIN_AUDIT_PER_HOUR).count())
    if recent < FAILED_LOGIN_AUDIT_PER_HOUR:
        log_action(db, "anonymous", "login", detail="outcome=failed")


@app.post("/api/auth/login", response_model=TokenResponse)
def login(credentials: LoginRequest, db: Session = Depends(get_db)):
    user = authenticate_demo_user(credentials.username, credentials.password)
    if user is None:
        # Do not include the submitted username or password: either might be
        # sensitive, but the failed authentication attempt is still auditable.
        _audit_failed_login(db)
        raise AuthError(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid username or password.",
            "invalid_credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token, expires_at = create_access_token(user)
    start_session(db, user)
    log_action(db, user.id, "login", detail="outcome=success", session_id=user.session_id)
    return TokenResponse(
        access_token=token,
        expires_in=max(0, expires_at - int(time.time())),
    )


@app.post("/api/auth/demo", response_model=TokenResponse)
def demo_login(db: Session = Depends(get_db)):
    """Demo branch only: sign in as the configured demo user with no password, so the app opens
    straight to the home page. Never merge this into main."""
    if not settings.demo_auth_username:
        raise AuthError(status.HTTP_503_SERVICE_UNAVAILABLE, "Demo user not configured.", "not_configured")
    user = User(id=settings.demo_auth_username, name=settings.demo_auth_username)
    token, expires_at = create_access_token(user)
    start_session(db, user)
    log_action(db, user.id, "login", detail="outcome=success demo=auto", session_id=user.session_id)
    return TokenResponse(access_token=token, expires_in=max(0, expires_at - int(time.time())))


@app.post("/api/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(response: Response, leftovers: int = Query(0, ge=0, le=100000), db: Session = Depends(get_db),
           user: User = Depends(get_current_user)):
    """End this login session on the server. Works on a locked session too:
    signing out must never be refused."""
    end_session(db, user)
    clear_viewer_cookie(response)   # the Grafana viewer's cookie must not outlive the login
    # "leftovers" is what the sign-out prompt still showed as undecided when the engineer chose to sign out anyway.
    note = f" leftovers_undecided={leftovers}" if leftovers else ""
    log_action(db, user.id, "logout", detail=f"outcome=signed_out{note}", session_id=user.session_id)
    # Nothing stays on the server after a session. A run still going finishes first; the
    # periodic check (cleanup/wipe.py) wipes once it has.
    wipe_if_session_over(db)


@app.get("/api/auth/me", response_model=CurrentUserOut)
def current_user(db: Session = Depends(get_db), user: User = Depends(get_unlocked_user)):
    # Check only: the page calls this by itself on refresh, so it must not
    # keep an idle session alive, but it must report a locked one (423).
    log_action(db, user.id, "session_check", detail="outcome=active", session_id=user.session_id)
    return CurrentUserOut(username=user.id, name=user.name)


@app.on_event("startup")
def _startup() -> None:
    init_db()
    with SessionLocal() as db:
        recover_interrupted_jobs(db)
        recover_interrupted_analysis(db)
        recover_interrupted_tasks(db)  # a restart killed any worker that was running
    start_sweeper(SessionLocal)        # wipes everything once the session is over (idle, or signed out during a run)


@app.get("/health")
async def health():
    # async on purpose: it runs on the event loop and never waits for a thread-pool slot or the database, so
    # a busy API still answers the liveness probe. Do not add I/O here.
    return {"status": "ok", "app": settings.app_name}
