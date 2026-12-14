"""execute → _delete_sync → delete_notes_by_title 接线回归。

0.24.3(dda7f85)把 allow_ambiguous 接进 _delete_sync 时引用了不在作用域的
payload,NameError 让**全部删除**崩了三天,全量套件绿——因为既有测试只测
delete_notes_by_title(浏览器层),接线层零断言。与 0.24.6 审查发现 M6
(scheduler 透传零断言)同族:唯一透传点必须有一条端到端断言钉住。
"""

from unittest.mock import MagicMock, patch

import pytest

from app.services import note_delete as svc


@pytest.mark.unit
@pytest.mark.parametrize("allow", [True, False])
def test_delete_sync_threads_allow_ambiguous(allow):
    """_delete_sync 把 allow_ambiguous 原样传进 delete_notes_by_title。"""
    client = MagicMock()
    client.start.return_value = {"success": True}
    with patch.object(svc, "SyncClient", return_value=client), \
         patch.object(svc, "delete_notes_by_title",
                      return_value={"deleted": 1, "remaining": 0}) as dnbt:
        out = svc._delete_sync(1, [], "标题", 1, allow_ambiguous=allow)
    assert out == {"deleted": 1, "remaining": 0}
    assert dnbt.call_args.kwargs["allow_ambiguous"] is allow
    client.stop.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_execute_passes_payload_allow_ambiguous_to_sync():
    """execute 从 payload 取 allow_ambiguous 传给 _delete_sync——缺陷版在这里
    NameError(payload 不在 _delete_sync 作用域),本测试对缺陷版必红。"""
    captured = {}

    def fake_sync(account_id, cookies, title, count, allow_ambiguous=False):
        captured["allow_ambiguous"] = allow_ambiguous
        return {"deleted": 1, "remaining": 0}

    class _Lock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    with patch.object(svc, "load_account_cookies", return_value=[]), \
         patch.object(svc.account_locks, "get", return_value=_Lock()), \
         patch.object(svc, "browser_slot", return_value=_Lock()), \
         patch.object(svc, "_delete_sync", side_effect=fake_sync):
        out = await svc.execute(1, {"title": "标题", "count": 1,
                                    "allow_ambiguous": True})
    assert out == {"deleted": 1, "remaining": 0}, f"execute 报错: {out}"
    assert captured["allow_ambiguous"] is True
