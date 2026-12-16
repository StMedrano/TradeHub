from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.api.market_scanner import router as market_scanner_router
from app.config import settings
from app.auth.web import get_identity, router as auth_router, validate_web_settings
from app.identity import current_user
from app.robinhood.web import router as brokerage_router
from app.db import init_db
from app.robinhood.read_service import robinhood_read_service
from app.market_scanner.worker import market_scan_worker, stop_workspace_scans

@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not settings.legacy_single_user:
        validate_web_settings()
    init_db()
    if settings.legacy_single_user:
        robinhood_read_service.start()
        await market_scan_worker.start()
    try:
        yield
    finally:
        if settings.legacy_single_user:
            await market_scan_worker.stop()
            await robinhood_read_service.stop()
        else:
            await stop_workspace_scans()


app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.include_router(auth_router)
app.include_router(brokerage_router)
app.include_router(router)
app.include_router(market_scanner_router)

PUBLIC_API = {"/api/health", "/api/auth/session", "/api/auth/login", "/api/auth/signup"}


@app.middleware("http")
async def browser_boundary(request: Request, call_next):
    path = request.url.path
    if settings.legacy_single_user or not path.startswith("/api/") or path == "/api/health":
        response = await call_next(request)
    else:
        if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != settings.tradehub_origin:
            return JSONResponse({"detail": "Request origin is not allowed."}, status_code=403)
        identity = await run_in_threadpool(get_identity, request)
        if identity is None and path not in PUBLIC_API:
            return JSONResponse({"detail": "Sign in to continue."}, status_code=401,
                                headers={"Cache-Control": "no-store"})
        context = current_user.set(identity)
        try:
            response = await call_next(request)
        finally:
            current_user.reset(context)
    if not path.startswith("/assets/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
    return response


STATIC_DIR = Path(__file__).resolve().parent / "static"
ASSETS_DIR = STATIC_DIR / "assets"

if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")


@app.get("/")
@app.get("/robinhood/callback")
def dashboard():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)

    return HTMLResponse(
        """
        <html>
          <body style="background:#080c13;color:#e7eaf0;font-family:system-ui;padding:40px">
            <h1>TradeHub</h1>
            <p>The frontend bundle has not been built yet.</p>
            <p>Run <code>docker compose up -d --build</code> or build the Vite frontend.</p>
          </body>
        </html>
        """,
        status_code=503,
    )


@app.get("/ready")
def ready():
    if not settings.robinhood_mcp_enabled:
        return {"ready": True, "robinhood": "disabled"}

    if not settings.legacy_single_user:
        return {"ready": True, "robinhood": "per_user"}

    state = robinhood_read_service.snapshot.connection_state
    if state == "connected":
        return {"ready": True, "robinhood": "connected"}

    raise HTTPException(
        status_code=503,
        detail={"ready": False, "robinhood": state},
    )
