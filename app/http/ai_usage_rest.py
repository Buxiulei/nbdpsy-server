"""ai-usage 分组 REST(1 端点,仅 admin):AI 用量台账按游标增量拉取。

消费方是 NBDpsy 管理后台的「LLM 监控」页(设计见 NBDpsy 仓
`docs/2026-07-28-LLM用量监控真实现-设计方案.md` §3.2/§3.3):它的 scheduler 每 30
分钟带 admin apikey 调本端点,以**对端自增 id 为游标**增量拉走本服务的生图用量,
写进自己的账本并按价目表估成本。

两条契约取舍:

- **只吐原始行,不做聚合**。聚合口径统一留在消费方一侧算——两个库各算一套口径必然漂移。
- **游标用自增 id 而非时间戳**。双库时钟漂移下时间戳游标会漏拉/重拉;id 单调不复用
  (建表带 AUTOINCREMENT)则天然不漏不重。
"""

from fastapi import APIRouter, Query

from app.auth.context import current_operator
from app.auth.guards import require_admin
from app.core.db import get_session
from app.services import ai_usage
from app.services.ai_usage import row_view

router = APIRouter()

MANIFEST_ENTRIES = [
    {
        "method": "GET", "path": "/api/admin/ai-usage",
        "summary": "[管理员] 按游标增量拉取 AI 用量台账(生图 usage,供外部成本监控)",
        "admin_only": True,
        "params": {"after_id": "query,int=0(只返 id 大于它的行;首次传 0)",
                   "limit": "query,int=500(1-1000)"},
        "returns": '{rows:[{id,created_at,kind,model,request_kind,input_tokens,'
                   'output_tokens,image_input_tokens,text_input_tokens,'
                   'cached_input_tokens,image_count,image_size,image_quality,'
                   'success,job_id,error}], count, next_after_id}',
        "errors": "403=非管理员",
        "notes": "增量拉取:把上次返回的 next_after_id 作为下次的 after_id,拉到 count<limit "
                 "即追平(无新行时 rows 为空、next_after_id 原样回传)。行按 id 升序,id 单调"
                 "不复用故不漏不重。**成功与失败都有行**:success=false 的行 image_count=0、"
                 "error 给失败分类，超时等场景无法据此判断是否计费。**token 字段为 null = 上游"
                 "没返回 usage**(如实'未记录',不是 0/免费),按 null 处理别当零值累加。"
                 "created_at 是该次调用的事件时刻、带 +00:00 显式 UTC 偏移(不是拉取时刻)。",
    },
]


@router.get("/api/admin/ai-usage")
async def list_ai_usage_endpoint(
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=1000),
) -> dict:
    """按 id 游标增量吐用量台账原始行(admin only)。"""
    require_admin(current_operator())
    async with get_session() as session:
        rows = await ai_usage.list_after(session, after_id=after_id, limit=limit)
    views = [row_view(r) for r in rows]
    return {
        "rows": views,
        "count": len(views),
        # 无新行时原样回传入参游标,消费方无需特判即可继续轮询
        "next_after_id": views[-1]["id"] if views else after_id,
    }
