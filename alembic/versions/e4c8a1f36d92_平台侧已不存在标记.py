"""平台侧已不存在标记:platform_missing_at + evidence

Revision ID: e4c8a1f36d92
Revises: d7b2e93c5f10
Create Date: 2026-09-08 10:05:00.000000

⛔ **不能复用 deleted_at**:那一列的语义是「**我们**删的 / 淘汰链收敛标记」,而这批是
「平台上已经没有了,但不是我们删的」——两件事,混用会让"谁删的"这个事实永远查不回来。
台账的设计原则是「只记录不删,台账是历史事实的记录」,所以这里加的是**另一层观测**:
我们在某个时刻直开笔记 URL,平台把它重定向到了 404。

判据(2026-09-08 实测,带对照组):
- 直开 `explore/{note_id}?xsec_token=...`,读**最终 URL**;
- 平台**主动重定向**到 404 即判不存在,两种写法都算:
  `explore?source=404` 与 `/404?source=note&noteId=...&errorCode=-510000`
  (⚠️ 只认第一种会漏掉 3/5,失效方向是"报不出问题");
- 对照:已知活着的笔记最终 URL **原样保留**且渲染出互动区 ⇒ 判据有区分力,不是"什么都判 404"。

可空 + 可逆:置 NULL 即恢复原状。evidence 存最终 URL 原文 + 取证方式,
让后来的人能复核这个判断是怎么下的,而不是只看到一个时间戳。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e4c8a1f36d92'
down_revision: Union[str, Sequence[str], None] = 'd7b2e93c5f10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """两列都可空;不 seed 任何值(谁标由取证结果说了算)。"""
    op.add_column('published_notes',
                  sa.Column('platform_missing_at', sa.DateTime(), nullable=True))
    op.add_column('published_notes',
                  sa.Column('platform_missing_evidence', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('published_notes', 'platform_missing_evidence')
    op.drop_column('published_notes', 'platform_missing_at')
