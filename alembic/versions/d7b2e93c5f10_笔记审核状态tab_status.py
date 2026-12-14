"""笔记审核状态 tab_status:把「审核未通过」与「私密」分开记

Revision ID: d7b2e93c5f10
Revises: a3f1c7e29b48
Create Date: 2026-09-03 10:55:00.000000

台账此前只有 permission_code(0=公开/1=仅自己可见),表达不了**审核状态**这条独立的轴。
2026-09-03 实测撞上:主号「心理咨询|招募来访」与号11「找心理咨询师好难」被平台判
**未通过**(``tab_status=3``,带 punish_reason),但它们的 ``permission_code`` 仍是 0
——平台视角里"权限是公开的,只是没过审"。于是台账把它们当公开笔记,补量每个号每天各
白开一次浏览器去找一篇**访客根本看不到**的笔记。

⚠️ 为什么不能改 permission_code 凑合:``note_ledger`` 每次同步都会用平台值覆盖它
(note_ledger.py:394-397),平台报的仍是 0,改完下一轮就被冲掉——是**假修复**。
必须落一列独立的 tab_status,由同步按平台原值写入。

可空:None = 未知(老行同步一次即补齐),既有行为一字不变,故不需要 server_default。
存平台原值不自造枚举(实测 1=已发布 / 2=审核中 / 3=未通过,其余档位语义未验证)。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd7b2e93c5f10'
down_revision: Union[str, Sequence[str], None] = 'a3f1c7e29b48'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """加一列可空整数;不 seed 任何值(下一次台账同步按平台原值补齐)。"""
    op.add_column(
        'published_notes',
        sa.Column('tab_status', sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('published_notes', 'tab_status')
