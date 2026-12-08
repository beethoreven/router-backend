"""Test setup every app shares. Each app keeps its own fixtures in tests/<app>/conftest.py.

- Tests that need Postgres use the `empty_database` fixture: a throwaway database named by
  TEST_DATABASE_URL (locally: `tools/local_db.sh start`). Without it those tests are skipped.
  **Never point it at a real database**: the run creates and drops databases on its server.
- Run everything before pushing — every app, not only yours (README):
      TEST_DATABASE_URL=postgresql://postgres@localhost:5434/amd_test .venv/bin/python -m pytest

★ Each run gets its own database: the first import below creates `<name>_run_<pid>` next to the
  database TEST_DATABASE_URL names, every test in the run uses that copy, and the end of the run
  drops it. The named database itself is never written to, so two checkouts (or two windows)
  running the tests at the same time can't empty each other's tables, and nothing kept in the
  named database is lost. Copies left by a run that was killed are dropped by the next run.
"""

from __future__ import annotations

import os

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

_RUN_MARK = "ROUTER_BACKEND_TEST_RUN_DB"  # set once the run's database exists (conftest may be imported twice)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _run_database(base_url: str) -> str:
    """Create this run's database next to the one base_url names and return its URL."""
    base = conninfo_to_dict(base_url).get("dbname") or "postgres"
    name = f"{base}_run_{os.getpid()}"
    with psycopg.connect(base_url, autocommit=True) as conn:
        stale = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s", (f"{base}\\_run\\_%",)).fetchall()
        for (old,) in stale:
            pid = old.rsplit("_", 1)[-1]
            if pid.isdigit() and (int(pid) == os.getpid() or not _alive(int(pid))):
                conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(old)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return make_conninfo(base_url, dbname=name)


def _setup() -> str:
    if os.environ.get(_RUN_MARK):
        return os.environ["TEST_DATABASE_URL"]
    base_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not base_url:
        return ""
    url = _run_database(base_url)
    os.environ["TEST_DATABASE_URL"] = url
    os.environ[_RUN_MARK] = base_url
    return url


TEST_DATABASE_URL = _setup()


def pytest_sessionfinish(session, exitstatus):
    base_url = os.environ.get(_RUN_MARK)
    if not base_url:
        return
    name = conninfo_to_dict(os.environ["TEST_DATABASE_URL"])["dbname"]
    with psycopg.connect(base_url, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def empty_database() -> str:
    """This run's database URL, with the public schema emptied. Skips when TEST_DATABASE_URL isn't set."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set (tools/local_db.sh start)")
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    return TEST_DATABASE_URL
