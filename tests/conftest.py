"""Pytest configuration and fixtures."""

import os
os.environ.setdefault("ENVIRONMENT", "development")

import pytest
import fakeredis.aioredis
from datetime import timedelta, timezone, datetime
from typing import Generator
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.main import app
from app.api.deps import get_db
from app.core.database import Base
from app.core.security import create_access_token


# Use SQLite for tests.
#
# El archivo de la base depende del worker de pytest-xdist. El fixture `db`
# hace create_all()/drop_all() sobre este archivo en CADA test: si varios
# procesos compartieran un solo `test.db`, uno borraria las tablas bajo los
# pies de otro y apareceria una lluvia de fallas falsas. xdist expone el
# identificador del proceso (gw0, gw1, ...) en PYTEST_XDIST_WORKER; en una
# corrida en serie la variable no existe y se usa `test.db` como siempre.
# No lo "simplifiques" a un nombre fijo: rompe la ejecucion en paralelo.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER")
_DB_FILE = f"test-{_WORKER}.db" if _WORKER else "test.db"
SQLALCHEMY_DATABASE_URL = f"sqlite:///./{_DB_FILE}"
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(scope="function")
def db() -> Generator:
    """Create test database and yield session."""
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture(scope="function")
def client(db) -> Generator:
    """Create test client with overridden dependencies."""
    
    def override_get_db():
        try:
            yield db
        finally:
            pass
    
    app.dependency_overrides[get_db] = override_get_db
    
    with TestClient(app) as c:
        yield c
    
    app.dependency_overrides.clear()


@pytest.fixture
def auth_headers() -> dict:
    """Return auth headers with a valid JWT for the test RUT."""
    token = create_access_token({"sub": "11111111-1"}, expires_delta=timedelta(minutes=30))
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# S1-T0: Async fixtures for session-store and scraper tests
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_redis():
    """In-memory async Redis backed by fakeredis (no real connection needed)."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def session_store(fake_redis):
    """SessionStore with injected fake async Redis client."""
    from app.services.session_store import SessionStore
    return SessionStore(redis_client=fake_redis)


@pytest.fixture
def sample_session():
    """A fresh, non-expired PJUDSession for use in tests."""
    from app.services.pjud_session import PJUDSession
    return PJUDSession.create(
        rut="12345678-9",
        cookies=[{"name": "PHPSESSID", "value": "testcookie", "domain": ".pjud.cl"}],
        lawyer_id=42,
        auth_method="captcha",
    )


@pytest.fixture(autouse=True)
def activity_audit_off(monkeypatch):
    """The activity audit is off by default so unrelated tests never write to the
    test DB through the middleware; tests/api/v1/test_activity*.py switch it on."""
    from app.services import activity_audit

    monkeypatch.setattr(activity_audit, "ENABLED", False)
    yield
    activity_audit.set_session_factory(None)


@pytest.fixture(autouse=True)
def pjud_block_marker_reset(monkeypatch):
    """No test inherits another test's "F5 rejection seen" marker.

    A leaked marker makes the next sync unit register a global PJUD pause, so
    later lawyers in the same cycle are skipped (flaky tope_abogado tests).
    """
    from app.services import pjud_bloqueo

    monkeypatch.setattr(pjud_bloqueo, "_pendiente", False)


@pytest.fixture(autouse=True)
def clear_case_scope_cache():
    """Drop cached case scopes so no test sees another test's visibility."""
    from app.services.lawyer_roster import clear_case_scope_cache as _clear

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def egress_guard_off(monkeypatch):
    """Guard off (empty list) for every test, and no guard state leaks across tests.

    Tests of the guard itself set FORBIDDEN_EGRESS_IPS explicitly.
    """
    from app.config import settings
    from app.services import egress_guard

    monkeypatch.setattr(settings, "FORBIDDEN_EGRESS_IPS", "")
    monkeypatch.setattr(settings, "ALLOWED_EGRESS_IPS", "")
    # The allow-list DB read must never reach a real database from the suite.
    monkeypatch.setattr(egress_guard, "_session_factory", TestingSessionLocal)
    egress_guard.reset_state()
    yield
    egress_guard.reset_state()


@pytest.fixture(autouse=True)
def reset_circuit_breaker_registry():
    """Clear the global CB registries before each test to prevent state leakage.

    Uses sys.modules to avoid the name shadowing caused by the resilience
    package __init__.py re-exporting `circuit_breaker` as a function.
    """
    import sys
    # Ensure modules are imported so they appear in sys.modules
    import app.scrapper.pjud.resilience.circuit_breaker  # noqa: F401
    import app.scrapper.pjud.resilience.integration  # noqa: F401
    cb_mod = sys.modules["app.scrapper.pjud.resilience.circuit_breaker"]
    integ_mod = sys.modules["app.scrapper.pjud.resilience.integration"]
    cb_mod._circuit_breakers.clear()
    integ_mod._circuit_breakers.clear()
    yield
    cb_mod._circuit_breakers.clear()
    integ_mod._circuit_breakers.clear()


@pytest.fixture
def mock_scraper():
    """Lightweight scraper mock — avoids Playwright startup in unit tests."""
    from unittest.mock import AsyncMock, MagicMock
    from app.services.pjud_session import PJUDSession
    scraper = MagicMock()
    scraper.login_with_token = AsyncMock(
        return_value=PJUDSession.create(
            rut="12345678-9",
            cookies=[{"name": "PHPSESSID", "value": "abc", "domain": ".pjud.cl"}],
            lawyer_id=0,
            auth_method="captcha",
        )
    )
    scraper.start = AsyncMock()
    scraper.stop = AsyncMock()
    scraper.close = AsyncMock()
    return scraper
