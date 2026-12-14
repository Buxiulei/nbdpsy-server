"""入口闸的牙:**在哪棵树上跑 pytest,不该改变测试行为**。

2026-08-23 事故的结构性收口(闸本体在 tests/conftest.py 顶层)。这一族用例钉的不是
某个功能,是「测试自己所处的环境」——它坏掉的时候没有任何用例会红,只会在某一天
换棵树跑的时候把真账号烧掉。
"""

import os

from app.core.config import Settings


def test_dangerous_settings_are_neutralized_in_the_process_env():
    """闸把危险面写进了 os.environ(pydantic 的 env 优先级高于 dotenv)。"""
    assert os.environ["NBDPSY_ROLE"] == "api"          # spawn_inline 直接返回=不开浏览器
    assert os.environ["NBDPSY_WECHAT_NOTIFY_SECRET"] == ""
    assert os.environ["NBDPSY_WECHAT_NOTIFY_URL"] == ""
    assert "nbdpsy-pytest-" in os.environ["DATABASE_URL"]
    assert "nbdpsy-pytest-" in os.environ["OPS_EVENTS_PATH"]


def test_entry_gate_beats_a_dotenv_full_of_production_values(tmp_path):
    """**核心的牙**:哪怕 .env 里写满生产值,``Settings`` 读到的仍是中和值。

    这正是事故那棵树的形态(带 .env + 生产库 + 真凭据)。构造一份"看起来就是生产"的
    dotenv 交给 Settings,断言它一个字都没能生效 —— 闸赢在 os.environ 优先级高于
    dotenv,所以不必去改任何一棵树上的文件,也就不存在"忘了改回来"这种后续事故。
    """
    fake_env = tmp_path / ".env"
    fake_env.write_text(
        "DATABASE_URL=sqlite+aiosqlite:///./data/nbdpsy.db\n"
        "NBDPSY_WECHAT_NOTIFY_URL=https://database.nbdpsy.com/api/internal/wechat-notify/v1/send\n"
        "NBDPSY_WECHAT_NOTIFY_SOURCE=xhs-server\n"
        "NBDPSY_WECHAT_NOTIFY_SECRET=looks-like-a-real-secret\n"
        "OPS_EVENTS_PATH=/home/roots/NBDpsy/docs/secretary/state/events.jsonl\n"
        "NBDPSY_ROLE=all\n",
        encoding="utf-8",
    )

    s = Settings(_env_file=str(fake_env))

    # 库:绝不是那份生产库
    assert "./data/nbdpsy.db" not in s.DATABASE_URL
    assert "nbdpsy-pytest-" in s.DATABASE_URL
    # 推送:三键空 = ops_notify 直接跳过发送,发不到任何人的微信
    assert s.NBDPSY_WECHAT_NOTIFY_URL == ""
    assert s.NBDPSY_WECHAT_NOTIFY_SOURCE == ""
    assert s.NBDPSY_WECHAT_NOTIFY_SECRET == ""
    # 台账:不是 NBDpsy 那份多线共写、只追加、删不掉的 events.jsonl
    assert "NBDpsy" not in s.OPS_EVENTS_PATH
    # role:api → 进程内不消费任务 → 不会有人去执行被 enqueue 的浏览器任务
    assert s.NBDPSY_ROLE == "api"


def test_inline_execution_is_off_so_nothing_opens_a_browser():
    """role=api 的**行为后果**:``spawn_inline`` 不消费任务。

    只断言 os.environ 的值不够 —— 那是手段;真正要保的是"没人会去执行它"这个结果,
    而它由 ``inline_execution_enabled()`` 一处判定,故直接钉这一处。
    """
    from app.services.browser_jobs_repo import inline_execution_enabled

    assert inline_execution_enabled() is False


def test_gate_applies_to_clean_trees_too():
    """闸对**所有**树一视同仁,不因为"这棵树没有 .env"就放行。

    "干净树不闸"会让两种环境再次分叉,而分叉正是上次事故的形状:同一份测试在一种树上
    绿、在另一种树上放火。判据只能有一个。
    """
    from app.core.config import settings

    assert "nbdpsy-pytest-" in settings.DATABASE_URL
    assert settings.NBDPSY_WECHAT_NOTIFY_SECRET == ""
