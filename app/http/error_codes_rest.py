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
        "returns": "{stats:{total, retry, retry_via_update_page, fix_request, change_target, "
                   "manual, investigating, confidence_high, confidence_provisional}, "
                   "remediations:{枚举值: 该怎么办}, confidences:{枚举值: 可信到什么程度}, "
                   "codes:{码: {meaning, remediation, confidence, note?, "
                   "scenes?:[{match, meaning, remediation, confidence, note?}]}}, note}",
        "errors": "401=缺 apikey",
        "notes": "**用途**:任务失败后拿 reason 开头那截码来查,直接得到机读的处置分支,"
                 "不必再去 grep 源码猜语义。reason 形如 `code: 中文现场`,取冒号前那截查表;"
                 "查不到的码说明它绕过了注册表(CI 有闸,正常不该发生),按 investigating 处理。"
                 "**纯内存读**,零成本。"
                 "⚠️ 五条读数纪律:"
                 "① **remediation 是唯一该看的字段**:retry=瞬态可原样重试;"
                 "retry_via_update_page=发布路径坏了但更新页通(先发布,再去更新页做同一件事);"
                 "**fix_request=请求本身写错了**(必填项没给/值越界/id 不存在/名字冲突),"
                 "照回执改入参重发,原样重试永远同样结果、也不必转人工;"
                 "change_target=对这个目标永远不会成功,换目标或放弃这一格;"
                 "manual=需要人介入(重登 / 人工分辨);"
                 "**investigating=成因未明,既不要自动重试也不要判定目标不可用**——"
                 "自动重试可能在给平台喂重复动作;"
                 "② **有 scenes 的码必须拿整条 reason 去匹配**,不能只看表层:"
                 "那是**一码多义**的码,表层裁决只是认不出场景时的保守回落。"
                 "拿 scenes[].match 与**冒号后那截现场文案的开头**比(前缀,不是整串找子串),"
                 "命中哪支用哪支的裁决,一支都不命中就用表层的保守回落。"
                 "`note_not_found` 就是这样——现场文案以「笔记管理页」开头判 manual"
                 "(删除场景,免删直发),以「发布者主页」开头判 investigating"
                 "(互刷场景**有假阳性在案**,别拿它熔断篇目)。"
                 "⚠️ **必须锚在开头**:两个发射点都把用户可控的笔记标题内插进 reason,"
                 "整串找子串时,一篇叫《笔记管理页怎么用》的笔记在互刷里失败会被串成删除场景,"
                 "凭一个标题就判出 manual/high;"
                 "③ **confidence=provisional 的条目不要写死自动化分支**:证据不足或曾被推翻。"
                 "change_target 与 fix_request 只会出现在 high 上,这两条有测试钉死;"
                 "④ **investigating 占比高是事实不是缺陷**:只有拿到生产实证或人工操作验证的"
                 "码才给裁决,猜一个 remediation 比留空更危险——本周两次误导错的不是「没写」,"
                 "是「写了个想当然的」。这个数字只反映真正的未知,入参校验类不占它(走 fix_request);"
                 "⑤ **note 字段是血的教训**,有 note 的条目动手前先读:它记的是这个码曾经被"
                 "怎么误判、被什么证据推翻。",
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
