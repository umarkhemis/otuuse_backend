

"""
app/main.py
-----------
FastAPI application entry point.

- Configures middleware (CORS, rate limiting, security headers)
- Registers application routers
- Handles startup and shutdown lifecycle events
- Configures Sentry for production error tracking
"""

import time
from contextlib import asynccontextmanager

import sentry_sdk
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.services.cache import close_redis
from app.services.notifications import init_firebase
from app.db.session import close_db

# ---------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------

configure_logging()
logger = get_logger(__name__)



# ---------------------------------------------------------------------
# Sentry: Production Error Tracking
# ---------------------------------------------------------------------

# Sentry error monitoring
if settings.SENTRY_DSN and settings.SENTRY_DSN.strip():
    sentry_sdk.init(
        dsn=settings.SENTRY_DSN.strip(),
        environment=settings.APP_ENV,
        traces_sample_rate=0.1 if settings.APP_ENV == "production" else 0.0,
        profiles_sample_rate=0.0,
        send_default_pii=False,
    )


# ---------------------------------------------------------------------
# Rate Limiting
# ---------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address)


# ---------------------------------------------------------------------
# Application Lifespan
# ---------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown lifecycle."""

    logger.info("app_starting", env=settings.APP_ENV)

    try:
        init_firebase()
    except Exception:
        logger.exception("firebase_initialization_failed")

    if settings.MARZPAY_API_KEY and settings.MARZPAY_API_SECRET:
        logger.info(
            "marzpay_payment_provider_configured",
            base_url=settings.MARZPAY_BASE_URL,
        )
    else:
        logger.warning("marzpay_payment_provider_not_configured")

    logger.info("app_started")

    yield

    logger.info("app_shutting_down")

    try:
        await close_redis()
    except Exception:
        logger.exception("redis_shutdown_failed")

    logger.info("app_stopped")


# ---------------------------------------------------------------------
# FastAPI Application
# ---------------------------------------------------------------------

app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url="/redoc" if not settings.is_production else None,
    lifespan=lifespan,
)


# ---------------------------------------------------------------------
# Rate Limiter
# ---------------------------------------------------------------------

app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,
)


# ---------------------------------------------------------------------
# CORS Middleware
# ---------------------------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins=(
        ["*"]
        if settings.is_development
        else [settings.APP_BASE_URL]
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------
# Security Headers
# ---------------------------------------------------------------------

@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"

    if settings.is_production:
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )

    return response


# ---------------------------------------------------------------------
# Request Logging
# ---------------------------------------------------------------------

@app.middleware("http")
async def request_logging(request: Request, call_next):
    start_time = time.time()

    response = await call_next(request)

    duration_ms = round(
        (time.time() - start_time) * 1000,
        2,
    )

    logger.info(
        "http_request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=duration_ms,
    )

    return response


# ---------------------------------------------------------------------
# Global Exception Handler
# ---------------------------------------------------------------------

@app.exception_handler(Exception)
async def global_exception_handler(
    request: Request,
    exc: Exception,
):
    logger.error(
        "unhandled_exception",
        path=request.url.path,
        error=str(exc),
        exc_info=True,
    )

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "detail": "An internal error occurred. Please try again."
        },
    )


# ---------------------------------------------------------------------
# Route Imports
# ---------------------------------------------------------------------

from app.api.routes.auth import router as auth_router
from app.api.routes.chat import router as chat_router
from app.api.routes.driver import driver_router
from app.api.routes.payments import payments_router
from app.api.routes.admin import router as admin_router
from app.api.routes.rides import router as rides_router


# ---------------------------------------------------------------------
# Register Routes
# ---------------------------------------------------------------------

API_PREFIX = "/api/v1"

app.include_router(auth_router, prefix=API_PREFIX)
app.include_router(chat_router, prefix=API_PREFIX)
app.include_router(driver_router, prefix=API_PREFIX)
app.include_router(payments_router, prefix=API_PREFIX)
app.include_router(admin_router, prefix=API_PREFIX)
app.include_router(rides_router, prefix=API_PREFIX)


# ---------------------------------------------------------------------
# Health Check
# ---------------------------------------------------------------------

@app.get("/health", tags=["Health"])
async def health():
    return {
        "status": "ok",
        "env": settings.APP_ENV,
    }


# ---------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------

@app.get("/", tags=["Health"])
async def root():
    return {
        "message": settings.APP_NAME,
        "version": "1.0.0",
    }
