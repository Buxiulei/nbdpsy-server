"""编辑已发布笔记的**编排**单测(T6):步骤序列 / 弃提交 / 回读判据 / 台账回写接线。

设计 docs/design/2026-08-03-note-editing-design.md 第四节流程①-⑪ / 4.4 / 3.2 / 3.3。

分工:T4(`test_note_editing_text.py`)与 T5(`test_note_editing_images.py`)各自钉住
"那一步在页面上怎么做对";本文件只钉**编排**——谁先谁后、谁失败了之后还做不做、结果怎么
汇总。所以这里把 T4/T5 的步骤函数与所有真碰 DOM 的读写全换成可编程 stub,一个真浏览器
动作都不发生。

锁死的三条红线(每条都对应一次真金白银的事故风险):

- **全流程只有一次 `click_publish`**:提交是全量覆盖语义,提交次数就是风险次数。每个用例
  都数一遍 `calls.count("publish")`;
- **弃提交路径一次发布都不点**(设计 4.4):破坏性编辑步失败时编辑器里躺着残缺态,提交
  出去就是把残缺真发布;不提交则编辑器态不落库(附录 C / E4 实证),笔记原样未动;
- **纯组件请求行为不变**:不带编辑字段时不走任何编辑步,结果里也不多出编辑相关的键
  —— 老调用方(nbdpsy-skill)读的是同一份 JSON。

patch 纪律:打在被测模块 `app.browser.note_components` 的命名空间(它顶层 import 了
T4/T5 的函数),不是源模块 —— 打源模块的话被测模块早就绑好的引用不会变。
"""

import pytest

from app.browser import note_components as bnc
from app.services import note_components as svc

_NOTE = "6a6f18c4"

# 各破坏性编辑步的"成功"返回形状,与 T4/T5 的真实返回一致(键名照抄它们的 docstring)
_DEFAULT_STEPS = {
    "image_remove": {"status": "done", "removed": 1, "count_before": 4, "count_after": 3},
    "image_add": {"status": "done", "added": 2, "count_before": 3, "count_after": 5},
    "title": {"status": "done", "title_before": "旧标题", "title_read_back": "新标题"},
    "content": {
        "status": "done",
        "body_before": "旧正文 #身边的心理学[话题]#",
        "topics_dropped": ["身边的心理学"],
        "body_read_back": "新正文",
        # 这篇的「不变长」上限 max(900, L0):保留步的字数闸靠它,编排层**不许重算**
        "length_limit": 900,
    },
    # 保留话题重挂(0.24.14):正文替换冲掉的 #身边的心理学 在同一会话里挂了回去,
    # ``body_read_back`` 是重挂之后的正文(编排层拿它当"活动注入了什么"的差值基线)
    "topic_preserve": {
        "status": "done",
        "requested": ["身边的心理学"],
        "in_editor_added": ["身边的心理学"],
        "missing": [],
        "failed": [],
        "body_read_back": "新正文 #身边的心理学[话题]#",
    },
}


class _Page:
    """假 page:本文件把每一个真读 DOM 的调用都换成了 stub,page 只需能挂/摘响应监听。

    唯一的例外是 ``evaluate``:原创声明的**提交后回读**直接在编排层读开关 checked
    (没有独立的读函数可 stub),故这里按 ``original_checked`` 如实吐回三态。
    """

    def __init__(self, original_checked=None):
        self.original_checked = original_checked

    def on(self, *_a, **_kw):
        pass

    def remove_listener(self, *_a, **_kw):
        pass

    def wait_for_timeout(self, *_a, **_kw):
        pass

    def evaluate(self, _js, _arg=None):
        return self.original_checked


class _Human:
    """假拟人层:编排层只用它 wait/scroll,真正的点与输入都在被 stub 掉的步骤函数里。"""

    def wait(self, *_a, **_kw):
        pass

    def scroll(self, *_a, **_kw):
        pass

    def hover(self, *_a, **_kw):
        pass

    def click(self, *_a, **_kw):
        raise AssertionError("编排层不该自己点东西——点击都在被 stub 的步骤函数里")


# 正文步的"这篇本来就没话题"变体:旧正文里没有实体、请求 content 尾部也没有标记 →
# 保留重挂一次都不该触发,整条链的行为与 0.24.14 接线之前逐字节一致(旧行为兼容)。
_CONTENT_NO_TOPICS = {
    "status": "done", "body_before": "旧正文", "topics_dropped": [],
    "body_read_back": "新正文", "length_limit": 900,
}


def _script(values):
    """按调用次序吐值,吐完之后一直给最后一个(免得每个用例都要凑够调用次数)。"""
    box = list(values)

    def _next(*_a, **_kw):
        return box.pop(0) if len(box) > 1 else box[0]

    return _next


def _wire(
    monkeypatch,
    calls,
    *,
    steps=None,
    components=None,
    gate_error=None,
    image_counts=(4, 5),
    title_read="新标题",
    body_read="新正文 #身边的心理学[话题]# #心理学小课堂[话题]#",
    body_texts=("旧正文 #身边的心理学[话题]#",
                "新正文 #身边的心理学[话题]# #心理学小课堂[话题]#"),
    activity_linked=True,
    permission="公开可见",
    submit_response={"success": True},
):
    """把编排层之外的一切换成可编程 stub,并把调用序列记进 ``calls``。

    ``steps`` 覆盖单个编辑步的返回值(键同 ``_DEFAULT_STEPS``),``gate_error`` 非 None
    表示图片闸不过,``image_counts`` 是 ``count_images`` 依次吐的值(留底 / 提交后回读)。
    """
    steps = {**_DEFAULT_STEPS, **(steps or {})}
    components = components or {}

    monkeypatch.setattr(bnc, "SyncHumanActions", lambda _page: _Human())
    monkeypatch.setattr(
        bnc, "open_update_page", lambda *_a, **_kw: calls.append("open")
    )
    monkeypatch.setattr(bnc, "read_permission_label", lambda _page: permission)
    monkeypatch.setattr(bnc, "read_note_title", lambda _page: "平台标题")
    monkeypatch.setattr(bnc, "read_body_text", _script(body_texts))
    monkeypatch.setattr(bnc, "count_images", _script(image_counts))
    monkeypatch.setattr(
        bnc, "image_gate",
        lambda _page, expected: ({"status": "error", "reason": gate_error} if gate_error
                                 else {"status": "ok", "count": expected}),
    )

    def _step(key, arg_name):
        def run(_page, _human, value):
            calls.append(key)
            calls.append((arg_name, value))
            return steps[key]
        return run

    monkeypatch.setattr(bnc, "remove_images_step", _step("image_remove", "indexes"))
    monkeypatch.setattr(bnc, "add_images_step", _step("image_add", "paths"))
    monkeypatch.setattr(bnc, "apply_title_edit", _step("title", "title"))
    monkeypatch.setattr(bnc, "apply_content_edit", _step("content", "content"))
    def run_preserve(_page, _human, preserve, *, effective_limit=None):
        # 单独一个 stub 而不是复用 _step:保留步多吃一个 effective_limit(这篇的「不变长」
        # 上限),把它也记进 calls —— "尺子是从正文步传下来的、不是编排层重算的"要有牙
        calls.append("topic_preserve")
        calls.append(("preserve", list(preserve)))
        calls.append(("preserve_limit", effective_limit))
        return steps["topic_preserve"]

    monkeypatch.setattr(bnc, "apply_topic_preserve", run_preserve)

    def fake_apply_components(_page, _human, _responses, *, collection_id=None,
                              collection_name=None, remove_collection_id=None,
                              remove_collection_name=None, quoted_note_id=None,
                              quoted_note_is_own=None, activity_id=None):
        calls.append("components")
        return {
            key: components.get(key, {"status": "done", "name": "身边的心理学"})
            for key, value in (("collection_remove", remove_collection_id),
                               ("collection", collection_id),
                               ("quote", quoted_note_id),
                               ("activity", activity_id))
            if value
        }

    monkeypatch.setattr(bnc, "apply_components", fake_apply_components)
    monkeypatch.setattr(
        bnc, "click_publish", lambda *_a, **_kw: calls.append("publish")
    )
    # submit_response=None 复刻**提交响应 25s 超时**:发布点了,就是没等到 note/update 响应
    monkeypatch.setattr(bnc, "_wait_submitted", lambda *_a, **_kw: submit_response)

    # 提交后回读:标题/正文/活动各自的只读取证
    monkeypatch.setattr(bnc, "read_title_value", lambda _page: title_read)
    monkeypatch.setattr(bnc, "read_body_value", lambda _page: body_read)
    monkeypatch.setattr(bnc, "_activity_linked", lambda _page, _name: activity_linked)
    monkeypatch.setattr(bnc, "read_collection_label", lambda _page: "身边的心理学")
    monkeypatch.setattr(bnc, "read_quote_text", lambda _page: "引用 @某某 的笔记")
    return calls


def _run(page=None, **kwargs):
    return bnc.set_note_components(page or _Page(), 1, _NOTE, **kwargs)


_FULL_EDIT = {
    "title": "新标题",
    "content": "新正文",
    "add_images": ["/tmp/a.png", "/tmp/b.png"],
    "remove_image_indexes": [3, 1],
    "expected_image_count": 4,
}


# ---------------- 步骤序列(设计 4.2) ----------------


def test_edit_steps_run_in_designed_order(monkeypatch):
    """删图 → 加图 → 标题 → 正文 → 保留话题重挂 → 组件 → 发布,一步不许换位。

    顺序不是审美:①图片最可能失败(证据最少),放最前让弃提交尽早发生;②正文必须在活动
    之前 —— 活动把话题追加到正文末尾,反过来 ``Ctrl+A`` 会把刚注入的话题一并清掉;
    ③保留话题重挂**紧跟正文步**(0.24.14):它是编辑动作本身的一部分,与正文步共用同一条
    弃提交路径;排到组件之后的话,弃提交要跨过已经设好的组件,语义就浑了。
    """
    calls = _wire(monkeypatch, [])

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert [c for c in calls if isinstance(c, str)] == [
        "open", "image_remove", "image_add", "title", "content", "topic_preserve",
        "components", "publish", "open",   # 末尾那次 open 是提交后重进页面回读
    ]
    assert calls.count("publish") == 1
    # 参数原样直达各步(下标不在编排层排序 —— 降序是 T5 内部的事)
    assert ("indexes", [3, 1]) in calls
    assert ("paths", ["/tmp/a.png", "/tmp/b.png"]) in calls
    assert ("title", "新标题") in calls and ("content", "新正文") in calls
    # 要保留的名单 = 正文步报的 topics_dropped(替换前的既有实体)
    assert ("preserve", ["身边的心理学"]) in calls
    # 「不变长」上限**原样取自正文步**的 length_limit,编排层不重算(重算就是两把尺子)
    assert ("preserve_limit", _DEFAULT_STEPS["content"]["length_limit"]) in calls
    assert result["aborted_before_submit"] is False


# ---------------- 弃提交:闸不过 / 任一破坏性步失败(设计 4.4) ----------------


def test_image_gate_failure_aborts_before_any_click(monkeypatch):
    """图数闸不过 → 后续编辑步、组件步、发布**零调用**,笔记原样未动。

    设计流程③原写的是"闸不过→图片落 error,文本/组件照常走";以 4.4 为准收严成整单弃提交:
    expected 对不上说明调用方对这篇的认知整体过期,替他提交剩下一半意图与静默丢改动同病。
    """
    calls = _wire(monkeypatch, [], gate_error="image_count_mismatch: 页面实数 6 ≠ expected 4")

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert [c for c in calls if isinstance(c, str)] == ["open"]   # 只进了页面,什么都没做
    assert "publish" not in calls
    assert result["status"] == "failed"
    assert result["submitted"] is False
    assert result["aborted_before_submit"] is True
    assert "image_count_mismatch" in result["error"]
    # 请求的每一项都没提交没回读 → applied 全 None
    assert set(result["applied"]) == {
        "image_remove", "image_add", "title", "content", "activity"
    }
    assert all(v is None for v in result["applied"].values())
    # 因前序失败压根没执行的项要能与"执行了但失败"区分开
    reasons = {f["component"]: f["reason"] for f in result["failed"]}
    assert "image_count_mismatch" in reasons["image_remove"]
    assert "image_count_mismatch" in reasons["image_add"]
    for key in ("title", "content", "activity"):
        assert "skipped_due_to_abort" in reasons[key]
    # 已留底的部分如实带上
    assert result["images_before"] == 4 and result["images_after"] is None


@pytest.mark.parametrize(
    "failing, done_before",
    [
        ("image_remove", []),
        ("title", ["image_remove", "image_add"]),
        ("content", ["image_remove", "image_add", "title"]),
    ],
)
def test_any_destructive_step_failure_aborts_submit(monkeypatch, failing, done_before):
    """破坏性步任一 error → 立刻停手、绝不点发布(残缺态提交出去不可逆)。"""
    calls = _wire(
        monkeypatch, [],
        steps={failing: {"status": "error", "reason": f"{failing}_boom: 这一步没成",
                         "topics_dropped": ["身边的心理学"]}},
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert [c for c in calls if isinstance(c, str)] == ["open", *done_before, failing]
    assert "publish" not in calls and "components" not in calls
    assert result["aborted_before_submit"] is True and result["submitted"] is False
    assert result["status"] == "failed" and f"{failing}_boom" in result["error"]
    assert all(v is None for v in result["applied"].values())
    reasons = {f["component"]: f["reason"] for f in result["failed"]}
    assert f"{failing}_boom" in reasons[failing]
    assert "skipped_due_to_abort" in reasons["activity"]


def test_step_exception_also_aborts_instead_of_escaping(monkeypatch):
    """步骤函数抛异常也收敛成弃提交:异常穿出去就丢了「笔记原样未动、可安全重试」这条信息。"""
    calls = _wire(monkeypatch, [])

    def boom(*_a, **_kw):
        raise RuntimeError("句柄脱离 DOM")

    monkeypatch.setattr(bnc, "apply_title_edit", boom)

    result = _run(title="新标题")

    assert "publish" not in calls
    assert result["aborted_before_submit"] is True
    assert "title_exception" in result["error"]


# ---------------- 全部成功:一次提交 + 回读判据(设计 3.2) ----------------


def test_all_done_submits_once_and_verifies_each_criterion(monkeypatch):
    """全 done → 只提交一次;标题全等 / 正文前缀 / 图数等式吃**实删实增**。"""
    calls = _wire(
        monkeypatch, [],
        # 留底 4 张,删 1 加 2 → 回读该是 5 张
        image_counts=(4, 5),
        title_read="新标题",
        # 活动把话题追加在新正文末尾:全等必然假阴性,判据只能是前缀
        body_read="新正文 #心理学小课堂[话题]#",
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert calls.count("publish") == 1
    assert result["status"] == "done" and result["submitted"] is True
    assert result["applied"] == {
        "activity": True, "image_remove": True, "image_add": True,
        "title": True, "content": True,
    }
    assert result["failed"] == []
    assert result["images_before"] == 4 and result["images_after"] == 5
    assert result["topics_dropped"] == ["身边的心理学"]
    # 回读真值随结果带出(服务层台账回写只认它)
    assert result["read_back"] == {"title": "新标题", "content": "新正文 #心理学小课堂[话题]#"}
    # 活动追加了什么,拿**替换后**的正文做差 —— 拿旧正文做差会把新正文里自带的话题
    # 全算成"活动注入的",那是假报
    assert result["topics_injected"] == ["心理学小课堂"]
    assert result["permission_preserved"] is True
    # readback_summary:正文+图片都改过 → 六个字段全有值,零成本从回读结果切出
    body = "新正文 #心理学小课堂[话题]#"
    assert result["readback_summary"] == {
        "content_length": len(body),
        "content_head": body[:30],
        "content_tail": body[-40:],
        "topics_count": 1,        # 心理学小课堂
        "image_count": 5,         # 提交后回读图数(images_after)
        "last_image": "b.png",    # add_images 末项 basename(/tmp/b.png)
    }


def test_readback_mismatch_is_false_not_done(monkeypatch):
    """回读对不上一律判 False:这条产品线的失败是静默的,"没报错"从来不是凭据。"""
    _wire(
        monkeypatch, [],
        image_counts=(4, 4),                 # 删了 1 加了 2 却还是 4 张 → 等式不成立
        title_read="平台改写过的标题",        # 与目标不全等
        body_read="完全不是我们写的正文",      # 不以目标正文开头
    )

    result = _run(**_FULL_EDIT)

    assert result["status"] == "failed"
    assert result["applied"] == {
        "image_remove": False, "image_add": False, "title": False, "content": False,
    }
    # 弃提交是另一种终态:这次是真提交了、只是没生效,调用方**不能**盲目重试
    assert result["aborted_before_submit"] is False and result["submitted"] is True
    # False 态兜底文案 = "确认没生效"(与 None 态"状态未知"处置不同,运营 §五-1)
    reasons = {f["component"]: f["reason"] for f in result["failed"]}
    assert "确认没生效" in reasons["title"]


def test_unreadable_readback_is_none_not_false(monkeypatch):
    """读不出 → None(未确认),绝不当成生效:``title=""`` 清空路径尤其踩得到。"""
    _wire(monkeypatch, [], image_counts=(4, None), title_read=None, body_read=None)

    result = _run(**_FULL_EDIT)

    assert result["applied"] == {
        "image_remove": None, "image_add": None, "title": None, "content": None,
    }
    assert result["read_back"] == {"title": None, "content": None}
    # None 态兜底文案 = "状态未知,先核对再决定"(绝不误导成"没生效")
    reasons = {f["component"]: f["reason"] for f in result["failed"]}
    assert "状态未知" in reasons["title"] and "别盲目重跑" in reasons["title"]


# ---------------- 纯编辑 / 纯组件 ----------------


def test_pure_edit_request_submits_without_components(monkeypatch):
    """没有任何组件的纯编辑请求照样提交 —— "至少一项成才提交"要认编辑步。"""
    calls = _wire(monkeypatch, [], steps={"content": _CONTENT_NO_TOPICS},
                  body_texts=("旧正文", "新正文"), body_read="新正文")

    result = _run(title="新标题", content="新正文")

    assert calls.count("publish") == 1
    assert result["status"] == "done"
    assert result["applied"] == {"title": True, "content": True}
    # 没请求图片操作就不带图数键(也没跑过清点)
    assert "images_before" not in result


def test_pure_component_request_is_untouched(monkeypatch):
    """纯组件请求:不走任何编辑步,结果形状与接线前一致(只多一个 aborted_before_submit)。"""
    calls = _wire(monkeypatch, [])

    result = _run(collection_id="c1", activity_id="43561")

    assert [c for c in calls if isinstance(c, str)] == [
        "open", "components", "publish", "open"
    ]
    assert result["applied"] == {"collection": True, "activity": True}
    for key in ("topics_dropped", "images_before", "images_after", "read_back",
                "readback_summary"):
        assert key not in result, f"纯组件请求不该多出 {key}"
    assert result["aborted_before_submit"] is False


# ---------------- readback_summary(2026-08-09 内容运营取证) ----------------


def test_readback_summary_content_only_nulls_image_fields(monkeypatch):
    """纯正文编辑(没动图):摘要在,content_* 有值,image_count / last_image 为 null。"""
    _wire(monkeypatch, [], steps={"content": _CONTENT_NO_TOPICS},
          body_texts=("旧正文", "新正文"), body_read="新正文")

    result = _run(content="新正文")

    summary = result["readback_summary"]
    assert summary["content_length"] == len("新正文")
    assert summary["content_head"] == "新正文" and summary["content_tail"] == "新正文"
    assert summary["topics_count"] == 0            # 正文里没有话题实体
    # 没请求图片操作 → 没跑清点,两个图片字段都是 null(不是 0)
    assert summary["image_count"] is None and summary["last_image"] is None


def test_readback_summary_image_only_nulls_content_fields(monkeypatch):
    """纯追加图片(没动正文):摘要在,image_count / last_image 有值,content_* 为 null。"""
    _wire(monkeypatch, [], image_counts=(4, 6), body_texts=("正文不变", "正文不变"))

    result = _run(add_images=["/tmp/x.png", "/tmp/y.png"], expected_image_count=4)

    summary = result["readback_summary"]
    # 正文没编辑 → read_back 里没有 content 键 → content_* / topics_count 全 null
    assert summary["content_length"] is None and summary["topics_count"] is None
    assert summary["content_head"] is None and summary["content_tail"] is None
    assert summary["image_count"] == 6              # 提交后回读图数(images_after)
    assert summary["last_image"] == "y.png"         # add_images 末项 basename


def test_readback_summary_pure_remove_has_null_last_image(monkeypatch):
    """纯删图(没追加):last_image 为 null —— 回读侧只有图**数**,认不出末图是哪张。"""
    _wire(monkeypatch, [], image_counts=(4, 3), body_texts=("正文不变", "正文不变"))

    result = _run(remove_image_indexes=[2], expected_image_count=4)

    summary = result["readback_summary"]
    assert summary["image_count"] == 3
    assert summary["last_image"] is None


def test_pure_component_all_failed_still_skips_publish(monkeypatch):
    """编辑器内一项都没设上仍然不点发布 —— 接线不许把这条老纪律冲掉。"""
    calls = _wire(
        monkeypatch, [],
        components={"collection": {"status": "error", "reason": "collection_not_applied"}},
    )

    result = _run(collection_id="c1")

    assert "publish" not in calls
    assert result["submitted"] is False and result["status"] == "failed"
    assert result["aborted_before_submit"] is False   # 不是弃提交,是"没东西可提交"


# ---------------- 混合请求 ----------------


def test_mixed_request_partially_applied(monkeypatch):
    """标题成了、活动没成 → partially_applied,failed 里只有活动。"""
    _wire(monkeypatch, [], activity_linked=False, body_texts=("旧正文", "旧正文"))

    result = _run(title="新标题", activity_id="43561")

    assert result["status"] == "partially_applied"
    assert result["applied"] == {"activity": False, "title": True}
    assert [f["component"] for f in result["failed"]] == ["activity"]


# ---------------- 补录原创声明的编排(运营 2026-08-08 来文) ----------------


def _wire_original(monkeypatch, calls, outcome):
    """把原创声明步换成可编程 stub,并把**它收到的 kwargs** 记进 ``calls``。

    记 kwargs 是这组用例的要害:运营特意问过"编辑页补声明是不是走同一段协议弹窗逻辑",
    答案必须由测试钉住,不能靠人读代码保证。
    """
    def fake_apply(_page, _human, **kw):
        calls.append(("original_declaration", kw))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(bnc, "apply_original_declaration", fake_apply)


def test_original_declaration_reuses_the_publish_chain_function(monkeypatch):
    """补声明调的必须是**发布链那一个** ``apply_original_declaration``,且带协议弹窗链。

    这是运营来文里点名要确认的事:08-07 那个「拟人随机偏移 40% 概率撞上《原创声明须知》
    超链接」的修复在这个函数**内部**,编辑链只要共用它,修复就自动覆盖。要是哪天有人
    在编辑链里另写一份协议弹窗逻辑,这条会红。
    """
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {"status": "done", "observed": {"via": "consent_modal"}})

    result = _run(_Page(original_checked=True), set_original_declaration=True)

    hit = [kw for key, kw in [c for c in calls if isinstance(c, tuple)]
           if key == "original_declaration"]
    assert len(hit) == 1, f"补声明步应恰好跑一次: {calls}"
    assert hit[0] == {"handle_consent_modal": True}, (
        f"必须带 handle_consent_modal=True 走协议弹窗链,实收 {hit[0]}"
    )
    assert result["applied"] == {"original_declaration": True}
    assert result["status"] == "done"


def test_original_declaration_runs_after_components_and_before_publish(monkeypatch):
    """次序与发布链一致:三组件 → 原创声明 → 发布,且全流程仍只有一次提交。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {"status": "done"})

    _run(_Page(original_checked=True), collection_id="c1", set_original_declaration=True)

    flat = [c[0] if isinstance(c, tuple) else c for c in calls]
    assert flat.index("components") < flat.index("original_declaration")
    assert flat.index("original_declaration") < flat.index("publish")
    assert flat.count("publish") == 1


def test_original_declaration_only_and_skipped_never_submits(monkeypatch):
    """只请求补声明、且本就是开态 → **一次发布都不点**,零改动不值得付一次全量覆盖提交。

    运营要拿它对 49 篇批量重跑,每篇白提交一次就是几十次真发布。
    """
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {"status": "skipped", "observed": "already_on"})

    result = _run(set_original_declaration=True)

    assert "publish" not in [c[0] if isinstance(c, tuple) else c for c in calls]
    assert result["submitted"] is False
    assert result["status"] == "done"
    assert result["applied"] == {"original_declaration": True}
    assert result["components"]["original_declaration"]["status"] == "skipped"


def test_skipped_declaration_still_submits_when_something_else_changed(monkeypatch):
    """本就是开态、但同一单里还挂了合集 → 照常提交(零改动豁免只对"整单零改动"生效)。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {"status": "skipped", "observed": "already_on"})

    result = _run(_Page(original_checked=True),
                  collection_id="c1", set_original_declaration=True)

    assert [c[0] if isinstance(c, tuple) else c for c in calls].count("publish") == 1
    assert result["submitted"] is True
    assert result["applied"] == {"collection": True, "original_declaration": True}


def test_original_declaration_failure_does_not_block_other_components(monkeypatch):
    """补声明失败**不阻断**其余组件(与三组件同款:告警不阻断)。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {
        "status": "error", "reason": "original_consent_not_ticked: 点了但回读仍未勾",
        "observed": {"consent_ticked": False},
    })

    result = _run(_Page(original_checked=False),
                  collection_id="c1", set_original_declaration=True)

    assert result["submitted"] is True, "合集是真改动,该提交还得提交"
    assert result["applied"] == {"collection": True, "original_declaration": False}
    assert result["status"] == "partially_applied"
    reason = next(f["reason"] for f in result["failed"]
                  if f["component"] == "original_declaration")
    assert reason.startswith("original_consent_not_ticked:"), reason


def test_original_declaration_only_failure_is_whole_job_failed(monkeypatch):
    """本单只有补声明这一件事,它失败 = 整单失败(没有"其余"可言),且不点发布。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {
        "status": "error", "reason": "original_confirm_never_enabled: 勾了同意但按钮没解禁",
        "observed": {"confirm_enabled": False},
    })

    result = _run(set_original_declaration=True)

    assert "publish" not in [c[0] if isinstance(c, tuple) else c for c in calls]
    assert result["submitted"] is False
    assert result["status"] == "failed"
    assert "note_components_all_failed" in result["error"]
    assert result["components"]["original_declaration"]["observed"] == {
        "confirm_enabled": False}


def test_original_declaration_exception_is_caught_not_escaped(monkeypatch):
    """补声明抛异常也只落 error,绝不穿出去 —— 穿出去会丢掉其余组件的结果。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, RuntimeError("弹窗炸了"))

    result = _run(_Page(original_checked=False),
                  collection_id="c1", set_original_declaration=True)

    assert result["components"]["original_declaration"]["status"] == "error"
    assert "弹窗炸了" in result["components"]["original_declaration"]["reason"]
    assert result["applied"]["collection"] is True


@pytest.mark.parametrize(
    "checked, expect",
    [(True, True), (False, False), (None, None)],
)
def test_original_declaration_readback_is_three_state(monkeypatch, checked, expect):
    """提交后回读开关 checked 三态如实:true / false / 读不到=null(不乐观当成功)。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {"status": "done"})

    result = _run(_Page(original_checked=checked), set_original_declaration=True)

    assert result["applied"]["original_declaration"] is expect


def test_original_declaration_not_executed_when_edit_step_aborts(monkeypatch):
    """前序破坏性编辑步失败弃提交时,补声明步如实记「因前序失败未执行」——它确实没跑。"""
    calls = []
    _wire(monkeypatch, calls, gate_error="图数对不上", body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, {"status": "done"})

    result = _run(set_original_declaration=True, **_FULL_EDIT)

    assert result["aborted_before_submit"] is True
    assert "original_declaration" not in [
        c[0] for c in calls if isinstance(c, tuple)], "弃提交路径不该跑补声明"
    assert result["components"]["original_declaration"]["reason"] == bnc._SKIPPED_REASON


def test_pure_component_request_has_no_declaration_key(monkeypatch):
    """没请求补声明时,结果里**不许**多出 original_declaration 键(老调用方读同一份 JSON)。"""
    calls = []
    _wire(monkeypatch, calls, body_texts=("旧正文", "旧正文"))
    _wire_original(monkeypatch, calls, AssertionError("没请求就不该跑补声明"))

    result = _run(_Page(original_checked=False), collection_id="c1")

    assert "original_declaration" not in result["applied"]
    assert "original_declaration" not in result["components"]


# ---------------- 服务层:台账回写接线(设计 3.3) ----------------


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


def _wire_service(monkeypatch, browser_result, written):
    """服务层接线用的替身:不起浏览器、不碰库,只看 write_back_ledger 被怎么调。"""

    async def fake_load(_account_id):
        return [{"name": "a", "value": "b"}]

    class _FakeClient:
        def __init__(self, *_a, **_kw):
            self.page = object()

        def start(self):
            return {"success": True}

        def stop(self):
            pass

    async def fake_write_back(_session, account_id, note_id, applied, read_back):
        written.append((account_id, note_id, applied, read_back))
        return True

    monkeypatch.setattr(svc, "load_account_cookies", fake_load)
    monkeypatch.setattr(svc, "SyncClient", _FakeClient)
    monkeypatch.setattr(svc, "set_note_components", lambda *_a, **_kw: browser_result)
    monkeypatch.setattr(svc, "get_session", lambda: _FakeSession())
    monkeypatch.setattr(svc, "write_back_ledger", fake_write_back)


async def test_ledger_written_when_text_applied(monkeypatch):
    """applied.title=True → 调 write_back_ledger(用**回读真值**),结果带 ledger_synced。"""
    written = []
    _wire_service(monkeypatch, {
        "status": "done",
        "applied": {"title": True, "content": None},
        "read_back": {"title": "平台改写过的标题", "content": None},
    }, written)

    result = await svc.execute(7, {"note_id": _NOTE, "title": "新标题"})

    assert result["ledger_synced"] is True
    assert len(written) == 1
    account_id, note_id, applied, read_back = written[0]
    assert (account_id, note_id) == (7, _NOTE)
    assert applied["title"] is True
    assert read_back == {"title": "平台改写过的标题", "content": None}


@pytest.mark.parametrize("applied", [
    {"title": False, "content": None},          # 回读确认没生效
    {"image_add": True},                        # 只改了图 —— 台账不存图列表,没什么可写
    {"collection": True},                       # 纯组件
])
async def test_ledger_not_touched_without_verified_text(monkeypatch, applied):
    """没有回读确认生效的标题/正文 → 不开 session、不调回写、**不带 ledger_synced 键**。"""
    written = []
    _wire_service(monkeypatch, {"status": "done", "applied": applied}, written)

    result = await svc.execute(7, {"note_id": _NOTE, "collection_id": "c1"})

    assert written == []
    assert "ledger_synced" not in result


# ---------------- 被引用笔记归谁:查台账 + 直传浏览器层(2026-08-13 缺陷 A 第二层) ----------------
#
# 浏览器层查不了库,而"这篇是不是本账号自己的"恰恰是降级门唯一站得住的依据:
# 弹窗候选列表懒加载翻不全时,"不在候选里"会被误当成"这是别人的笔记",于是去走
# 「他人笔记」tab —— 那条路按设计排除本账号笔记,检索必然返回空,两路全死。
# 2026-08-12/13 三篇引用挂不上就是这么来的(目标全是各自账号自己的公开笔记)。


@pytest.fixture
def svc_session(monkeypatch, db):
    """把 ``svc.get_session`` 接到 conftest 的临时库上(真建表、真查询)。"""

    class _Ctx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(svc, "get_session", lambda: _Ctx())
    return db


async def _seed_note(session, account_id, note_id):
    from datetime import datetime

    from app.models.published_note import PublishedNote

    session.add(PublishedNote(
        account_id=account_id, note_id=note_id, title="某篇",
        permission_code=0, published_at=datetime(2026, 8, 1), sync_status="linked",
    ))
    await session.commit()


async def test_quoted_note_is_own_true_for_same_account(svc_session):
    """台账里这篇挂在**本账号**下 → True(浏览器层据此拒绝走他人 tab)。"""
    await _seed_note(svc_session, 7, "6a6848bd0000000001002c0c")

    assert await svc._quoted_note_is_own(7, "6a6848bd0000000001002c0c") is True


async def test_quoted_note_is_own_false_for_other_account(svc_session):
    """台账里有这篇但挂在**别的号**下 → False(他人 tab 正是该管这种)。"""
    await _seed_note(svc_session, 1, "6a6848bd0000000001002c0c")

    assert await svc._quoted_note_is_own(7, "6a6848bd0000000001002c0c") is False


async def test_quoted_note_is_own_none_when_absent(svc_session):
    """台账里根本没有这篇 → None,**不是 False**。

    两者必须分开:台账没同步到不等于"是别人的",跨账号引用接待员联系方式那篇是真实业务,
    一刀切成 False 会把它连带堵死。
    """
    assert await svc._quoted_note_is_own(7, "从没见过的id") is None


async def test_quoted_note_is_own_skips_query_without_id(monkeypatch):
    """没请求引用 → 直接 None,**一次库都不查**(纯组件请求的开销不能因此变大)。"""
    def boom():
        raise AssertionError("没有 quoted_note_id 时不该开 session")

    monkeypatch.setattr(svc, "get_session", boom)

    assert await svc._quoted_note_is_own(7, None) is None


async def test_execute_passes_owner_flag_to_browser_layer(monkeypatch, svc_session):
    """服务层查完台账把结论**直传**浏览器层(这条断的就是"查了却没传下去")。"""
    await _seed_note(svc_session, 7, "6a6848bd0000000001002c0c")
    seen = {}

    async def fake_load(_account_id):
        return [{"name": "a", "value": "b"}]

    class _FakeClient:
        def __init__(self, *_a, **_kw):
            self.page = object()

        def start(self):
            return {"success": True}

        def stop(self):
            pass

    def fake_set(*_a, **kwargs):
        seen.update(kwargs)
        return {"status": "done", "applied": {"quote": True}}

    monkeypatch.setattr(svc, "load_account_cookies", fake_load)
    monkeypatch.setattr(svc, "SyncClient", _FakeClient)
    monkeypatch.setattr(svc, "set_note_components", fake_set)

    await svc.execute(7, {"note_id": _NOTE, "quoted_note_id": "6a6848bd0000000001002c0c"})

    assert seen["quoted_note_is_own"] is True


# ---------------- 正文替换 + 重挂话题(运营 40 篇危机热线批量修复) ----------------
#
# 场景:``set_content`` 整体替换正文修热线号码,话题锚是正文内实体,替换后 topics 从 5 个
# 变 []。同一个 job 里紧接着重挂话题。这里锁死两条:
#
# - **差集按替换后的正文算**:``body_after`` 在编辑步之后才读,替换已把话题冲掉 → existing
#   为空 → 请求的话题全进 to_add(追加语义在这个场景下即达成"设置")。若差集误按替换前的
#   正文算,会把 5 个话题全判成"已存在"而一个都不补,且**静默** —— 这是本组测试的立命之本;
# - **一次提交**:正文与话题混在同一次全量覆盖提交里,不因为多了话题就多提交一次。


def _stub_append_topics(monkeypatch, seen):
    """把 append_topics 打桩成"点选全中",记录编排层喂进来的差集。"""

    def fake_append(_page, _human, to_add):
        seen["to_add"] = list(to_add)
        return {"status": "done", "in_editor_added": list(to_add), "failed": []}

    monkeypatch.setattr(bnc, "append_topics", fake_append)


def test_topics_replanned_after_content_replacement_wiped_them(monkeypatch):
    """正文替换冲掉话题 → 保留步先挂回旧的,补挂差集里只剩**真正新增**的那个,只提交一次。

    0.24.14 之前这里补的是"旧话题 + 新话题"一整批(调用方得自己把旧话题抄进 topics);
    现在旧的由保留步在同一次编辑里挂回,补挂步只处理请求里真新增的。差集仍然按**替换后**
    (且保留重挂后)的正文算 —— 按替换前算会把已经挂回去的旧话题再补一遍,重复挂会白占
    10 个名额;而"同一话题两种来源都占的按保留档算"正是靠这条差集自然达成的。
    """
    calls, seen = [], {}
    _wire(
        monkeypatch, calls,
        steps={"content": {"status": "done",
                           "body_before": "旧正文 #失眠[话题]# #焦虑[话题]#",
                           "topics_dropped": ["失眠", "焦虑"],
                           "body_read_back": "新正文(热线已更正)"},
               "topic_preserve": {
                   "status": "done", "requested": ["失眠", "焦虑"],
                   "in_editor_added": ["失眠", "焦虑"], "missing": [], "failed": [],
                   "body_read_back": "新正文(热线已更正) #失眠[话题]# #焦虑[话题]#"}},
        # 留底(含旧话题) / 保留重挂之后 / 提交后回读(新增的也挂上了)
        body_texts=("旧正文 #失眠[话题]# #焦虑[话题]#",
                    "新正文(热线已更正) #失眠[话题]# #焦虑[话题]#",
                    "新正文(热线已更正) #失眠[话题]# #焦虑[话题]# #热线[话题]#"),
        body_read="新正文(热线已更正) #失眠[话题]# #焦虑[话题]# #热线[话题]#",
    )
    _stub_append_topics(monkeypatch, seen)

    result = _run(content="新正文(热线已更正)", topics=["失眠", "焦虑", "热线"])

    # 旧的两个已被保留步挂回 → 补挂步只补真正新增的那个
    assert seen["to_add"] == ["热线"]
    assert result["topics_existing"] == ["失眠", "焦虑"]
    assert calls.count("publish") == 1                 # 正文+保留+补话题共用一次全量覆盖提交
    assert result["status"] == "done"
    assert set(result["applied"]["topics"]) == {"失眠", "焦虑", "热线"}
    assert result["topics_added"] == ["热线"]
    assert result["topics_failed"] == []
    # 替换冲掉了哪些话题仍如实上报(与"保住了"是两件事,别互相掩盖)
    assert result["topics_dropped"] == ["失眠", "焦虑"]
    assert result["topics_preserved"] == ["失眠", "焦虑"]


def test_topics_run_after_content_edit_never_before(monkeypatch):
    """顺序红线:补话题必须在正文编辑之后 —— 反过来会被 ``Ctrl+A`` 整体替换连根冲掉。"""
    calls, seen = [], {}

    def fake_append(_page, _human, to_add):
        calls.append("topics")
        seen["to_add"] = list(to_add)
        return {"status": "done", "in_editor_added": list(to_add), "failed": []}

    _wire(monkeypatch, calls, steps={"content": _CONTENT_NO_TOPICS},
          body_texts=("旧正文", "新正文", "新正文 #失眠[话题]#"),
          body_read="新正文 #失眠[话题]#")
    monkeypatch.setattr(bnc, "append_topics", fake_append)

    _run(content="新正文", topics=["失眠"])

    assert calls.index("content") < calls.index("topics") < calls.index("publish")


def test_topics_that_do_not_fit_body_limit_fail_loud_not_silently_cut(monkeypatch):
    """正文顶到天花板 → 装不下的话题**当场报码**,不打进去让平台静默剪尾巴。

    平台对超 1000 字是**静默截断**(运营实锤),挂上去再被剪掉 = 我们报成功、笔记实际
    缺尾巴。故挂话题前按回读到的正文长度算投影,装不下就不打字、进 topics_failed 报码。
    正文改动本身照常提交(话题是追加语义,失败不阻断、不弃提交)。
    """
    calls, seen = [], {}
    long_body = "字" * 995
    _wire(
        monkeypatch, calls,
        steps={"content": {"status": "done", "body_before": "旧正文",
                           "topics_dropped": [], "body_read_back": long_body}},
        body_texts=("旧正文", long_body, long_body),
        body_read=long_body,
    )
    _stub_append_topics(monkeypatch, seen)

    result = _run(content=long_body, topics=["失眠"])

    # " #失眠[话题]#" = 9 字,995+9=1004 > 1000 → 一个字都不打
    assert "to_add" not in seen
    assert calls.count("publish") == 1                 # 正文改动照常提交
    assert result["applied"]["content"] is True
    failed = result["topics_failed"]
    assert [f["component"] for f in failed] == ["topic:失眠"]
    assert failed[0]["reason"].startswith("topic_body_limit_exceeded:")
    assert failed[0]["projected_length"] == 1004
    assert failed[0]["limit"] == 1000
    # 正文成了、话题没挂上 → 部分生效,不谎报 done
    assert result["status"] == "partially_applied"


def test_topics_only_request_over_body_limit_never_submits(monkeypatch):
    """纯话题请求打在本就接近天花板的长笔记上:零点击零提交,整单 failed 带码。

    这不是假想场景——存量长正文笔记(接近 1000 字)本就存在,给它补话题就会撞上。
    一个话题都没补上 = 没有任何"要提交的变更",绝不为此付一次全量覆盖提交的风险。
    """
    calls, seen = [], {}
    long_body = "字" * 995
    _wire(monkeypatch, calls, body_texts=(long_body, long_body), body_read=long_body)
    _stub_append_topics(monkeypatch, seen)

    result = _run(topics=["失眠"])

    assert "to_add" not in seen                        # 一个字都没打
    assert calls.count("publish") == 0                 # 零提交
    assert result["status"] == "failed"
    assert result["topics_failed"][0]["reason"].startswith("topic_body_limit_exceeded:")
    assert result["topics_failed"][0]["projected_length"] == 1004
    assert "note_components_all_failed" in result["error"]


# ---------------- 编辑内保留(0.24.14 / DEBT #52) ----------------
#
# 背景:``apply_content_edit`` 整体替换会把既有话题实体一并冲掉,这是设计内行为;08-17 起
# 运营工具丢了配套的 topics 参数,≈23 篇笔记的话题实体被清零 —— 回执每单都如实报了
# topics_dropped,却没人读。裁决是**把保留做进编辑动作本身**:正文打完、发布还没点的时候
# 就把话题挂回去,挂不回就整单弃提交。
#
# 本组钉编排:名单怎么算出来的、失败走哪条路、回执说了什么。步骤内部由 test_note_topics.py
# 的 apply_topic_preserve 那一组钉。


def test_preserve_failure_aborts_the_whole_submit(monkeypatch):
    """保留话题挂不回去 → **整单弃提交**:一次发布都不点,笔记连同原话题原样未动。

    这是与「补挂话题」失败语义的分水岭:那边是"追加没成功、正文原内容无损"故不连坐;
    这边提交出去笔记就真丢了本来就有的话题,与删错图同族 —— 不可逆,只能不提交。
    """
    calls = _wire(
        monkeypatch, [],
        steps={"topic_preserve": {
            "status": "error",
            "reason": "topic_preserve_not_remounted: 保留话题 ['身边的心理学'] 没能挂回编辑器",
            "requested": ["身边的心理学"], "in_editor_added": [],
            "missing": ["身边的心理学"], "failed": [],
        }},
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    # 到保留步为止就停手:组件步、发布都没发生
    assert [c for c in calls if isinstance(c, str)] == [
        "open", "image_remove", "image_add", "title", "content", "topic_preserve",
    ]
    assert "publish" not in calls and "components" not in calls
    assert result["aborted_before_submit"] is True and result["submitted"] is False
    assert result["status"] == "failed"
    # 失败原因带上是哪几个话题没挂回(不是只给一个光秃秃的码)
    assert "topic_preserve_not_remounted" in result["error"]
    assert "身边的心理学" in result["error"]
    reasons = {f["component"]: f["reason"] for f in result["failed"]}
    assert "topic_preserve_not_remounted" in reasons["topic_preserve"]
    # 组件如实记「因前序失败未执行」,别让调用方以为设上了
    assert "skipped_due_to_abort" in reasons["activity"]
    # 弃提交时保留名单恒为空:一次提交都没发生,谈不上"保住了几个"
    assert result["topics_preserved"] == []


def test_preserve_success_reports_what_was_kept(monkeypatch):
    """保留成功 → 照常提交,回执里 topics_preserved 给**平台实况确认**真挂回去的那些。"""
    calls = _wire(monkeypatch, [])

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert calls.count("publish") == 1
    assert result["status"] == "done" and result["failed"] == []
    assert result["topics_preserved"] == ["身边的心理学"]
    assert result["topics_tail_stripped"] == []
    # topics_dropped 语义不变:替换前的既有实体名单,与"保住了没有"是两件事
    assert result["topics_dropped"] == ["身边的心理学"]


def test_tail_topic_markers_are_stripped_before_typing_and_remounted(monkeypatch):
    """请求 content 尾部的话题标记:**打进编辑器的是剥完的正文**,标记进保留名单重挂。

    逐字打进去只是字面文本、不参与分发 —— 这正是运营拿平台现读正文回写时踩的形态。
    """
    calls = _wire(
        monkeypatch, [],
        steps={"content": {"status": "done", "body_before": "旧正文 #身边的心理学[话题]#",
                           "topics_dropped": ["身边的心理学"],
                           "body_read_back": "新正文"},
               "topic_preserve": {"status": "done", "requested": ["身边的心理学", "失眠"],
                                  "in_editor_added": ["身边的心理学", "失眠"], "missing": [],
                                  "failed": [],
                                  "body_read_back": "新正文 #身边的心理学[话题]# #失眠[话题]#"}},
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]# #失眠[话题]#"),
        body_read="新正文 #身边的心理学[话题]# #失眠[话题]#",
    )

    result = _run(content="新正文 #失眠[话题]#")

    # 正文步收到的是**剥完**的文本(尾部标记没被逐字打进去)
    assert ("content", "新正文") in calls
    assert ("content", "新正文 #失眠[话题]#") not in calls
    # 保留名单 = 旧实体在前、尾部剥下来的在后
    assert ("preserve", ["身边的心理学", "失眠"]) in calls
    assert result["topics_tail_stripped"] == ["失眠"]
    assert result["topics_preserved"] == ["身边的心理学", "失眠"]
    assert result["status"] == "done"


def test_preserved_topics_are_not_reported_as_activity_injected(monkeypatch):
    """差值基线用**重挂之后**的正文:刚挂回去的旧实体不许算进 topics_injected。

    拿正文步的回读当基线的话,保留话题会被算成"关联活动往正文追加的",那是假报 ——
    而这条产品线最忌讳的就是假报。
    """
    _wire(monkeypatch, [])

    result = _run(activity_id="43561", **_FULL_EDIT)

    # 活动真注入的只有 #心理学小课堂;#身边的心理学 是我们自己挂回去的
    assert result["topics_injected"] == ["心理学小课堂"]
    assert result["body_appended"] == "#心理学小课堂[话题]#"


def test_preserved_topic_lost_on_platform_downgrades_status(monkeypatch):
    """编辑器里挂回去了、提交后平台实况却没有 → 不谎报 done,如实降级并点名丢了谁。

    提交已经发生、收不回来 —— 能做的只有别把一次真丢话题的编辑报成全绿。
    """
    _wire(
        monkeypatch, [],
        # 提交后回读:平台把刚挂回去的 #身边的心理学 静默丢了
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]# #心理学小课堂[话题]#",
                    "新正文 #心理学小课堂[话题]#"),
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert result["submitted"] is True
    assert result["status"] == "partially_applied"
    assert result["topics_preserved"] == []
    lost = [f for f in result["failed"] if f["component"] == "topic_preserve"]
    assert len(lost) == 1
    assert lost[0]["reason"].startswith("topic_preserve_lost_on_platform:")
    assert lost[0]["lost_topics"] == ["身边的心理学"]


def test_preserved_unreadable_platform_body_says_unknown(monkeypatch):
    """平台正文读不出 → topics_preserved=None(**不知道**),不当成"一个都没保住"。"""
    _wire(
        monkeypatch, [],
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]# #心理学小课堂[话题]#",
                    ""),      # read_body_text 读不出时回的就是空串
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert result["topics_preserved"] is None
    # "不知道"不该顺手记一笔"丢了" —— 那是把缺席当证据
    assert [f for f in result["failed"] if f["component"] == "topic_preserve"] == []


def test_note_without_topics_never_runs_the_preserve_step(monkeypatch):
    """旧行为兼容:旧正文没实体、请求 content 也没尾部标记 → 保留步一次都不调用。"""
    calls = _wire(monkeypatch, [], steps={"content": _CONTENT_NO_TOPICS},
                  body_texts=("旧正文", "新正文"), body_read="新正文")

    result = _run(content="新正文")

    assert "topic_preserve" not in calls
    assert result["status"] == "done"
    assert result["topics_preserved"] == [] and result["topics_tail_stripped"] == []


def test_pure_component_request_has_no_preserve_keys(monkeypatch):
    """纯组件请求零变化:不走保留步,结果里也不多出保留相关的键。"""
    calls = _wire(monkeypatch, [])

    result = _run(collection_id="c1", activity_id="43561")

    assert "topic_preserve" not in calls
    for key in ("topics_preserved", "topics_tail_stripped"):
        assert key not in result, f"纯组件请求不该多出 {key}"


def test_explicit_topics_failure_does_not_abort_when_preserve_succeeded(monkeypatch):
    """两档失败语义并存:保留成了就照常提交,显式新增话题挂不上只记账、**不弃提交**。"""
    calls, seen = [], {}
    _wire(
        monkeypatch, calls,
        steps={"topic_preserve": {
            "status": "done", "requested": ["身边的心理学"],
            "in_editor_added": ["身边的心理学"], "missing": [], "failed": [],
            "body_read_back": "新正文 #身边的心理学[话题]#"}},
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]#",
                    # 提交后:保留的在,显式请求的「热线」平台没收下
                    "新正文 #身边的心理学[话题]#"),
        body_read="新正文 #身边的心理学[话题]#",
    )
    _stub_append_topics(monkeypatch, seen)

    result = _run(content="新正文", topics=["热线"])

    assert seen["to_add"] == ["热线"]                 # 显式话题照常走补挂步
    assert calls.count("publish") == 1               # 保留成了 → 照常提交,不弃提交
    assert result["aborted_before_submit"] is False
    assert result["topics_preserved"] == ["身边的心理学"]
    # 显式那个没挂上,只进 topics_failed,不连坐保留、不连坐正文
    assert [f["component"] for f in result["topics_failed"]] == ["topic:热线"]
    assert result["applied"]["content"] is True


# ---------------- 提交三态:超时不是"没提交"(0.24.14 审查 P1) ----------------
#
# _wait_submitted 25s 超时时 submitted 是 None —— 发布**点过了**,只是没等到响应。旧写法
# 把它和"一次都没点"压成同一个 submitted=False,于是 topics_preserved 被置 [](契约是
# 「弃提交没发生」),平台实况比对整个不跑:一次"改没改成未知"的编辑被谎报成"一次都没提交"。
# 超时永不当终态(DEBT #50 族),而 _verify_after_submit 反正刚重进过页面,照实况判就是了。


def test_submit_timeout_still_judges_preserved_by_platform_truth(monkeypatch):
    """提交响应超时 → topics_preserved 照**平台实况**给名单,不是 []。"""
    _wire(
        monkeypatch, [],
        submit_response=None,                    # 点了发布,没等到响应
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]# #心理学小课堂[话题]#",
                    # 重进页面读到的平台实况:保留话题确实在
                    "新正文 #身边的心理学[话题]# #心理学小课堂[话题]#"),
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert result["topics_preserved"] == ["身边的心理学"], "超时不该把实况判弃掉"
    assert result["topics_preserved"] != []
    # 三态:点了但没等到确认 = null(不知道),不是 false(确认没提交)
    assert result["submit_confirmed"] is None
    assert result["submitted"] is False, "老键语义与类型不变(向后兼容)"


def test_submit_timeout_reports_lost_topics_instead_of_hiding_them(monkeypatch):
    """超时 + 平台实况里保留话题真没了 → 照样如实报丢,不因"没等到响应"就闭嘴。"""
    _wire(
        monkeypatch, [],
        submit_response=None,
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]# #心理学小课堂[话题]#",
                    "新正文 #心理学小课堂[话题]#"),      # 保留的那个平台上没有
    )

    result = _run(activity_id="43561", **_FULL_EDIT)

    assert result["topics_preserved"] == []
    lost = [f for f in result["failed"] if f["component"] == "topic_preserve"]
    assert len(lost) == 1 and lost[0]["lost_topics"] == ["身边的心理学"]
    assert result["submit_confirmed"] is None


def test_submit_confirmed_three_states(monkeypatch):
    """三态各就各位:确认提交=true / 一次都没点=false / 点了没等到响应=null。"""
    # ① 收到响应
    _wire(monkeypatch, [])
    assert _run(activity_id="43561", **_FULL_EDIT)["submit_confirmed"] is True

    # ② 弃提交:一次发布都没点 —— false(确认没提交,笔记原样未动可安全重试)
    calls = _wire(monkeypatch, [],
                  steps={"topic_preserve": {
                      "status": "error",
                      "reason": "topic_preserve_not_remounted: 没挂回来",
                      "requested": ["身边的心理学"], "in_editor_added": [],
                      "missing": ["身边的心理学"], "failed": []}})
    aborted = _run(activity_id="43561", **_FULL_EDIT)
    assert "publish" not in calls, "false 这一态的前提就是一次发布都没点"
    assert aborted["submit_confirmed"] is False
    assert aborted["aborted_before_submit"] is True

    # ③ 超时 —— null
    _wire(monkeypatch, [], submit_response=None)
    assert _run(activity_id="43561", **_FULL_EDIT)["submit_confirmed"] is None


def test_aborted_submit_marks_requested_topics_as_not_executed(monkeypatch):
    """弃提交时**显式请求过的 topics** 也要如实记「因前序失败未执行」(审查 P2)。

    补话题步排在组件步之后、更加没跑过;而这条路径下 _finalize_topics 压根不会被调用 ——
    不记这一笔,请求里给了 topics 的调用方在回执里一个字都看不到它们的下落。
    """
    calls = _wire(monkeypatch, [],
                  steps={"topic_preserve": {
                      "status": "error",
                      "reason": "topic_preserve_not_remounted: 没挂回来",
                      "requested": ["身边的心理学"], "in_editor_added": [],
                      "missing": ["身边的心理学"], "failed": []}})

    result = _run(topics=["热线", "心理科普"], **_FULL_EDIT)

    assert "publish" not in calls
    assert result["aborted_before_submit"] is True
    assert "skipped_due_to_abort" in result["components"]["topics"]["reason"]
    reasons = {f["component"]: f["reason"] for f in result["failed"]}
    assert "skipped_due_to_abort" in reasons["topics"]


# ---------------- 同一份回执一把尺子:补话题的三条提交路(审查裁决 2) ----------------
#
# 修 topics_preserved 的超时语义之后,如果 topics_added / applied.topics 还按
# topic_plan["existing"](**编辑器提交前**状态)回填,同一份超时回执里就成了两把尺子 ——
# 一个按平台实况判、一个按提交前状态判。收窄修只动 submit_confirmed=null 那条路,
# true / false 两条的既有行为一字不动。下面三条把三条路各钉一遍。


def _topics_wire(monkeypatch, calls, seen, **kw):
    """content 已改 + 显式 topics 的标准接线(保留步用默认 stub 成功)。"""
    _wire(monkeypatch, calls, **kw)
    _stub_append_topics(monkeypatch, seen)


def test_topics_true_path_judges_by_platform_truth_unchanged(monkeypatch):
    """submit_confirmed=true(收到响应)→ 按平台实况判,既有行为一字未动。"""
    calls, seen = [], {}
    _topics_wire(
        monkeypatch, calls, seen,
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]# #热线[话题]#"),
        body_read="新正文 #身边的心理学[话题]# #热线[话题]#",
    )

    result = _run(content="新正文", topics=["热线"])

    assert result["submit_confirmed"] is True
    assert result["topics_added"] == ["热线"]
    assert set(result["applied"]["topics"]) == {"身边的心理学", "热线"}


def test_topics_timeout_path_judges_by_platform_truth_not_editor_state(monkeypatch):
    """submit_confirmed=null(超时)→ 与 preserve **同一策略**:平台实况读得出就按实况。

    此前这里回填 topic_plan["existing"](编辑器提交前状态),于是同一份回执里
    topics_preserved 按实况、topics_added 按提交前状态 —— 两把尺子。
    """
    calls, seen = [], {}
    _topics_wire(
        monkeypatch, calls, seen,
        submit_response=None,                      # 点了发布,没等到响应
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]#",
                    # 平台实况:提交其实成了,热线也挂上了
                    "新正文 #身边的心理学[话题]# #热线[话题]#"),
        body_read="新正文 #身边的心理学[话题]# #热线[话题]#",
    )

    result = _run(content="新正文", topics=["热线"])

    assert result["submit_confirmed"] is None
    # 按实况:热线确实挂上了 —— 回填提交前状态会把它误报成"没挂上"
    assert result["topics_added"] == ["热线"]
    assert set(result["applied"]["topics"]) == {"身边的心理学", "热线"}
    # 同一份回执一把尺子:preserve 与 topics 判据一致
    assert result["topics_preserved"] == ["身边的心理学"]


def test_topics_timeout_with_unreadable_platform_body_is_null_not_empty(monkeypatch):
    """超时 + 平台正文读不出 → applied.topics=null(不知道),不是空列表也不是提交前状态。"""
    calls, seen = [], {}
    _topics_wire(
        monkeypatch, calls, seen,
        submit_response=None,
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]#",
                    ""),                            # read_body_text 读不出回空串
        body_read="新正文 #身边的心理学[话题]#",
    )

    result = _run(content="新正文", topics=["热线"])

    assert result["submit_confirmed"] is None
    assert result["applied"]["topics"] is None, "读不出是「不知道」,不是「一个都没有」"
    assert result["topics_preserved"] is None      # 两边同一把尺子


def test_topics_false_path_keeps_editor_state_unchanged(monkeypatch):
    """submit_confirmed=false(一次发布都没点,幂等零提交)→ 既有行为一字未动。

    这条路没提交过,平台实况就是编辑器现有话题,回填 plan['existing'] 是对的。
    """
    calls, seen = [], {}
    _wire(monkeypatch, calls,
          body_texts=("正文 #复杂性创伤[话题]#", "正文 #复杂性创伤[话题]#"))
    _stub_append_topics(monkeypatch, seen)

    result = _run(topics=["复杂性创伤"])          # 请求的全已挂 → 差集空,零点击零提交

    assert "publish" not in calls
    assert result["submit_confirmed"] is False
    assert result["applied"]["topics"] == ["复杂性创伤"]
    assert result["topics_added"] == []


def test_topics_true_path_with_empty_readback_is_null_not_empty(monkeypatch):
    """submit_confirmed=**true** + 平台正文读回空串 → 也判「不知道」,不判「确认没有」。

    这是审查终裁修掉的最后一格残留:此前 true 路用的是 `extract_topics(platform_body)`,
    空串会算成 [] —— 而**空串在这里只可能是读失败**:正文被编辑过的请求有
    content_sanitized_to_empty 守着,提交出去的正文一定非空。于是同一份回执里
    topics_preserved 报 null(不知道)、topics_added 报 [](确认没有),两把尺子。
    """
    calls, seen = [], {}
    _topics_wire(
        monkeypatch, calls, seen,
        body_texts=("旧正文 #身边的心理学[话题]#",
                    "新正文 #身边的心理学[话题]#",
                    ""),                      # 收到了提交响应,但重进页面正文读不出
        body_read="新正文 #身边的心理学[话题]#",
    )

    result = _run(content="新正文", topics=["热线"])

    assert result["submit_confirmed"] is True          # 响应是收到了的
    assert result["applied"]["topics"] is None, "读不出是「不知道」,不是「一个都没有」"
    assert result["topics_added"] is None, "同理,不拿空列表冒充「确认 0 个」"
    # 同一份回执一把尺子:preserve 侧也报「不知道」
    assert result["topics_preserved"] is None
    # 没拿到确认的那个如实进 failed(不是silently当成挂上了)
    assert [f["component"] for f in result["topics_failed"]] == ["topic:热线"]
