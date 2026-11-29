from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api.v1.router import api_router
from app.core.config import DEFAULT_SECRET_KEY, settings
from app.core.database import AsyncSessionLocal, Base, engine
from app.core.redis import close_redis, get_redis, mark_redis_unavailable
from app.core.seed_venues import ensure_default_venues

logger = logging.getLogger("uvicorn")
# httpx logs full request URLs at INFO, which would put gateway credentials in the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan manager.
    Initializes database schema, verifies Redis connectivity, and handles graceful shutdown.
    """
    logger.info("Starting Evently Backend API...")
    if settings.SECRET_KEY == DEFAULT_SECRET_KEY:
        logger.warning(
            "SECRET_KEY is the public default from the repo: anyone can forge login tokens. "
            "Set a unique SECRET_KEY before deploying."
        )

    # Verify and sync database schema
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            logger.info("Database schema checked and tables verified.")
    except Exception as exc:
        logger.warning(f"Database startup verification notice: {exc}")

    # Seed standard UIU venues idempotently
    try:
        async with AsyncSessionLocal() as db:
            seeded = await ensure_default_venues(db)
            if seeded > 0:
                logger.info(f"Seeded {seeded} standard campus venues.")
    except Exception as exc:
        logger.warning(f"Venue seeding notice: {exc}")

    # Check Redis connectivity (fail fast & trip circuit breaker if offline)
    try:
        client = get_redis()
        await client.ping()
        logger.info("Redis connection successfully established.")
    except Exception as exc:
        mark_redis_unavailable()
        logger.warning(f"Redis offline ({exc}); using PostgreSQL-backed seat holds directly.")

    yield

    # Clean up resources on shutdown
    logger.info("Shutting down Evently Backend API...")
    try:
        await close_redis()
    except Exception:
        pass
    await engine.dispose()
    logger.info("Application shutdown complete.")


app = FastAPI(
    title="Evently API",
    description="University Campus Event Management System Backend API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)

# CORS configuration allowing configured frontend origins (localhost only outside production)
allowed_origins = [settings.FRONTEND_URL.rstrip("/")]
if not settings.is_production:
    allowed_origins += ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"]
# Remove any empty strings and duplicates
allowed_origins = list({origin for origin in allowed_origins if origin})

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount all API version 1 routers
app.include_router(api_router, prefix="/api/v1")


@app.get("/", tags=["health"])
async def root_health_check():
    """
    Root health check endpoint.
    """
    return {"status": "ok", "service": "evently-api"}
