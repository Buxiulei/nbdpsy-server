"""浏览器层错误码注册表:码 → 语义 → remediation,供调用方**机读**。

**为什么有这个文件**(2026-08-14,债务台账 #1):浏览器层 170+ 个失败码散在 reason
字符串里,"这个失败该重试 / 该换目标 / 该转人工"的知识只活在文案里。本周因此翻车两次——
``quote_target_not_quotable`` 的"重试无用"被人工操作证伪、``quote_card_select_not_applied``
差点被标成可重试。调用方(运营 agent / 调度器)拿到一个码,没有任何机读的处置依据。

**这张表只回答一个问题**:拿到这个码,下一步该干什么。它**不**替代 reason 文案里的现场
细节(哪张卡、滚了几次、量到什么矩形)——那些留在原地,本表不改任何现有 reason 字符串。

**收录口径**:``app/browser/`` 与 ``app/services/`` 里所有进入回执 reason/error 的
snake_case 码,**两种发射形态都算**——写成 ``"码: 中文现场"`` 的串,和把码单独赋给
``reason`` 字段/形参的结构化形态(``reason = "码"`` / ``{"reason": "码"}`` /
``_fail_rest("码", …)``)。后者曾整族绕过守卫:守卫原先只认码后面那个冒号,于是
``topic_dropdown_*`` / ``comment_*_detached`` 这些真码一个都没被看见。少数**良性跳过**
(``no_cover_requested`` / ``no_crop_modal``)也在册:它们同样从这个字段出去,调用方
一样要认,语义写清「不是失败」比把它们藏起来安全。

**未收录清单**(有意不收,不是漏了):

* 生图层 ``app/imagegen/`` 的 5 个码——``anchor_read_failed`` / ``decode_failed`` /
  ``moderation_blocked`` / ``openai_image_call_failed`` / ``openai_image_edit_failed``。
  那是另一条链路(不起浏览器、不碰小红书会话),处置逻辑与本表这套不同族。
* HTTP 层的错误契约(400/401/403/…)——在 ``app/http/manifest.py`` 的 ``_ERROR_CONTRACT``。

**这张表的诚实**:只有拿到生产实证或人工验证的码才给出处置建议,剩下的一律
``investigating``。这不是偷懒,是本表的纪律——**写不出 remediation 就标 investigating,
绝不猜**。一个猜出来的 remediation 比没有更危险:上面那两次翻车,错的不是"没写",是
"写了个想当然的"。investigating 占比就该只反映**真正的未知**——所以入参校验类失败
(必填项没给、值越界、id 不存在)不占这个数,它们的处置是确定的,走 ``fix_request``。

**一码多义**:同一个码在不同场景语义相反时,用 ``scenes`` 分支承载(见
``note_not_found``),靠 reason 原文判别。表层裁决只能是保守回落,不能填某一支的裁决。

**新增错误码必须入册**(C 级流程止血):``tests/test_error_codes_registry.py`` 是闸,
新码不入册即红。
"""

# ---------------------------------------------------------------------------
# remediation 枚举:调用方拿到码之后该做什么。五个值互斥,不给"看情况"。
# ---------------------------------------------------------------------------

REMEDIATIONS: dict[str, str] = {
    "retry": "可直接重试:失败是瞬态的(时序/渲染/滚动没到位),同样的入参再来一次有希望成功。",
    "retry_via_update_page": "换更新页路径重试:发布路径上这一步坏了,笔记发出去之后在更新页做同一件事是通的。",
    "fix_request": "改请求重发:失败出在请求本身(必填项没给 / 值越界 / id 不存在 / 名字冲突),"
                   "照回执把入参改掉再发一次即可。**原样重试永远是同样的结果**,"
                   "也不必转人工——回执里通常已经把可用的取值列出来了。",
    "change_target": "换目标:对这个目标重试永远不会成功(平台侧的硬边界),要么换一个目标,要么放弃这一格。",
    "manual": "转人工:自动化到此为止,需要人介入(重新登录、人工分辨、平台侧已改变现状)。",
    "investigating": "成因未明,**不要自动处置**:既不要自动重试(可能在给平台喂重复动作),"
                     "也不要据此判定目标不可用。攒取证,等裁决。",
}

CONFIDENCES: dict[str, str] = {
    "high": "有生产实证或人工操作验证支撑,可据此写自动化分支。",
    "provisional": "暂定,证据不足或曾被推翻。写自动化分支前先确认本条有没有更新。",
}


def _e(meaning: str, remediation: str = "investigating",
       confidence: str = "provisional", note: str = "",
       scenes: list[dict] | None = None) -> dict:
    """一条注册项。默认值就是纪律:没裁决 = investigating/provisional。

    ``scenes`` 给**一码多义**的码用:同一个码在不同场景下语义与处置都不同,而两个场景
    的 reason 原文不一样,``lookup()`` 就能靠原文把它们分开。表层裁决是认不出场景时的
    保守回落,绝不能填某一个场景的裁决——那正是"一码两义"坑人的方式。
    """
    entry: dict = {
        "meaning": meaning, "remediation": remediation, "confidence": confidence
    }
    if note:
        entry["note"] = note
    if scenes:
        entry["scenes"] = scenes
    return entry


def _scene(match: str, meaning: str, remediation: str, confidence: str,
           note: str = "") -> dict:
    """一个场景分支。``match`` 是**码后现场文案开头**的判别前缀,不是整串子串。

    锚到开头是必须的:两个发射点都把用户可控的笔记标题内插进 reason,而两支的判别词
    恰好是对方文案里的常见词——整串找子串时,一个叫《笔记管理页怎么用》的笔记在互刷里
    失败,会被串成删除场景判 manual/high。判别词只在码后那一截的**开头**才是场景标志,
    出现在标题里只是巧合。
    """
    scene = {
        "match": match, "meaning": meaning,
        "remediation": remediation, "confidence": confidence,
    }
    if note:
        scene["note"] = note
    return scene


# ---------------------------------------------------------------------------
# 注册表本体。分族排列,族内按代码出现顺序。
# ---------------------------------------------------------------------------

ERROR_CODES: dict[str, dict[str, str]] = {

    # --- 引用笔记(quote):本周两次误导的案发现场,首批裁决最密的一族 -------------
    "quote_entry_not_found": _e("更新页上没有「引用笔记」入口"),
    "quoted_note_not_in_candidates_after_scroll": _e(
        "自家笔记路径:候选列表滚完仍没有台账里那篇目标笔记",
        "change_target", "high",
        note="候选窗口约 50 篇上限、按时间倒序,更老的笔记翻页也救不出来(债务台账 #3)。"
             "对这个目标重试等于白起一次会话。",
    ),
    "quoted_note_candidates_truncated": _e(
        "候选列表滚到封顶轮数仍在出新页,列表没被穷尽,「没找到」这个结论本身不可信"),
    "quote_other_tab_not_found": _e("引用弹窗里没有「他人笔记」tab"),
    "quote_other_input_not_found": _e("他人笔记 tab 里没有笔记链接输入框"),
    "quote_other_id_mismatch": _e("他人笔记检索返回空,或返回的 note_id 与请求的目标不符"),
    "quote_other_not_unique": _e("按 note_id 检索命中多张候选卡,无法确定唯一目标"),
    "quote_not_applied": _e("点了确认,但引用区回读仍是未设置态"),
    "quote_untitled_position_unverifiable": _e(
        "无标题笔记按位置定位时,接口条数与页面卡片数对不上,位置不可信"),
    "quote_untitled_index_out_of_range": _e("算出的无标题笔记卡片位置越出候选卡范围"),
    "quote_card_select_not_applied": _e(
        "点了候选卡、没出平台提示、确认钮也没解禁——没能确认选中",
        "investigating", "provisional",
        note="2026-08-14 差点被标成可重试。当前主要怀疑是**点击没命中候选卡**"
             "(0.24.4/0.24.5 已修一层几何,见 quote_card_offscreen),但这只是怀疑不是定论;"
             "在拿到成因之前不要自动重试——同族的 quote_target_not_quotable 已经证明过"
             "想当然的判据会错。",
    ),
    "quote_card_offscreen": _e(
        "候选卡滚了封顶次数仍未完整进入弹窗可视区,拒绝盲点",
        "retry", "high",
        note="修复后已自动重滚(卡片区外那族 bug),重试有意义。",
    ),
    "quote_target_not_quotable": _e(
        "点了候选卡,页面弹出平台侧「不可引用」提示",
        "investigating", "provisional",
        note="曾被标 change_target(判为平台硬边界),2026-08-14 被**人工手动操作成功**证伪——"
             "同一篇笔记(002c0c)人去点是能引用的。提示可能来自点击落在候选卡之外命中了别的"
             "元素,且 toast 容器会累加历史通知(读到的未必是这次点出来的)。"
             "**不能据此断定该笔记不可被引用。**",
    ),
    "quote_confirm_not_found": _e("引用弹窗里没有确认按钮"),
    "quote_confirm_disabled": _e("引用弹窗的确认按钮是禁用态,拒绝点击"),
    "quote_candidates_unavailable": _e(
        "打开引用弹窗后始终没收到候选笔记列表响应",
        "retry", "provisional",
        note="弹窗未开族(债务台账 #2):15 例中 14 例没有伴随的「滚不进」告警,成因未明。"
             "暂按瞬态处理可重试,但重试成功率没有实证支撑。",
    ),
    "quoted_note_not_in_candidates": _e("已加载的候选列表里没有目标笔记(未做滚动穷尽)"),
    "quote_card_not_unique_by_title": _e("弹窗里同标题候选卡多张,按标题无法确定唯一目标"),

    # --- 封面(cover) -----------------------------------------------------------
    "cover_failed_publish_aborted": _e(
        "发布任务里封面没设上,整单弃发——**一次「发布」都没点,这篇笔记没有发出去**",
        "investigating", "provisional",
        note="0.24.16 新增(老板 08-21 裁定「宁可不发,不发素脸」)。**本码只回答一件事:"
             "笔记没发出去**;该怎么办由 reason 里内插的**内层封面码**决定,拿那个码"
             "(cover_entry_not_found / cover_state_unreadable / …)回本表再查一次。"
             "⚠️ **别照着「失败就重发」的惯性无脑重发**:发布任务本身已按常规退避自动重试过"
             "(约 2/10/30 分钟三次),你看到 failed 时重试额度已经用光,再发一遍就是又一轮"
             "真号会话 + 视频重传。发布页的封面链**尚无真号实证**(0.24.16 首发,取证留给"
             "恢复发布后第一天),所以本码的成因分布完全未知,先把回执里的 observed"
             "(尤其 cover_section_html)反馈回来。"
             "已知安全的绕行是两步:**先不带 cover 发**(不传 cover 的发布路径一步都没改),"
             "笔记发出去之后再走 POST /api/accounts/{account_id}/note-components 的 cover "
             "给它换封面——那条更新页链有连续生产绿单。代价是笔记会先以平台首帧公开一小会儿。"
             "**草稿残留**:弃发时编辑器里躺着一篇填好的笔记,**平台会不会把它存成草稿、"
             "存了会不会在下次进发布页时冒出来,都没有取证过**(只知道网页版草稿存在服务器"
             "浏览器本地,运营在自己手机上看不到)。现有做法是不去管它——同族路径"
             "(发布门不通时同样是填好了不提交)之后的重试在生产上照常走完,重发本身也是"
             "重新打开发布页从头走一遍。撞上任何与草稿有关的现象请上报,那就是这条的取证。",
    ),
    "cover_exception": _e(
        "封面设置步抛异常中断",
        "investigating", "provisional",
        note="⚠️ **0.24.16 起裁决从 retry_via_update_page/high 降为 investigating/provisional,"
             "不是有人顺手改的**:旧裁决的依据是「发布路径 3/3 失败、同一动作在更新页 3/3 成功」"
             "(债务台账 #4),而支撑那个分裂的**发布页内联链已在 0.24.16 删除**——两条路径现在"
             "跑的是同一条弹窗链,「发布路径坏、更新页通」这个前提不再存在,旧证据不再描述任何"
             "活着的代码。新前提下本码只说明弹窗链抛了异常,成因未知。"
             "发射位置也变了:发布路径上它**不再单独出现**,会被包进 "
             "cover_failed_publish_aborted 一起报(整单弃发);单独看到它 = 更新页编辑链的"
             "封面那一格抛异常,失败只影响封面,笔记其余部分照常提交。",
    ),
    "cover_section_not_found": _e("页面上找不到封面区"),
    "cover_file_input_not_found": _e("点了上传位(或切到上传 tab)仍没等到 file input"),
    "cover_set_input_failed": _e("往封面 file input 灌图片文件失败"),
    "cover_preview_unchanged": _e("灌了封面图但封面区预览没有变化"),
    "cover_state_unreadable": _e("封面区在,但读不出当前封面是不是平台自动首帧"),
    "cover_already_custom": _e("当前已是自定义封面(不是平台自动首帧),不覆盖"),
    "cover_state_unexpected_custom": _e(
        "**发布页**读出「已是自定义封面」,但这是一篇还没发出去的新笔记,不可能已有自定义封面",
        "investigating", "provisional",
        note="0.24.16 新增,只在发布语境发射。它报的是**判据本身不可信**,不是笔记状态:"
             "同一个读数在更新页是幂等命中(cover_already_custom,零点击跳过),在发布页"
             "则说明 noCover 在这个页面上不是我们以为的含义,或者读到的根本不是封面区那个 "
             ".operator。**刻意不判 skipped**:放行的话调用方会以为封面已就位而照常发布,"
             "产出的正是这次整改要消灭的白封面。"
             "两种解释——「发布页结构本就不同」与「某个瞬时态(如平台正在生成推荐封面)」"
             "——目前**没有证据把它们分开**,所以既别据此判定发布页永远设不了封面,也别无界"
             "重跑。撞到它请把回执 observed 里的 cover_section_html 反馈回来:发布页封面区的"
             "真实结构至今没取证过,那段 HTML 就是钉死它的凭据。",
    ),
    "cover_entry_not_found": _e("悬停缩略图后仍找不到封面编辑入口"),
    "cover_entry_unreadable": _e("读取封面编辑入口时抛异常"),
    "cover_entry_text_mismatch": _e("封面编辑入口的文案与预期不符,疑似认错了元素"),
    "cover_entry_rect_unmeasurable": _e("封面编辑入口量不到矩形,拿不到落点,拒绝盲点"),
    "cover_modal_not_opened": _e("点了封面编辑入口但封面弹窗超时未打开"),
    "cover_upload_tab_not_found": _e("封面弹窗里没有上传 tab"),
    "cover_confirm_not_enabled": _e("灌了图但封面弹窗的确定按钮一直没变可用"),
    "cover_modal_not_closed": _e("点了确定但封面弹窗超时未关闭"),
    "cover_still_uploading": _e(
        "点了确定后「封面上传中」持续在场且封面区指纹一直没变,收敛窗口用满",
        "retry", "provisional",
        note="0.24.11 起语义收窄:只有「封面上传中」(我们这张图自己的进度)在场才发本码;"
             "「智能推荐封面生成中」是平台自家推荐图生成器的进度,与我们的上传无关,单独"
             "空转不再触发本码(job eb2602e7 它空转超过整个窗口,把一单已成功的换封面误判"
             "至此且未提交)。收尾判据现在是结果驱动:指纹变了立即提交,e21f68e3 那种慢收敛"
             "形态直接 done,根本走不到本码。仍收到本码时,「图已收下还没出结果」与「这次"
             "上传已卡死」两种解释与取证同等相容 —— 可原样重试**一次**,仍此态就停手排查,"
             "别无界重跑(每次重跑都是一次真号会话),故 confidence 降回 provisional。"
             + '**作为 cover_failed_publish_aborted 的内层码出现时,以外层裁决为准**(发布语境,0.24.16):笔记**没有发出去**,所以本条里' + "「原样重试一次」指的是**整单重发这条发布任务**"
             "(不是重跑封面这一步——那一步不能单独重跑,它活在那次浏览器会话里);"
             "「重试后仍此态就停手排查」这条不变,而且在发布语境里更硬:发布任务本身已按"
             "退避自动重试过三次,你看到 failed 时额度已经用光。",
    ),
    "cover_state_unreadable_after_confirm": _e(
        "点了确定、弹窗已关,但收敛窗口内封面区现状一直读不出(.operator 判据取不到)",
        "investigating", "provisional",
        note="0.24.11 新增:与 cover_preview_unchanged 划清界限 —— 那条是**观测到没变**,"
             "本码是**判不出**(换没换成不知道)。把「读不出」写成「没变」是拿缺席当证据,"
             "会指挥调用方按一个从未观测到的事实去重跑真号会话。先查页面/会话是不是还活着,"
             "再用只读方式(read-components / notes/extract)核实况,不要无脑重试。"
             + '**作为 cover_failed_publish_aborted 的内层码出现时,以外层裁决为准**(发布语境,0.24.16):笔记**没有发出去**,所以本条里' + "「去 read-components / notes/extract 核实况」"
             "**不适用**——没有笔记可核(它压根没发出去),那条指引是给更新页写的。"
             "发布语境下本码的处置回到外层:查页面/会话还活不活着,别自动重发。",
    ),

    # --- 笔记级(note_ 前缀) -----------------------------------------------------
    "note_not_found": _e(
        "在列表页按 note_id 或标题找不到这篇笔记的卡片",
        "investigating", "provisional",
        note="⚠️ **本码一码两义,处置必须看 reason 原文**(见 scenes):删除场景与互刷场景"
             "复用了同一个码,而两者的裁决相反。表层这条是**认不出场景时的保守回落**,"
             "不是任一场景的裁决——拿裸码查表得不到可用的处置,请把整条 reason 传给 "
             "lookup()。拆码要改 reason 字符串,已排进 A1 几何统一层批次(那时这些文件"
             "本来就要动),不在此版撞在飞分支。",
        scenes=[
            _scene(
                "笔记管理页",
                "删除场景:笔记管理页里找不到要删的那个标题",
                "manual", "high",
                note="A 型「平台收走」——笔记在平台侧已经不在了,免删直发即可,"
                     "重试只会重复确认它不在。",
            ),
            _scene(
                "发布者主页",
                "互刷场景:发布者主页里找不到要互动的那篇笔记卡",
                "investigating", "provisional",
                note="**有假阳性在案**:2026-08-14《为什么心理咨询不给建议》被三票误判"
                     "熔断,笔记实际还在。不要据此判定笔记已消失、更不要拿它去熔断篇目。",
            ),
        ],
    ),
    "note_card_no_box": _e("命中了笔记卡但取不到坐标,拒绝盲点"),
    "note_open_failed": _e("点开笔记后互动栏没有出现"),
    "note_not_locatable": _e(
        "平台列表里没有该 note_id 且标题兜底也定位不到(标题为空 / 同题多张)"),
    "note_components_all_failed": _e("请求的组件或话题一项都没确认生效"),
    "note_edit_aborted_before_submit": _e(
        "编辑步(破坏性编辑 / 保留话题重挂)失败,已放弃提交:一次发布都没点,笔记原样未动"),
    "note_collection_exception": _e("笔记合集创建任务抛异常中断"),
    "note_id_missing": _e("请求 payload 里没有 note_id", "fix_request", "high"),
    "note_not_eligible": _e(
        "该笔记不在本号台账里,或不是公开笔记(只处理 permission_code=0)",
        "fix_request", "high",
        note="换一篇本号的公开笔记重发;确信笔记是本号的就先跑一次台账同步。"),

    # --- 合集(collection / 播客合集) ---------------------------------------------
    "collection_already_absent": _e("该笔记本就不在任何合集里,零点击"),
    "collection_remove_unverifiable": _e(
        "合集区文案读得出但无法确认它就是目标合集,拒绝盲点移出"),
    "collection_in_another_not_target": _e("该笔记在别的合集里,不是要移出的那个"),
    "collection_chip_vanished": _e("滚动后合集展示条不见了,拒绝盲点"),
    "close_icon_not_found_after_hover": _e("悬停合集展示条后仍查不到移出用的 × 图标"),
    "collection_remove_unknown_modal": _e("点 × 后冒出未验证过的弹窗,拒绝继续"),
    "collection_not_removed": _e("点了 × 之后合集区回读没变,未移出"),
    "collection_already_in_another": _e("该笔记已在别的合集里(一篇只能属一个合集)"),
    "collection_chosen_unverifiable": _e("该笔记已在某合集里但读不出是哪个,拒绝覆盖"),
    "collection_entry_not_found": _e("页面上没有合集入口"),
    "collection_catalog_unavailable": _e("没收到合集列表接口响应,无法把 id 翻成名字"),
    "collection_not_found": _e(
        "该号的合集列表里没有请求的 collection_id", "fix_request", "high",
        note="回执里带了该号现有的全部 collection_id,照着挑一个重发。"),
    "collection_item_not_found": _e("合集弹层里没有文案精确等于目标名的条目"),
    "collection_not_applied": _e("点选后合集区回读没变,未加上目标合集"),
    "collection_name_empty": _e("合集名称是必填项,调用方没给", "fix_request", "high"),
    "collection_name_already_exists": _e(
        "该号已有同名合集", "fix_request", "high",
        note="**没有创建任何东西**。平台不去重同名,重建只会多出一个空合集——"
             "直接用回执里的 collection_id 去挂笔记,或换个名字重发。"),
    "collection_create_entry_not_found": _e("合集弹层底栏没有「创建合集」入口"),
    "collection_create_modal_not_shown": _e("点了「创建合集」但创建表单没出来"),
    "create_join_never_enabled": _e("名称已填但「创建并加入」按钮始终禁用"),
    "collection_name_input_not_found": _e("创建表单里认不出合集名称输入框"),
    "collection_desc_input_not_found": _e("传了简介但表单里认不出简介框"),
    "collection_desc_input_ambiguous": _e("简介框与名称框认成了同一个元素,拒绝写入"),
    "create_modal_still_open": _e("点了「创建并加入」但表单一直没收起"),
    "verify_reload_failed": _e("表单已收起,但重进载体笔记更新页失败,无法回读确认"),
    "verify_list_unreadable": _e("表单已收起,但干净列表回读失败,无法确认结果"),
    "collection_absent_from_fresh_list": _e("表单收起了,但重进更新页后的干净列表里没有这个合集"),
    "collection_remove_not_verified": _e("提交后回读没确认移出生效"),
    "collection_create_page_not_loaded": _e("点了新建但播客合集创建页没出来"),
    "collection_cover_input_not_found": _e("播客合集创建页没有封面 file input"),
    "collection_cover_set_input_failed": _e("往播客合集封面 file input 灌文件失败"),
    "create_button_never_enabled": _e("播客合集三项都填了但「创建」按钮始终禁用"),
    "create_button_vanished": _e("播客合集「创建」按钮刚才还在,取用时不见了"),
    "create_form_still_open": _e("点了「创建」但播客合集创建表单一直没收起"),
    "create_page_closed_name_missing": _e("创建表单收起了,但合集区里找不到这个新合集"),

    # --- 活动(activity) ---------------------------------------------------------
    "activity_section_absent": _e("活动卡、活动区容器、区标题文案三样都读不到,判定活动区不在"),
    "activity_card_not_found": _e("活动区在,但(含「更多」面板在内)没有名为目标的活动卡"),
    "activity_catalog_unavailable": _e("没收到活动列表接口响应,无法把 id 翻成名字"),
    "activity_not_found": _e(
        "活动列表里没有请求的 activity_id", "fix_request", "high",
        note="活动频繁上下线,重新拉一次活动列表再挑 id 重发。"),
    "activity_name_unreadable": _e("活动 id 在列表响应里读不出活动名"),
    "activity_action_unexpected": _e("活动卡按钮文案与预期不符,疑似认错了元素"),
    "activity_action_detached": _e("重试时目标活动的按钮从页面上消失了"),
    "activity_not_linked": _e("点满封顶次数后活动仍未挂上"),

    # --- 原创声明(original) -----------------------------------------------------
    "original_consent_checkbox_not_found": _e("原创协议弹窗里没找到同意复选框"),
    "original_consent_not_ticked": _e("点了协议复选框但回读没勾上"),
    "original_confirm_never_enabled": _e("勾了同意但原创声明确认按钮始终禁用"),
    "original_confirm_not_found": _e("读到按钮可点,但按文案取不到确认按钮"),
    "original_modal_not_closed": _e("点了声明原创但协议弹窗仍在"),
    "original_switch_not_on_after_confirm": _e("弹窗关了但原创开关行回读仍是关"),
    "original_entry_not_found": _e("页面上没有「原创声明」入口"),
    "original_switch_not_found": _e("原创声明行里没有开关元素"),
    "original_not_applied": _e("点满封顶轮数开关仍未进入目标态"),
    "original_exception": _e("原创声明步抛异常中断"),

    # --- 正文框(content_box):改正文 / 补话题 / @ 提及共用的入口 -------------------
    # 三条路径第一步都要先聚焦正文框(0.24.12 起共用 _focus_body_editor),失败时同码同处置;
    # 正文步的本码嵌在 content_type_failed 的 reason 里。
    "content_box_not_found": _e(
        "四种选择器都没命中正文编辑框,本步整批跳过(不阻断发布,笔记照发)"),
    "content_box_focus_failed": _e(
        "正文框聚焦失败:候选落点复核全不过(常态是**零点击**——复核不过一律不点),"
        "或点了(封顶 4 次/3 轮)但 activeElement 回读仍不在 contenteditable 里",
        "retry", "high",
        note="成因已定案(0.24.12,2026-08-16/17 生产回执):①图片预览区 hover 遮罩接管落点"
             "(上一步鼠标停在图片区);②矮视口下正文框被顶出视口。失败条目自带取证:"
             "focus_candidates(每个候选的落点/复核/点没点)、hover_masks_before/after"
             "(None=读不出,不是 0)、mouse_parked_at、矩形与视口高。整体重试有效"
             "(聚焦入口已带挪鼠标/换点/再滚,失败即弃提交笔记原样未动)。",
    ),

    # --- 话题(topics) -----------------------------------------------------------
    "topic_not_confirmed_on_readback": _e("编辑器内点选了话题,但回读平台实况没有确认生效"),
    "topic_input_mismatch": _e(
        "粘贴话题后，无法确认正文末尾完整新增了本次输入，已跳过点选",
        note="请核对原任务的正文和话题。该笔记仍可发布，勿自动重发。",
    ),
    "topic_option_obscured": _e(
        "找到同名话题,但点击前候选已变化或中心被遮挡,未点击",
        note="保留候选和遮挡现场,核对原任务结果。不要据此换词或重发笔记。",
    ),
    "topic_link_not_created": _e(
        "已点击话题候选,但等待后未确认编辑器新增对应的话题链接",
        note="先核对原任务结果和笔记中的话题链接,不要重发笔记。",
    ),
    "topic_dropdown_not_shown": _e(
        "输入 #话题 后联想浮层压根没弹,或弹了个 0 选项的空壳(外壳先挂、内容异步填)",
        "retry", "provisional",
        note="这是**时序/输入问题,不是「平台没这个词」**——调用方绝不能据此换词。"
             "重试有意义,但重试成功率没有实证支撑。",
    ),
    "topic_dropdown_not_found": _e(
        "有浮层但没一个通过锚定判据——我们没认出真下拉(多半又抓到右侧预览面板的镜像容器)",
        "manual", "high",
        note="这是**我们的定位判据失灵**,不是平台侧的事:改入参、原样重试都救不了,"
             "要人改代码。对外契约(publish_rest)已写明「请带 job_id 上报」。",
    ),
    "no_exact_match": _e(
        "浮层弹了、里面有选项,就是没有与目标话题完全相同的那条",
        "change_target", "high",
        note="**只有这一支**才是「平台没这个词」,据此换词才有意义。"
             "0 选项的空壳容器不构成这个结论的证据,RCA 2026-08-09 起已被分流到 "
             "topic_dropdown_not_shown——正是那次分流让本码配得上 change_target。",
    ),
    "topic_truncated_over_cap": _e(
        "现有话题已够多,补上会超过平台话题数上限,本个未补(追加语义:先来的先补)",
        "fix_request", "high",
        note="少给几个话题,或先删掉已有的再补。原样重发只会再被截一次。"),
    "topic_dropdown_miss": _e(
        "话题没挂上,但具体败在哪一支没记下来——补话题步交回的失败条目里缺 reason",
        "investigating", "provisional",
        note="**兜底默认值,生产从未发射过**(``_finalize_topics`` 里 "
             "``step_failed[tag].get(\"reason\", …)`` 的默认位)。``append_topics`` 现有的每条"
             "失败路径都会带上真码(``content_box_focus_failed`` 或 ``topic_failure_detail`` "
             "给的三支之一),所以它一旦真出现,说明的是**我们自己的记账漏了**,不是平台侧的事:"
             "别自动重试(拿不到成因,重试就是盲发),把 job_id 连回执一起留证。"
             "2026-08-16 补口径时才发现它绕过了守卫扫描器整整一个版本。"),
    "topic_body_limit_exceeded": _e(
        "正文加上这个话题会超过平台正文硬天花板(1000 字),本个未补,一个字都没打进去",
        "fix_request", "high",
        note="话题实体(``#名字[话题]#``)的字数计入正文长度。触发场景是**整体替换正文**"
             "之后再补话题(正文被顶到接近天花板)。平台对超长正文是**静默截断**——挂上去"
             "再被剪掉,我们这边一路成功、笔记实际缺尾巴,所以宁可当场报。处置:缩短正文"
             "或少给话题,原样重发只会再被闸一次。逐个裁决,装得下的那几个已经补上了。"),
    "topics_exception": _e("话题步抛异常中断"),

    "content_baseline_unreadable": _e(
        "旧正文连读两次都读不出,算不出这篇原有哪些话题实体,零点击弃提交",
        "retry", "provisional",
        note="**读不出 ≠ 正文里没有**。这是取证/时序问题(渲染没稳、句柄脱离),笔记原样未动,"
             "原样重试即可。之所以不像长度闸那样'读不出就退到默认值继续跑':退默认值是往**收紧**"
             "方向兜底,而把话题名单当空是往**放松**方向兜底——会放行一次真丢数据的编辑,正是 "
             "DEBT #52 那起事故在源头的形态。同样是读不出,两处安全的默认方向相反。"),

    # --- 编辑内保留话题(0.24.14 / DEBT #52)-------------------------------------
    # 这一族全部发生在**发布还没点**的时候,失败一律整单弃提交、笔记原样未动 —— 所以处置
    # 的第一句都是"笔记没被动过",与提交之后的失败(必须先人工核对现状)不是一回事。
    "topic_preserve_body_unreadable": _e(
        "正文替换后回读不出正文,算不出该把哪些旧话题挂回去,弃提交",
        "retry", "provisional",
        note="读不出**不等于**正文里没有话题;这是渲染/时序问题,笔记原样未动,原样重试即可。"),
    "topic_preserve_readback_unreadable": _e(
        "旧话题重挂之后正文回读不出,**不知道**挂回了没有(不是「没挂回」),弃提交",
        "retry", "provisional",
        note="同上,笔记原样未动。别把它当成「话题丢了」——那是 topic_preserve_lost_on_platform。"),
    "topic_preserve_over_cap": _e(
        "旧话题挂回去会超过单篇话题数上限,一个字都没打,弃提交",
        "fix_request", "high",
        note="新正文里自己写的话题标记占了名额。处置:新正文少写几个话题标记,给旧实体腾位置;"
             "原样重发只会再被闸一次。"),
    "topic_preserve_body_limit_exceeded": _e(
        "旧话题挂回去会让正文超上限(两条:这篇的「不变长」上限 / 平台硬顶),一个字都没打,弃提交",
        "fix_request", "high",
        note="话题实体(``#名字[话题]#``)的字数计入正文长度,口径与 topic_body_limit_exceeded "
             "同一条(名字数+7)。**一码两支,reason 原文点名撞的是哪一条,两支处置不同**:"
             "①「不变长」上限 ``max(900, 原文长度)``——0.23.2 的不变量,编辑只许把笔记改短不许"
             "改长;L0 本来就含着这些旧实体的字数,所以把它们放回去恰好装得下,撞上说明**新正文"
             "自己写太长了**,处置=把新正文再改短些给旧话题腾字数;②平台硬顶 1000——超长平台"
             "静默剪尾巴,宁可当场报也不交给它剪,处置=把新正文改短。闸口取两者小者。"),
    "topic_preserve_not_remounted": _e(
        "旧话题没能挂回编辑器(下拉没弹 / 没精确匹配 / 聚焦失败),弃提交",
        "investigating", "provisional",
        note="**逐个成因在同一条回执的 failed[] 里**(append_topics 交回的明细),表层这个码"
             "只说「整单没提交」。别据它换词或盲目重试:先看明细落在话题族哪一支"
             "(topic_dropdown_not_shown 可重试 / no_exact_match 才是平台没这个词 / "
             "topic_dropdown_not_found 是我们的判据失灵要人改代码)。"),
    "topic_preserve_exception": _e("保留话题重挂步抛异常中断,弃提交"),
    "topic_preserve_failed": _e(
        "保留话题重挂判败,但具体败在哪一支没记下来——重挂步交回的结果里缺 reason",
        "investigating", "provisional",
        note="**兜底默认值,正常路径发射不到**(``_attach_preserve_fields`` 里 "
             "``step.get(\"reason\", …)`` 的默认位)。``apply_topic_preserve`` 每条 error "
             "路径都带真码,所以它一旦真出现,说的是**我们自己的记账漏了**,不是平台侧的事:"
             "别自动重试,把 job_id 连回执一起留证。口径同 topic_dropdown_miss。"),
    "topic_preserve_lost_on_platform": _e(
        "旧话题在编辑器里挂回去了,提交后回读平台实况却没有——这次编辑真让笔记丢了话题",
        "manual", "provisional",
        note="**这条与上面几个不同:提交已经发生、收不回来**。先人工核对笔记当前状态再决定,"
             "别盲目重跑(每次重跑都是又一次全量覆盖提交)。与 topic_not_confirmed_on_readback "
             "同族(平台静默丢弃),区别只在丢的是**本来就有的**话题。"),

    # --- 图片增删(images) -------------------------------------------------------
    "image_count_mismatch": _e("页面实际图数与调用方声明的 expected_image_count 不符"),
    "image_count_unconfirmable": _e(
        "图数双判据没取到一致值,图数不可确认,拒绝发出任何增删点击"),
    "expected_image_count_missing": _e(
        "请求了图片增删却没声明 expected_image_count", "fix_request", "high",
        note="这是防误删的必填互锁:先读当前图数,带上它再发。"),
    "unexpected_dialog_after_close_click": _e("点删除按钮后冒出未预期的弹窗"),
    "image_remove_not_applied": _e("点了指定序号图的删除按钮但图数没减少"),
    "close_btn_not_found": _e("目标序号图的容器里没有删除按钮"),
    "close_btn_rect_unreadable": _e("目标序号图的删除按钮矩形读不出,拿不到落点"),
    "close_point_unverifiable": _e("删除按钮落点上是什么元素无法回读,拒绝盲点"),
    "close_point_mismatch": _e(
        "删除按钮的落点不可信,拒绝盲点",
        note="⚠️ **本码一码两义,查它必须传整条 reason**(见 scenes):一支是「落点上站着别的"
             "元素」(算得出落点,但那个点被谁占了),另一支是「算不出落点」(按钮与卡片的交集"
             "退化)。两支要查的东西完全不同——前者查是谁盖在上面,后者查两个矩形怎么变的。"
             "表层这条是认不出场景时的保守回落,不是任一支的裁决。",
        scenes=[
            _scene(
                "落点",
                "落点上站着别的元素:elementFromPoint 回来的不是这张卡的删除按钮",
                "investigating", "provisional",
                note="reason 里已经带了占位者的 tag/class 与它所属的图容器文案,先看那个。"
                     "已知一例:图一换行,第二行的删除按钮被「展开所有图片」折叠条"
                     "(.img-list-footer)整条压住(号 7,job 558a28db / 7fca6eec)。"
                     "**不要自动重试**——发射点本来就不重试,落点不是它就是不知道该点哪。",
            ),
            _scene(
                "内元素矩形",
                "算不出落点:删除按钮与它所属图卡的矩形交集为空或过薄",
                "investigating", "provisional",
                note="按钮常态压在卡片右上角、交集实测 11x11(夹具 update_editor_images_12)。"
                     "退化说明相对几何变了(平台改版 / 半渲染 / 读到了别人的矩形)。"
                     "reason 里带了两个矩形原文,拿去和夹具比对——这是**几何变更**的信号,"
                     "不是遮挡,重试没有意义。",
            ),
        ],
    ),
    "viewport_unreadable": _e("读不出视口高度,无法确认目标图在视口内"),
    "image_card_rect_unreadable": _e("目标序号图的矩形读不出或为空"),
    "image_card_not_in_viewport": _e("滚了封顶轮数,目标序号图仍没进视口"),
    "image_ordinal_not_found": _e("页面上没有该序号的图容器"),
    "image_ordinal_ambiguous": _e("该序号的图容器命中多个,无法确定唯一目标"),
    "add_images_empty": _e(
        "没有要追加的图片路径(调用方不该走到这里)", "fix_request", "high"),
    "set_input_files_failed": _e("往图片通道灌文件失败"),
    "image_add_not_rendered": _e("灌入图片后页面没渲染出新增的图"),
    "image_input_unreadable": _e("枚举页面 file input 失败"),
    "image_input_not_found": _e("所有 file input 里认不出图片批量通道"),
    "image_input_ambiguous": _e("图片批量通道命中多个 input,无法确定用哪个"),

    # --- 标题与正文(title / content) --------------------------------------------
    "title_input_not_found": _e("标题输入框未命中或滚不进视口"),
    "title_type_failed": _e("往标题框敲字时抛异常"),
    "title_readback_unavailable": _e("输入后读不回标题值,无法确认是否生效"),
    "title_readback_mismatch": _e("标题回读值与目标不符"),
    "content_too_long_for_note": _e(
        "新正文长度超过该笔记允许的上限 max(900, 原文长度)", "fix_request", "high",
        note="编辑期只许不变长(0.23.2 起):把正文压到回执给的上限内再发。"),
    "body_editor_not_found": _e("正文编辑器未命中或滚不进视口"),
    "content_type_failed": _e(
        "正文写入步失败:聚焦拒点(reason 内嵌 content_box_focus_failed 及其取证,非异常)、"
        "清空不净,或敲字时抛异常",
        note="0.24.12 起本码承载的不只是异常:聚焦复核不过会零点击判败(取证见内嵌的 "
             "content_box_focus_failed 字段),按「抛异常」类瞬态错误建模会漏掉这条支。",
    ),
    "content_readback_mismatch": _e("正文回读值与目标不符"),
    "content_read_exception": _e("读取笔记正文时抛异常"),
    "content_sanitized_to_empty": _e(
        "正文清洗控制字符后为空/纯空白,拒绝执行(否则等于清空整篇笔记)",
        "fix_request", "high",
        note="0.24.12 新增守卫:REST min_length=1 只拦字面空串,纯控制字符(\\x01、单个"
             "\\t 等)会被打字层清洗成空,若放行则清空后打零字、空==空全等闸报 done——"
             "一篇好笔记被静默清空且回执全绿。收到本码去查调用方的基底数据来源。",
    ),
    "title_sanitized_to_empty": _e(
        "标题清洗控制字符后为空/纯空白;要清空标题请显式传空串",
        "fix_request", "high",
        note="与 content_sanitized_to_empty 同族:清空标题是合法意图但必须显式表达,"
             "纯控制字符垃圾输入不当「清空」执行。",
    ),

    # --- 可见性与权限(visibility / permission) ----------------------------------
    "unsupported_privacy": _e(
        "请求的可见性档位本期不支持(只做 0=公开 / 1=仅自己可见)", "fix_request", "high"),
    "need_manual_login": _e(
        "笔记管理页始终没渲染出笔记卡,creator 域可能需要重新扫码登录"),
    "card_no_box": _e("命中卡片坐标不可得,拒绝操作"),
    "action_btns_unexpected": _e("悬停后卡内操作按钮数量与预期不符,疑似 DOM 改版"),
    "permission_btn_mismatch": _e("首个操作按钮的 class 与「权限设置」不符,疑似认错"),
    "delete_btn_mismatch": _e("末个操作按钮的 class 与「删除」不符,疑似认错"),
    "permission_modal_not_found": _e("点权限设置后没出现任何弹窗"),
    "wrong_modal": _e("弹出的弹窗校验不通过,不是权限弹窗"),
    "perm_select_not_found": _e("权限弹窗内没有档位下拉"),
    "option_not_found": _e("下拉选项里没有文案精确等于目标档位的条目"),
    "verify_note_missing": _e("回读的笔记列表里找不到这篇,无法确认可见性是否生效"),
    "verify_unchanged": _e("回读的 permission_code 仍不是目标档位"),
    "permission_unreadable": _e("读不到当前权限档位,拒绝编辑"),
    "permission_changed_before_submit": _e("提交前权限档位发生了变化,拒绝带着未知态提交"),

    # --- 删除(delete) -----------------------------------------------------------
    "trash_icon_not_found": _e("悬停笔记卡后未找到删除图标"),
    "confirm_dialog_not_found": _e("点删除图标后未出现确认弹窗"),
    "wrong_dialog": _e("弹窗不含「删除」字样,疑似点错图标,已 Escape"),
    "confirm_button_not_found": _e("确认弹窗内未找到确认按钮"),
    "delete_not_effective": _e("确认后同题卡数没有减少"),
    "ambiguous_title": _e(
        "笔记管理页同标题的卡多张,无法确定删除目标,拒绝执行",
        "manual", "high",
        note="同题多篇需要人分辨哪一篇该删(债务台账 #10:同题新旧并存按标题取数必错)。"
             "确系同题清理(删 N 留 1)可带 allow_ambiguous 重试。",
    ),

    # --- 发布按钮与提交(publish) -------------------------------------------------
    "publish_host_not_found": _e("页面上没有发布按钮宿主元素"),
    "publish_host_changed": _e("发布按钮已移动或不可用，未提交，请人工核对页面", "manual"),
    "editor_changed": _e("编辑期间页面已切换，未提交，请核对目标笔记", "manual"),
    "editor_mismatch": _e("编辑页与目标笔记不符或未完成加载，已停止操作", "manual"),
    "verification_required": _e("创作中心要求验证，已停止操作，请人工核实", "manual"),
    "publish_button_not_located": _e("宿主像素带内没找到足够的小红书红像素,定位不出发布按钮"),
    "publish_point_mismatch": _e("算出的发布按钮落点上命中的不是发布按钮,拒绝盲点"),
    "editor_not_ready": _e(
        "更新页始终没渲染出编辑器就绪标志",
        note="三种成因按频次:①**这篇已在平台被删**(2026-08-19 两起实锤:号8 选锚中死行/"
             "号1 探针撞 08-11 删了重发的旧篇;台账 deleted_at 为空不保证活着,同步不对账"
             "平台消失行)——处置=核台账 deleted_at、再带 xsec_token 现读;②creator 域"
             "需重新扫码;③note_id 不属于本号。0.24.13 起入口按台账 deleted_at 预拦,"
             "仍收到本码时优先怀疑①的\"台账没记上\"形态,别先去重扫码(那要动生产会话)。",
    ),
    "skipped_due_to_abort": _e("前序破坏性编辑步失败,本步一次都没执行"),
    "restore_exception": _e("失败回滚(还原原状)时抛异常"),
    "components_exception": _e("组件编辑任务在 sync_client 层抛异常中断"),

    # --- 播客(podcast) ----------------------------------------------------------
    "podcast_tab_not_active": _e("切不到「发播客」tab"),
    "podcast_collection_field_not_found": _e("播客发布表单里没有合集选择字段"),
    "podcast_collection_not_in_options": _e("播客合集候选里没有目标合集"),
    "podcast_collection_unverified": _e("点了目标合集但表单里回读不到它"),
    "podcast_collection_exception": _e("播客合集任务抛异常中断"),
    "audio_cover_set_input_failed": _e("往播客音频封面通道灌文件失败"),
    "no_cover_requested": _e("调用方没传封面路径,本步零动作(不是失败)"),
    "audio_cover_input_not_found": _e(
        "弹窗里认不出音频封面的 file input,本次不设封面(笔记照发)",
        note="两个 file input 的 class 完全一样,全靠 accept 分辨;这一刻区分不出来时"
             "**宁可不设封面也绝不把封面灌进音频位**(那会把已传好的音频顶掉)。",
    ),
    "no_crop_modal": _e("没弹裁剪窗且创建按钮已可点,这张封面不需要裁剪确认,零动作(不是失败)"),
    "crop_confirm_not_found": _e("等到超时也没出现封面裁剪的确认按钮"),

    # --- 会话与账号级(session / profile) -----------------------------------------
    "profile_not_loaded": _e(
        "发布者主页没渲染出任何笔记卡",
        "manual", "high",
        note="账号会话半死(cookie 在但页面拿不到数据),需要人重新扫码登录。"
             "自动重试只会连续起会话而全部落空。",
    ),
    "browser_start_failed": _e("浏览器会话起不来(账号级进程 / camoufox 启动失败)"),
    "tab_not_found": _e("目标 tab 在页面上找不到"),
    "draftbox_not_found": _e("未找到草稿箱入口(creator 会话可能不可达)"),
    "no_posted_response": _e("笔记管理页始终未返回笔记列表接口响应"),
    "no_data": _e("数据看板暂无笔记数据(新发笔记通常次日才入看板),无文件可导出"),
    "export_failed": _e("笔记数据导出抛异常中断"),
    "media_fetch_failed": _e("抓取笔记媒体资源失败"),

    # --- 评论(comment) ----------------------------------------------------------
    "comment_text_empty": _e("调用方没提供评论文案", "fix_request", "high"),
    "comment_entry_not_found": _e("三套选择器都没命中评论输入区入口"),
    "comment_entry_detached": _e("选择器命中了评论入口,取元素时它已从页面上脱落"),
    "comment_input_not_ready": _e("评论输入框未就绪"),
    "comment_textarea_detached": _e("输入区已就绪,但取 textarea 元素时它已从页面上脱落"),
    "comment_submit_disabled": _e("评论发送键仍是禁用态"),
    "comment_submit_detached": _e("发送键已可用,但取元素时它已从页面上脱落"),
    "comment_unverified": _e("发送后评论没有出现在列表里"),
    "comment_exception": _e("评论任务抛异常中断"),

    # --- 风控验证墙(wall) --------------------------------------------------------
    # 判据是**URL 被重定向到 captcha / website-login**(``is_wall_url``),硬判据不是文案
    # 启发式;页面正文只用来给墙分型。整族的共同处置:**立即停手,先处理这个号**——
    # 撞墙时继续起会话 / 继续滚只会把号推得更深,这是本族没有 retry 的原因。
    # 发射形态是 ``f"wall_{kind}: ..."``(``note_extract_comments`` / ``audience_collect``)
    # 与裸 ``error="wall"``(``note_comments_read``),两种都拼不出静态字面量,
    # 守卫的 ``_UNSCANNABLE`` 里为此族记了一笔。
    "risk_wall_direct": _e(
        "互动时直开笔记遇到账号安全验证,已停手",
        "manual", "high",
        note="先由人工处理账号验证,禁止自动重试或回落到主页翻找笔记。",
    ),
    "wall": _e(
        "只读评论抓取途中撞上风控验证墙,已停手(已抓到的评论仍原样交出,未分型)",
        "manual", "high",
        note="这一支不带墙型(``note_comments_read`` 不做文案分型)。要知道是扫码还是限流,"
             "看走 ``note_extract_comments`` 那条链路的 ``wall_*`` 码与 ``wall`` 取证字段。",
    ),
    "wall_scan_qr": _e(
        "撞墙且文案判定为扫码验证身份",
        "manual", "high",
        note="运营用手机小红书 App 扫码即可恢复,**解完再发**。对外契约(guide / "
             "note_extract_rest)已写明:wall_ 开头一律禁止直接重发。",
    ),
    "wall_rate_limit": _e(
        "撞墙且文案判定为请求太频繁(已被限流)",
        "manual", "high",
        note="处置是**晾置这个号**,不是重试——继续起会话只会更糟。枚举里没有「等待」这一值,"
             "这里取 manual 的「自动化到此为止」义:得由人决定晾多久、什么时候放回调度。",
    ),
    "wall_unknown": _e(
        "撞墙确凿(URL 判据),但页面文案不属于已知的任何一种墙",
        "manual", "high",
        note="留证等人分辨墙型——``wall.page_text`` 里带着当场正文。认出新墙型后回来"
             "给 ``login_detector`` 补一支,别让它长期停在 unknown。",
    ),

    # --- @ 提及(mention):**预登记**,发射点在 feature/publish-mentions -----------
    # 这一族的码在本分支的 app/ 里还不存在(见守卫的 ``_UNSCANNABLE``),先按实现方给出的
    # 语义入册,合车时不必再补。三态与话题族(topic_dropdown_not_shown /
    # topic_dropdown_not_found / no_exact_match)**一一对应,处置也照抄同一支**——两族
    # 的分型逻辑是同一份代码的两份实例,语义近似但**目标不同**:话题换个词就行,
    # @ 换名字可能压根没有那个号,所以码分前缀不共用。
    "mention_input_mismatch": _e(
        "粘贴提及后，无法确认正文末尾完整新增了本次输入，已跳过点选",
        note="请核对原任务的正文和提及。该笔记仍可发布，勿自动重发。",
    ),
    "mention_dropdown_not_shown": _e(
        "输入 @昵称 后联想浮层压根没弹,或弹了个 0 选项的空壳",
        "retry", "provisional",
        note="时序/输入问题,**不是「平台没这个号」**——别据此换名字。同 topic_dropdown_not_shown。",
    ),
    "mention_dropdown_not_found": _e(
        "有浮层但没一个通过锚定判据——多半又抓到了右侧预览面板的镜像容器",
        "manual", "high",
        note="**我们的定位判据失灵**,改入参与原样重试都救不了,要人改代码;对外契约"
             "(publish_rest)写的是「请带 job_id 上报」。同 topic_dropdown_not_found。",
    ),
    "mention_no_exact_match": _e(
        "浮层弹了、里面有选项,就是没有昵称完全相同的那个号",
        "change_target", "high",
        note="@ 只认精确同名,山寨号(「人文薯官方」之于「人文薯」)一律不认。"
             "**只有这一支**才是「这个号 @ 不到」,换名字才有意义;0 选项空壳已被分流到 "
             "mention_dropdown_not_shown。同 no_exact_match。",
    ),
    "mention_not_anchored": _e(
        "点中了下拉项,正文里那个 @ 却没成为锚点——只是一串文字,不通知任何人、零流量",
        "retry", "provisional",
        note="**重试前不必换名字**:名字是对的(下拉里精确同名那条已经点到了),坏的是这一次"
             "的落地。2026-08-17 job348 实证:同一篇里 @人文薯 是真锚点、@心理薯 是纯文本,"
             "而回执两个都报成功——回执、正文文字、人眼三处都显示成功,只有 DOM 知道它是死的。"
             "回执带 anchor_html(当场 outerHTML)与 anchor_nodes:后者 0 = 正文里连这段字都"
             "没有(@ 整个没落进去),≥1 = 字在、但一层都没有 userid。**编辑态 DOM 结构尚未"
             "取证**,判据是多形态兼容的,连报此码且 anchor_html 里明显是个 mention 实体时,"
             "带 job_id 上报——那说明该补一种形态,不是平台坏了。",
    ),
    "mention_body_limit_exceeded": _e(
        "正文+话题+@ 拼装后会超平台 1000 字硬上限,本个 @ 跳过",
        "fix_request", "high",
        note="回执带 projected_length 与 limit,把正文写短再发即可。**蹭流量让位于发布成功**:"
             "超限会被平台拦下,为一个 @ 废掉一篇图都传完的笔记不划算。"
             "逐个而非整批裁决,装得下几个是几个。",
    ),
    "mention_editor_length_unknown": _e(
        "正文框回读失败,量不到当前长度,过不了长度闸,故一个 @ 都不打",
        "retry", "provisional",
        note="宁可不 @:量不到长度就上,超限会被平台拦下,拿一篇图都传完的笔记去赌,"
             "换来的最多是一次蹭流量。回读失败按瞬态处理,重试成功率无实证支撑。",
    ),

    # --- 服务层包装(services) ----------------------------------------------------
    "interact_exception": _e("互动任务在 service 层抛异常中断"),
    "scan_exception": _e("合集批量扫描抛异常中断"),
    "remove_exception": _e("合集批量移出抛异常中断"),
    "no_component_requested": _e(
        "请求里一个可编辑组件都没带,没有可执行的动作", "fix_request", "high"),
}


def lookup(reason: str) -> dict | None:
    """按码查处置建议。**传整条 reason,不要只传码。**

    ``reason`` 形如 ``"code: 中文现场"``,取冒号前那截当码。对带 ``scenes`` 的一码多义
    码,再拿**冒号后那截现场文案的开头**去匹配场景——判别词写在句首是发射点的约定,
    在句中出现(比如内插进来的笔记标题里)只是巧合,不作数。传裸码就只能拿到保守的
    表层回落,拿不到真正可用的裁决。命中场景时回执多一个 ``scene`` 字段标明是哪一支。
    """
    code, sep, detail = reason.partition(":")
    entry = ERROR_CODES.get(code.strip())
    if entry is None:
        return None
    scenes = entry.get("scenes")
    if not scenes:
        return entry
    hint = detail.lstrip() if sep else ""  # 无冒号的裸码没有现场文案可判别
    for scene in scenes:
        if hint.startswith(scene["match"]):
            resolved = {k: v for k, v in entry.items() if k != "scenes"}
            resolved.update({k: v for k, v in scene.items() if k != "match"})
            resolved["scene"] = scene["match"]
            return resolved
    return entry  # 认不出场景 → 回落表层的保守裁决


def registry_stats() -> dict[str, int]:
    """码数与各 remediation 分布——报表与端点共用。"""
    stats = {"total": len(ERROR_CODES)}
    for name in REMEDIATIONS:
        stats[name] = sum(
            1 for e in ERROR_CODES.values() if e["remediation"] == name
        )
    for name in CONFIDENCES:
        stats[f"confidence_{name}"] = sum(
            1 for e in ERROR_CODES.values() if e["confidence"] == name
        )
    return stats
