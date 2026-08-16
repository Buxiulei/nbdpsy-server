"""error-codes 分组 REST(1 端点):浏览器层失败码 → 语义 → 处置建议,只读全表。

在这个端点之前,调用方拿到一个失败码只能去 grep 源码猜"该重试还是该换目标"——本周
因此误判两次(``quote_target_not_quotable`` 被当成硬边界、``quote_card_select_not_applied``
差点被当成可重试)。表本身与判据理由全在 ``app.browser.error_codes``,本文件只做视图组装。

**纯内存读,零成本**:不查库、不起浏览器,可随意调、可开机缓存。
"""

from fastapi import APIRouter

from app.browser import error_codes

router = APIRouter()

MANIFEST_ENTRIES = [
    {
        "method": "GET", "path": "/api/error-codes",
        "summary": "浏览器层失败码注册表:码 → 语义 → 处置建议(retry/换目标/转人工/别自动处置)",
        "admin_only": False,
        "params": {},
        "returns": "{stats:{total, retry, retry_via_update_page, change_target, manual, "
                   "investigating, confidence_high, confidence_provisional}, "
                   "remediations:{枚举值: 该怎么办}, confidences:{枚举值: 可信到什么程度}, "
                   "codes:{码: {meaning, remediation, confidence, note?}}, note}",
        "errors": "401=缺 apikey",
        "notes": "**用途**:任务失败后拿 reason 开头那截码来查,直接得到机读的处置分支,"
                 "不必再去 grep 源码猜语义。reason 形如 `code: 中文现场`,取冒号前那截查表;"
                 "查不到的码说明它绕过了注册表(CI 有闸,正常不该发生),按 investigating 处理。"
                 "**纯内存读**,零成本。"
                 "⚠️ 四条读数纪律:"
                 "① **remediation 是唯一该看的字段**:retry=瞬态可原样重试;"
                 "retry_via_update_page=发布路径坏了但更新页通(先发布,再去更新页做同一件事);"
                 "change_target=对这个目标永远不会成功,换目标或放弃这一格;"
                 "manual=需要人介入(重登 / 人工分辨);"
                 "**investigating=成因未明,既不要自动重试也不要判定目标不可用**——"
                 "自动重试可能在给平台喂重复动作;"
                 "② **confidence=provisional 的条目不要写死自动化分支**:证据不足或曾被推翻。"
                 "change_target 只会出现在 high 上(误判会把还能救的目标判死),这一条有测试钉死;"
                 "③ **首版 96% 是 investigating,这是事实不是缺陷**:只有拿到生产实证或人工"
                 "操作验证的码才给裁决,猜一个 remediation 比留空更危险——本周两次误导错的"
                 "不是「没写」,是「写了个想当然的」;"
                 "④ **note 字段是血的教训**,有 note 的条目动手前先读:它记的是这个码曾经被"
                 "怎么误判、被什么证据推翻。特别是 `note_not_found` —— 该码在删除与互刷两处"
                 "复用且语义不同,表里的裁决只对删除场景有实证。",
    },
]

_NOTE = (
    "本表只回答「拿到这个码下一步该干什么」,不复述现场细节(哪张卡、滚了几次)——"
    "那些留在 reason 文案里。新增错误码必须入册,由 tests/test_error_codes_registry.py 钉死。"
)


@router.get("/api/error-codes")
async def error_codes_endpoint() -> dict:
    """失败码注册表全表(纯内存读)。"""
    return {
        "stats": error_codes.registry_stats(),
        "remediations": error_codes.REMEDIATIONS,
        "confidences": error_codes.CONFIDENCES,
        "codes": error_codes.ERROR_CODES,
        "note": _NOTE,
    }
