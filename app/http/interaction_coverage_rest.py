"""interaction-coverage 分组 REST(1 端点):矩阵互刷完成率总账。

老板 KPI:**池内每个账号的历史所有公开笔记,都要被其余每个账号点赞 + 收藏,完成率 100%**。
在这个端点之前,运营是逐号翻 ``/api/accounts/{id}/self-interactions`` 再手拼分母报数 ——
分母拼错过两次(拿指标视图当台账)。这里给一份与补量调度(``interaction_backfill.plan_round``)
同口径的权威数,口径与理由全在 ``app.services.interaction_coverage``,本文件只做鉴权收窄
与视图组装。

**纯 DB 读,不起浏览器**:三条 select 全量取回内存聚合,零会话成本、零风控暴露,可随意调。
"""

from datetime import datetime

from fastapi import APIRouter

from app.auth.context import current_operator
from app.auth.guards import visible_account_ids
from app.core.db import get_session
from app.services import interaction_coverage

router = APIRouter()

MANIFEST_ENTRIES = [
    {
        "method": "GET", "path": "/api/interaction-coverage",
        "summary": "矩阵互刷完成率总账:每篇公开笔记 × 池内其余每个号,做完了几格(纯 DB 读)",
        "admin_only": False,
        "params": {},
        "returns": "{generated_at, pool_size, unowned_notes, "
                   "accounts:[{account_id, name, public_notes, combos_total, combos_covered, "
                   "combos_pending, completion_pct(float|**null**), "
                   "unschedulable:{ledger_no_note_id, nonpublic, rejected}, zero_touch_notes, zero_touch_frozen}], "
                   "actors:[{account_id, name, done_skipped_combos, pending_combos}], "
                   "totals:{同 accounts 结构的聚合 + frozen:{held_notes, held_combos, paused_actors:[account_id], paused_combos, combos, ceiling_pct}}, note}",
        "errors": "401=缺 apikey",
        "notes": "**用途**:回答「互刷 KPI 到哪一步了、谁还欠多少活」,取代逐号翻 "
                 "self-interactions 手拼分母(分母拼错过两次)。与补量调度 plan_round 同口径。"
                 "**纯 DB 读**:不起浏览器、不消耗任何账号会话额度,可随意调。"
                 "⚠️ 六条读数纪律:"
                 "① **一格 = (一篇公开笔记, 一个非作者的池内号)**,不是一篇笔记 —— "
                 "combos_total = public_notes × (pool_size - 1);作者自己那格不存在,"
                 "他自己点的赞也不算覆盖;"
                 "② **分母笔记 = 未删除 + 有 note_id + permission_code=0**。permission_code "
                 "为 NULL 是**未知不是公开**,归 nonpublic 排除(把未知当公开就会对可能私密的"
                 "笔记去点赞);已删除的笔记平台上没有了,既不进分母也不进 unschedulable;"
                 "③ **covered 认 done 与 skipped**:skipped = 去点时平台上本来就是目标态,"
                 "对那个号来说赞就在那篇笔记上。只数 done 会少算一大半(生产 1215 done vs "
                 "1893 skipped);error 不算。**池外 actor 的行也不算** —— 退出矩阵的号点过的"
                 "赞不再顶 KPI;"
                 "④ **unschedulable 不进 combos_total 但要盯**:ledger_no_note_id 是台账行在、"
                 "平台 id 还没同步回来(运营动作 = 跑一次台账同步,同步完它们就进分母,"
                 "完成率会因此**下降**,那不是退步);nonpublic 是按「公开」口径主动排除;"
                 "**rejected 是平台判审核未通过**(tab_status=3,它 permission_code 仍是 0 —— "
                 "平台视角「权限公开、只是没过审」,而访客根本看不到)。⚠️ rejected 与 nonpublic "
                 "**必须分开读**:成因与运营动作完全不同(前者要改内容/走申诉,后者是我们自己"
                 "设的私密),混在一起会让人看到 nonpublic 涨就去查「谁把笔记设私密了」;"
                 "⑤ **zero_touch_notes 是分母内一格都没到位的篇**,⚠️ 它分**两态**,"
                 "别混着读:仍在派的那些确实是在选篇队列尾部(plan_round 按 first_seen_at "
                 "倒序,老笔记最后轮到),会被覆盖、不是漏了;而 **zero_touch_frozen** 是其中"
                 "**已被 hold 摘出候选、调度不会再碰**的篇,对它们「会被覆盖」这句话是**假的**。"
                 "2026-09-08 实测 zero_touch_notes=4 而这 4 篇 100% 都在 hold 名单里 —— "
                 "只读总数会得出「几乎都动过了」,真相是「唯一没动过的正是我们放弃派的那批」。"
                 "两个数相等就意味着零覆盖的篇全是我方主动不派,该去修定位能力(DEBT #3/#58)"
                 "而不是等它自然轮到;"
                 "⑤-3 ⚠️ **台账 error ≠ 平台上没做**:定位失败只说明我方没找到那篇,不说明那格没完成。2026-09-09 实据:一个号恢复派单后重做 12 格、**11 格直接回 skipped**(平台早已是目标态),此前它们一直当 error 躺着 ⇒ 真实覆盖率被低估且无法批量核查,只有走过去才会被纠正。⛔ 把 error 整体当「还欠着的活」排工期;"
                 "⑤-2 **totals.frozen 是「我们自己挡住的格子」**:held(篇进了 hold 名单)与 "
                 "paused(接单号进了 INTERACTION_PAUSED_ACTOR_IDS)。这些格**算在 combos_pending 里**"
                 "但调度不会派,不看这一档会把它们当成「还没干的活」。⚠️ held_combos 与 paused_combos "
                 "**不能相加**(一格可能两条都占,2026-09-08 实测重叠 11 格,相加高估约 8 倍),"
                 "要总量看 frozen.combos(并集)。⚠️ ceiling_pct 是**配置层上限**,不是"
                 "「把名单清空就能到 100%」——被暂停的号往往本身就做不动(DEBT #62),"
                 "解除后只会从「不派单」变成「派了必败」;"
                 "⑥ **completion_pct 在 combos_total=0 时是 null**,不是 100 也不是 0 —— "
                 "没有分母就没有完成率。⚠️ **排序/排行榜里 null 不能当 0、也不能当满分**,"
                 "要显式归到「算不出来」一组单列(当 100 会让一篇没发的新号顶在榜首、读起来"
                 "像「最好不用管」,当 0 会让它和真欠账的号混在一起——2026-08-17 前者真发生过)。"
                 "要分辨「没活可做」还是「有活没做」,读同一行的 combos_total:"
                 "null + combos_total=0 = 这个号还没有公开笔记,运营动作是去催内容不是催互刷。"
                 "totals 的完成率同规则(全池无公开笔记时也是 null),且**按格子重算**"
                 "不是各号完成率求平均(平均会让 7 篇的新号和 70 篇的主力号一样重)。"
                 "**池含全部账号**(不看 cookie 是否有效):KPI 说的是「池内每个号」。但 "
                 "plan_round 只派给 cookie_status=valid 的号 —— 失效号的 pending_combos "
                 "谁也接不走,先去恢复登录,别指望调度自己消化。"
                 "unowned_notes = 作者号已退出矩阵(账号行没了)的活笔记数:它们不进任何"
                 "账号行也不进 totals(调度同样永远不会再为它们派单),单独报数以免静默消失。"
                 "accounts 按 caller 可见账号收窄(admin 全见),**actors 出勤表始终是全池** "
                 "—— 收窄它会让某个号的 pending 凭空少掉,而「谁还没去点」正是它要回答的。",
    },
]


@router.get("/api/interaction-coverage")
async def interaction_coverage_endpoint() -> dict:
    """互刷完成率总账(纯 DB 读)。"""
    operator = current_operator()
    async with get_session() as session:
        account_ids = await visible_account_ids(operator, session)
        data = await interaction_coverage.compute_coverage(
            session, account_ids=account_ids
        )
    return {
        # naive UTC(与库内时间列同基准,与 self-interactions 的 first_at/last_at 一致)
        "generated_at": datetime.utcnow().isoformat(),
        **data,
        "note": interaction_coverage.COVERAGE_NOTE,
    }
