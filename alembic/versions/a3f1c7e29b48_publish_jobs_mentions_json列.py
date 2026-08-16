"""publish_jobs 加 mentions_json 列(正文末尾 @ 账号)

Revision ID: a3f1c7e29b48
Revises: c8e1a4f79b23
Create Date: 2026-08-16 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3f1c7e29b48'
down_revision: Union[str, Sequence[str], None] = 'c8e1a4f79b23'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema:publish_jobs 加 mentions_json 列(**只加列,不动数据、不改既有列**)。

    存的是"这篇笔记要 @ 哪几个账号"的昵称列表 JSON 串;nullable —— 存量任务全是 NULL,
    发布链路见到 NULL 就当"不 @",行为与本次改动前逐字节一致。**不给它填默认三薯**:
    那些任务建的时候调用方根本没有这个选项,替它们补上等于偷改已排队任务的内容。

    ⚠️ 本仓有「代码落盘即生效、库无列即崩全链」的事故在案(2026-08-13):account_worker
    每派生一个子进程都从磁盘重读代码,合并即生效,而迁移不会自己跑。**部署顺序必须是
    先 ``alembic upgrade head`` 再让新代码上线**。
    """
    op.add_column('publish_jobs', sa.Column('mentions_json', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema:删掉 mentions_json 列。"""
    op.drop_column('publish_jobs', 'mentions_json')
