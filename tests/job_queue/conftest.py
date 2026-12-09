"""
The job queue tests run against a real local Postgres, because the point is how the queries behave.
They're skipped if there's no test database. It gets wiped, so anything not named *_test is refused.
"""

import os

import psycopg
import pytest

from auto_archiver.job_queue import db, migrate

TEST_URL = os.environ.get("AA_TEST_DATABASE_URL", "postgresql://bob:password@localhost:5432/auto_archiver_test")


@pytest.fixture(scope="session")
def schema():
    try:
        conn = db.connect(TEST_URL)
    except psycopg.OperationalError as e:
        pytest.skip(f"No test database: {e}")
    with conn:
        name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
        assert name.endswith("_test"), f"Refusing to wipe {name}"
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        migrate.migrate(conn)
        # test only: every sheet a test adds is in organisation 1, which conn puts in the hms pool, so the tests'
        # workers claim it
        conn.execute("ALTER TABLE sheets ALTER COLUMN organisation_id SET DEFAULT 1")


@pytest.fixture(autouse=True)
def test_env_file(tmp_path, monkeypatch):
    """Every test runs in a folder whose .env is the test database, so none can reach a real one"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"AA_DATABASE_URL={TEST_URL}\n")


@pytest.fixture(autouse=True)
def fresh_sync_logs(monkeypatch):
    """
    sync only logs a line when it changes, so each test starts with nothing logged. And it reads every tab every pass,
    so a test can sync the same quiet tab twice (test_sync_reading's due tab tests set QUIET_TAB_SECONDS back)
    """
    from auto_archiver.job_queue import sync

    sync._last_logged.clear()
    sync._last_read.clear()
    # open_spreadsheet keeps its clients, and tests patch gspread.service_account with their own
    sync._clients.clear()
    monkeypatch.setattr(sync, "QUIET_TAB_SECONDS", 0)


@pytest.fixture(autouse=True)
def fresh_stage():
    """set_stage remembers the process's step, so each test starts with none"""
    from auto_archiver.job_queue import stage

    stage._step = None


@pytest.fixture
def database_url() -> str:
    return TEST_URL


@pytest.fixture
def conn(schema):
    with db.connect(TEST_URL) as conn:
        conn.execute(
            "TRUNCATE sheets, jobs, sheet_writes, admin_alerts, heartbeats, workers, organisations RESTART IDENTITY CASCADE"
        )
        conn.execute("INSERT INTO organisations (name, pool) VALUES ('Test organisation', 'hms')")
        # pools aren't truncated, so undo any test's shared pool, and the migration's hms one
        conn.execute("UPDATE pools SET shared = false")
        # site_limits isn't truncated either, so undo any test's db.pause_site (no migration adds a 0)
        conn.execute("DELETE FROM site_limits WHERE max_running = 0")
        # the worker names the tests use, all in the hms pool
        for name in ("vm1", "vm2", "vm3", "worker41", "worker42", "glanworker1", "glanworker2"):
            conn.execute("INSERT INTO workers (name, pool) VALUES (%s, 'hms')", (name,))
        yield conn
