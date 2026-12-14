"""复用隔离的详情页和回执夹具，复现移动、重绘及选择性补量。"""

from unittest.mock import Mock

import pytest

from app.browser import matrix_interact as mi
from tests import test_matrix_interact_realdom as dom
from tests.test_matrix_interact_realdom import browser, run  # noqa: F401


def _with_script(monkeypatch, script):
    script = "const likeButton = document.querySelector('.engage-bar .like-wrapper');" + script
    monkeypatch.setattr(dom, "HTML", dom.HTML.replace("</script>", script + "</script>"))


def test_hover_uses_the_settled_icon_center(run, monkeypatch):
    _with_script(monkeypatch, """
        likeButton.addEventListener('mouseenter', () => {
            likeButton.style.transform = 'translateX(18px)';
        }, {once: true});
    """)
    assert run(collect="collected")() == (("done", "skipped"), [["like", True, True]])


@pytest.mark.parametrize("change", [
    "likeButton.replaceWith(likeButton.cloneNode(true))",
    "likeButton.style.visibility='hidden'",
    "likeButton.querySelector('use').setAttribute('href', '#liked')",
])
def test_hover_lost_original_button_does_not_click(run, monkeypatch, change):
    _with_script(monkeypatch, "likeButton.addEventListener('mouseenter', () => {" + change + "});")
    assert run(collect="collected")() == (("error", "skipped"), [])


@pytest.mark.parametrize("change", [
    "likeButton.replaceWith(likeButton.cloneNode(true))",
    """likeButton.style.visibility='hidden';
       setTimeout(() => { likeButton.style.visibility='visible'; }, 250)""",
])
def test_success_with_transient_animation_or_replaced_button(run, monkeypatch, change):
    _with_script(monkeypatch, "window.addEventListener('click', () => {" + change + "});")
    assert run(collect="collected")() == (("done", "skipped"), [["like", True, True]])


def test_redraw_on_another_note_never_confirms_the_click(run, monkeypatch):
    _with_script(monkeypatch, """
        window.addEventListener('click', () => {
            history.replaceState({}, '', '/explore/other');
            likeButton.replaceWith(likeButton.cloneNode(true));
        });
    """)
    assert run(collect="collected")() == (("error", "error"), [["like", True, True]])


@pytest.mark.parametrize("done,remaining", [(("like",), ["收藏"]), (("collect",), ["点赞"]),
                                             (("like", "collect"), [])])
def test_completed_actions_do_not_enter_the_icon_step(monkeypatch, done, remaining):
    step = Mock(return_value={"status": "done"})
    monkeypatch.setattr(mi, "_icon_action", step)
    monkeypatch.setattr(mi, "_open_note_by_title", lambda *args: "/explore/n1")
    monkeypatch.setattr(mi, "_browse_note", lambda human: None)
    result = mi.interact_with_note(Mock(), 1, "author", "标题", completed_actions=done)
    assert [call.args[2] for call in step.call_args_list] == remaining
    for key in done:
        assert result["actions"][key] == {"status": "skipped", "reason": "历史已确认"}
    assert "error" not in result


@pytest.mark.parametrize("like,collect,expected", [
    ("liked", "collected", ("skipped", "skipped")),
    ("like_b", "collected", ("error", "skipped")),
    ("liked", "collect", ("skipped", "error")),
    ("unknown", "collect", ("error", "error")),
])
def test_verify_only_never_clicks(run, monkeypatch, like, collect, expected):
    from functools import partial

    monkeypatch.setattr(mi, "interact_with_note",
                        partial(mi.interact_with_note, verify_only_actions=("like", "collect")))
    assert run(like=like, collect=collect)() == (expected, [])


@pytest.mark.parametrize("read_only,other", [("like", "collect"), ("collect", "like")])
def test_only_the_unconfirmed_missing_action_can_click(run, monkeypatch, read_only, other):
    from functools import partial

    monkeypatch.setattr(mi, "interact_with_note",
                        partial(mi.interact_with_note, verify_only_actions=(read_only,)))
    statuses, clicks = run()()
    assert dict(zip(("like", "collect"), statuses)) == {read_only: "error", other: "done"}
    assert clicks == [[other, True, True]]
