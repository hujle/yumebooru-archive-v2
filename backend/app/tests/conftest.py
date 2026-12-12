import os
import tempfile
from pathlib import Path

# Use an isolated test database so prior runs / production .env values do not
# leak into the test suite.
_TEST_DB_PATH = Path(tempfile.gettempdir()) / "yume_archive_test.sqlite"
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"

# Force predictable test values. Because pydantic-settings may have already
# loaded the checked-in .env file, override the live Settings object directly.
from app.config import settings  # noqa: E402

settings.debug = True
settings.admin_password = "test-admin-password"
settings.database_url = f"sqlite:///{_TEST_DB_PATH}"

# Remove any stale test database so seed_admin and schema creation start fresh.
try:
    _TEST_DB_PATH.unlink(missing_ok=True)
except OSError:
    pass

# Create tables once so tests that use SessionLocal before entering TestClient
# (e.g. to set up a user) have a schema to work with.
from app.models import Base, engine  # noqa: E402
Base.metadata.create_all(bind=engine)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limits_and_sessions():
    """Isolate tests from in-memory rate-limit/session state."""
    from app import auth

    auth._RATE_BUCKETS.clear()
    auth._SESSIONS.clear()
    yield
    auth._RATE_BUCKETS.clear()
    auth._SESSIONS.clear()
