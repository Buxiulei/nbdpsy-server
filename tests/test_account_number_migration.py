"""账号删除后再接入，新号不能继承旧号的发布、互动或授权记录。"""

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.xhs_account import XhsAccount

_PREVIOUS = "e4c8a1f36d92"
_REVISION = "62d96d16ab1b"
_INSERT = """INSERT INTO xhs_accounts(name, user_id, status, cookie_status, created_at)
             VALUES ('测试账号', ?, 'active', 'valid', '2026-12-15')"""


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    path = tmp_path / "accounts.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(cfg, _PREVIOUS)
    return path, cfg


def test_create_all_does_not_reuse_last_id(tmp_path):
    path = tmp_path / "new.db"
    engine = create_engine(f"sqlite:///{path}")
    XhsAccount.__table__.create(engine)
    engine.dispose()
    with sqlite3.connect(path) as db:
        first = db.execute(_INSERT, ("a",)).lastrowid
        db.execute("DELETE FROM xhs_accounts")
        assert db.execute(_INSERT, ("b",)).lastrowid > first


def test_roundtrip_preserves_account_and_partial_index(old_db):
    path, cfg = old_db
    with sqlite3.connect(path) as db:
        db.execute(_INSERT, ("a",))
        db.execute("""UPDATE xhs_accounts SET managed=1, note_cap=30,
                   login_cookies='test-only', interaction_daily_limit=7""")
        original = db.execute("SELECT * FROM xhs_accounts").fetchall()
        columns = db.execute("PRAGMA table_info(xhs_accounts)").fetchall()
    for run, version in [(command.upgrade, _REVISION), (command.downgrade, _PREVIOUS),
                         (command.upgrade, _REVISION)]:
        run(cfg, version)
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT * FROM xhs_accounts").fetchall() == original
            assert db.execute("PRAGMA table_info(xhs_accounts)").fetchall() == columns
            ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='xhs_accounts'").fetchone()[0]
            assert ("AUTOINCREMENT" in ddl) == (version == _REVISION)
            index = db.execute("PRAGMA index_list(xhs_accounts)").fetchone()
            assert index[1:] == ("uq_xhs_account_user_id", 1, "c", 1)
    with sqlite3.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(_INSERT, ("a",))
        db.execute(_INSERT, (None,))
        last = db.execute(_INSERT, (None,)).lastrowid
        db.execute("DELETE FROM xhs_accounts WHERE id=?", (last,))
        assert db.execute(_INSERT, ("b",)).lastrowid > last


@pytest.mark.parametrize("table, column", [
    ("operator_account_access", "xhs_account_id"),
    ("publish_jobs", "account_id"),
    ("note_interactions", "actor_account_id"),
    ("content_archive", "source_account_id"),
])
def test_empty_accounts_reserve_ids_in_history(old_db, table, column):
    path, cfg = old_db
    with sqlite3.connect(path) as db:
        # 旧库已删掉最后一个账号，只剩关联记录。
        row = {name: "test" for _, name, _, required, default, pk
               in db.execute(f"PRAGMA table_info({table})") if required and not pk and default is None}
        row[column] = 42
        marks = ",".join("?" for _ in row)
        db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({marks})", tuple(row.values()))
    command.upgrade(cfg, _REVISION)
    with sqlite3.connect(path) as db:
        assert db.execute(_INSERT, ("b",)).lastrowid > 42
        assert db.execute(f"SELECT {column} FROM {table}").fetchall() == [(42,)]


def test_failed_version_write_rolls_back_rebuild(old_db):
    path, cfg = old_db
    with sqlite3.connect(path) as db:
        db.execute(_INSERT, ("a",))
        db.execute("""CREATE TRIGGER fail_upgrade BEFORE UPDATE ON alembic_version
                      BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
    with pytest.raises(IntegrityError, match="simulated failure"):
        command.upgrade(cfg, _REVISION)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (_PREVIOUS,)
        assert db.execute("SELECT user_id FROM xhs_accounts").fetchall() == [("a",)]
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='_alembic_tmp_xhs_accounts'"
        ).fetchone()
        db.execute("DROP TRIGGER fail_upgrade")
    command.upgrade(cfg, _REVISION)
