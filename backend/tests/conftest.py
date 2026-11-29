"""
Test harness: drives the real FastAPI app over ASGI against a throwaway SQLite file.

Safety: DATABASE_URL/REDIS_URL point at dead addresses and every credential is blanked
*before* the app is imported, so a test can never reach a real database, Redis, Google,
SSLCommerz or Resend, whatever the developer's local .env contains.
shortcut: SQLite ignores SELECT ... FOR UPDATE, so row-lock concurrency is not exercised here;
the atomic-UPDATE and logic paths are. Run a Postgres-backed race test before scaling out.
"""
import os
from datetime import timezone

os.environ.update(
    {
        "SECRET_KEY": "test-secret-key-for-pytest-only-0123456789abcdef",
        "ENVIRONMENT": "development",
        "DATABASE_URL": "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/nodb",
        "REDIS_URL": "redis://127.0.0.1:1",
        "SSLCOMMERZ_STORE_ID": "",
        "SSLCOMMERZ_STORE_PASSWORD": "",
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
        "RESEND_API_KEY": "",
        "FRONTEND_URL": "http://localhost:5173",
        "BACKEND_URL": "http://localhost:8000",
    }
)

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import Enum as SAEnum  # noqa: E402
from sqlalchemy.dialects.postgresql import ENUM as pg_enum  # noqa: E402
from sqlalchemy.dialects.sqlite.base import DATETIME  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

import app.models  # noqa: E402,F401  (registers every table on Base.metadata)
from app.api.v1.websocket_routes import event_ws_manager  # noqa: E402
from app.core.database import Base, get_db  # noqa: E402
from app.core.rate_limit import login_limiter  # noqa: E402
from app.core.redis import mark_redis_unavailable  # noqa: E402
from app.main import app  # noqa: E402

# SQLite drops tzinfo; Postgres (production) returns aware datetimes. Mirror production.
_orig_result_processor = DATETIME.result_processor


def _aware_result_processor(self, dialect, coltype):
    parse = _orig_result_processor(self, dialect, coltype)

    def process(value):
        parsed = parse(value) if parse else value
        if parsed is not None and parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed

    return process


DATETIME.result_processor = _aware_result_processor


@pytest.fixture(autouse=True)
def _isolate_process_state():
    login_limiter._failures.clear()
    event_ws_manager.rooms.clear()
    mark_redis_unavailable()  # skip Redis entirely; seat holds fall back to PostgreSQL-only logic
    yield


TEST_PG_URL = os.environ.get("TEST_DATABASE_URL")  # optional: run the whole suite on real PostgreSQL


def _create_pg_enums(sync_conn):
    """The models declare enums with create_type=False, so create_all will not create them on PostgreSQL."""
    seen = set()
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, SAEnum) and column.type.name not in seen:
                seen.add(column.type.name)
                pg_enum(*column.type.enums, name=column.type.name).create(sync_conn, checkfirst=True)


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    if TEST_PG_URL:
        engine = create_async_engine(TEST_PG_URL, pool_size=20)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(_create_pg_enums)
            await conn.run_sync(Base.metadata.create_all)
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    yield factory
    await engine.dispose()


@pytest_asyncio.fixture
async def client(session_factory):
    async def override_get_db():
        async with session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
    app.dependency_overrides.clear()
