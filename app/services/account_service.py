"""账号服务层:列/查/改/删受托管小红书账号,全部经 RBAC 收窄到 caller 有权的账号。

约定(与 operator_service / cookie_service 一致):
- 使用调用方传入的 AsyncSession，不自开引擎。删除时由本服务管理写事务。
- list_accounts 用 visible_account_ids 过滤:admin 返全部,operator 仅其被 grant 的号。
- get/update 均先 assert_account_access:admin 放行,operator 无 access 抛 AccessDenied
  (账号不存在时 operator 亦得 AccessDenied,不泄露存在性)。
- update 只允许改安全字段(白名单,当前仅 name);login_cookies / user_id 等敏感字段禁止
  经此改动(须走 cookie_service 的 import 才落 cookie/身份),越界字段抛 ValueError。
- delete 仅管理员可用，清除账号和全部授权，保留任务及台账。
"""

from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.context import AccessDenied
from app.auth.guards import assert_account_access, require_admin, visible_account_ids
from app.core.errors import NotFoundError
from app.models.browser_job import BrowserJob
from app.models.operator import Operator, OperatorAccountAccess
from app.models.publish_job import PublishJob
from app.models.xhs_account import XhsAccount

# update_account 允许改写的安全字段白名单;其余(login_cookies/user_id/status 等)禁止经此改动。
_UPDATABLE_FIELDS = frozenset({"name"})


def account_view(account: XhsAccount) -> dict:
    """把账号序列化为对外元信息视图;刻意不含 login_cookies,避免泄露登录态。

    accounts 分组 MCP 工具与 /api/accounts REST 端点共用此视图,避免两处各写一份漂移。
    """
    return {
        "id": account.id,
        "name": account.name,
        "nickname": account.nickname,
        "user_id": account.user_id,
        "red_id": account.red_id,
        "avatar": account.avatar,
        "status": account.status,
        "cookie_status": account.cookie_status,
        "last_check_at": (
            account.last_check_at.isoformat() if account.last_check_at else None
        ),
        "last_login_at": (
            account.last_login_at.isoformat() if account.last_login_at else None
        ),
        "created_at": (
            account.created_at.isoformat() if account.created_at else None
        ),
    }


async def list_accounts(
    session: AsyncSession, operator: Operator
) -> list[XhsAccount]:
    """按 id 升序返回 operator 可见的账号;admin 全见,operator 仅其被 grant 的号。"""
    ids = await visible_account_ids(operator, session)
    stmt = select(XhsAccount).order_by(XhsAccount.id)
    if ids is not None:
        if not ids:
            return []
        stmt = stmt.where(XhsAccount.id.in_(ids))
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_account(
    session: AsyncSession, operator: Operator, account_id: int
) -> XhsAccount:
    """鉴权后返回单个账号;无 access 抛 AccessDenied,账号不存在抛 NotFoundError。"""
    await assert_account_access(operator, account_id, session)
    account = await session.get(XhsAccount, account_id)
    if account is None:
        raise NotFoundError(f"账号 {account_id} 不存在")
    return account


async def update_account(
    session: AsyncSession, operator: Operator, account_id: int, **fields
) -> XhsAccount:
    """鉴权后局部更新账号安全字段(当前仅 name);越界字段抛裸 ValueError,不存在抛 NotFoundError。

    fields 只允许 _UPDATABLE_FIELDS 内的键——传入 login_cookies/user_id 等敏感字段直接
    拒绝(ValueError),避免绕过 cookie_service 篡改登录态与身份。值为 None 的字段跳过不改。
    """
    await assert_account_access(operator, account_id, session)
    illegal = set(fields) - _UPDATABLE_FIELDS
    if illegal:
        raise ValueError(f"不允许更新字段: {', '.join(sorted(illegal))}")
    account = await session.get(XhsAccount, account_id)
    if account is None:
        raise NotFoundError(f"账号 {account_id} 不存在")
    for key, value in fields.items():
        if value is not None:
            setattr(account, key, value)
    await session.commit()
    return account


async def delete_account(
    session: AsyncSession, operator: Operator, account_id: int,
    *, expected_name: str | None = None, expected_user_id: str | None = None,
) -> None:
    """管理员全局移除账号，持有写锁期间核对授权、目标身份与在途任务。"""
    require_admin(operator)
    async with session.begin():
        # SQLite 的 SELECT FOR UPDATE 不加锁，须在核对前取得写锁。
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(text("BEGIN IMMEDIATE"))
        admin = await session.scalar(
            select(Operator.id).where(
                Operator.id == operator.id, Operator.apikey_hash == operator.apikey_hash,
                Operator.enabled.is_(True), Operator.role == "admin",
            ).with_for_update()
        )
        if admin is None:
            raise AccessDenied("需要管理员权限")
        account = await session.get(XhsAccount, account_id, with_for_update=True)
        if expected_name is not None and (
            account is None or (account.nickname or account.name) != expected_name
            or account.user_id != expected_user_id
        ):
            raise HTTPException(412, "账号信息已变化，请刷新后重新核对")
        if account is not None:
            publishing = select(PublishJob.id).where(
                PublishJob.account_id == account_id,
                PublishJob.status.in_(("pending", "publishing")),
            ).exists()
            browsing = select(BrowserJob.id).where(
                BrowserJob.account_id == account_id,
                BrowserJob.status.in_(("queued", "running")),
            ).exists()
            if await session.scalar(select(publishing | browsing)):
                raise HTTPException(409, "该账号还有排队或执行中的任务，请处理后再删除")
        await session.execute(
            delete(OperatorAccountAccess).where(OperatorAccountAccess.xhs_account_id == account_id)
        )
        if account is not None:
            await session.delete(account)
