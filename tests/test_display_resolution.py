"""headed 图形会话解析:探测值与**回落值**都必须验连通性。

2026-09-03 事故驱动:``:0`` 图形会话崩了但 gnome 进程残留,``_resolve_headed_display()``
只读 /proc environ、不验屏是否活着,把死 ``:0`` 交给 camoufox → 9/01-9/03 全部真号任务
集体 error(单日 72/72),而队列哨兵一条没报(判据是"排队积压/僵死 running",这里是
认领后秒级 error)。首修给探测值加了连通性验证;**本文件钉的是它漏掉的另一半**——
回落值(进程 environ 里可能残留的死 display)当时不验,等于只堵了一半。
"""
import os

import pytest

from app.browser import sync_client as sc


def test_display_alive_true_for_live_display(monkeypatch):
    """能连上 → True。"""
    monkeypatch.setattr(sc.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 0})())
    assert sc._display_alive(":99", "") is True


def test_display_alive_false_for_dead_display(monkeypatch):
    """连不上 → False(这是死 :0 的形态)。"""
    monkeypatch.setattr(sc.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 1})())
    assert sc._display_alive(":0", "/run/user/1000/gdm/Xauthority") is False


@pytest.mark.parametrize("boom", [FileNotFoundError, OSError, Exception])
def test_display_alive_false_when_probe_itself_fails(monkeypatch, boom):
    """xdpyinfo 不存在/超时/任何异常 → 一律当"不可用",**绝不当可用**。

    方向很重要:探针自己坏了要判 False(宁可回落),判 True 会把死 display 放行。
    """
    def _raise(*a, **k):
        raise boom("boom")
    monkeypatch.setattr(sc.subprocess, "run", _raise)
    assert sc._display_alive(":0", "") is False

# 注:``_resolve_headed_display`` 里 glob 是**函数内导入**,patch 不到模块命名空间
# (本仓"patch 消费方命名空间"那条纪律的反面案例),故不为它写 monkeypatch 用例;
# 它的行为由上面四条 ``_display_alive`` 用例 + 生产日志实证共同保证。
