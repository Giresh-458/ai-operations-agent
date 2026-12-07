import os

# Configure the app before any test module imports it.
os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("OPENAI_API_KEY", "mock_key")
os.environ.setdefault("API_ACCESS_TOKEN", "test-token-for-ci-only-0123456789abcdef")
os.environ.setdefault("ALLOW_OFFLINE_MODE", "true")
# The suite drives approvals with one shared token and sends many requests quickly;
# dedicated tests re-enable separation of duties and rate limiting.
os.environ.setdefault("ALLOW_SELF_APPROVAL", "true")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "0")
os.environ.setdefault("RATE_LIMIT_TASKS_PER_MINUTE", "0")
os.environ.setdefault("RATE_LIMIT_PROVIDER_VALIDATION_PER_MINUTE", "0")

import pytest

from app.database import Base, engine
from scripts.seed_database import seed_data


@pytest.fixture(scope="session", autouse=True)
def setup_db():
    # Reset only the local SQLite test database so repeated test runs are isolated.
    # PostgreSQL CI uses a fresh disposable service database for each workflow run.
    if engine.dialect.name == "sqlite":
        Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    seed_data()
    yield
