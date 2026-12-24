"""`alembic upgrade head` must work on an empty database and on one the app already created."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from app.core.database import Base

BACKEND_DIR = Path(__file__).parent.parent


@pytest.fixture
def db_url(tmp_path):
    # Set TEST_MIGRATION_DATABASE_URL to an empty database to check another engine
    return os.environ.get("TEST_MIGRATION_DATABASE_URL") or f"sqlite:///{tmp_path}/m.db"


def alembic(db_url, *args):
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=BACKEND_DIR,
                          env={**os.environ, "DATABASE_URL": db_url}, capture_output=True, text=True)


def test_upgrade_creates_the_models_schema(db_url):
    result = alembic(db_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    # Fails if any table, column, index or constraint differs from the models
    check = alembic(db_url, "check")
    assert check.returncode == 0, check.stdout + check.stderr
    down = alembic(db_url, "downgrade", "base")
    assert down.returncode == 0, down.stderr


def test_upgrade_adopts_a_database_the_app_created(db_url):
    engine = create_engine(db_url)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO audit_logs (id, action, description) VALUES (1, 'KEEP', 'me')"))
    result = alembic(db_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    with engine.connect() as conn:
        assert conn.execute(text("SELECT action FROM audit_logs")).scalar() == "KEEP"
    assert inspect(engine).has_table("alembic_version")
    engine.dispose()
    alembic(db_url, "downgrade", "base")
