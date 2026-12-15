"""SQLite 删除账号后不再复用其编号，避免关联旧号的历史记录。"""

from alembic import op


revision = "62d96d16ab1b"
down_revision = "e4c8a1f36d92"
branch_labels = None
depends_on = None


def _rebuild(autoincrement: bool) -> None:
    conn = op.get_bind()
    if conn.dialect.name != "sqlite":
        return

    # sqlite3 默认不会为 DDL 开事务。先拿写锁，连同 Alembic 的版本号一起提交或回滚。
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    with op.batch_alter_table(
        "xhs_accounts", recreate="always", table_kwargs={"sqlite_autoincrement": autoincrement},
    ):
        pass

    if autoincrement:
        # 旧库中最大的账号可能已被删除，甚至账号表已空。保留所有台账引用过的编号。
        conn.exec_driver_sql("DELETE FROM sqlite_sequence WHERE name='xhs_accounts'")
        conn.exec_driver_sql("""
            INSERT INTO sqlite_sequence(name, seq)
            SELECT 'xhs_accounts', COALESCE(MAX(last_id), 0) FROM (
                SELECT MAX(id) AS last_id FROM xhs_accounts
                UNION ALL SELECT MAX(xhs_account_id) FROM operator_account_access
                UNION ALL SELECT MAX(account_id) FROM publish_jobs
                UNION ALL SELECT MAX(account_id) FROM browser_jobs
                UNION ALL SELECT MAX(account_id) FROM published_notes
                UNION ALL SELECT MAX(account_id) FROM note_metrics
                UNION ALL SELECT MAX(account_id) FROM note_metrics_daily
                UNION ALL SELECT MAX(account_id) FROM note_deletions
                UNION ALL SELECT MAX(account_id) FROM risk_events
                UNION ALL SELECT MAX(account_id) FROM retention_runs
                UNION ALL SELECT MAX(account_id) FROM audience_events
                UNION ALL SELECT MAX(account_id) FROM audience_sync_state
                UNION ALL SELECT MAX(actor_account_id) FROM note_interactions
                UNION ALL SELECT MAX(source_account_id) FROM content_archive
            )
        """)


def upgrade() -> None:
    _rebuild(True)


def downgrade() -> None:
    _rebuild(False)
