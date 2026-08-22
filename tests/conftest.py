# pytest 会话级公共 fixture + **入口闸**。
#
# ══════════════════════════════════════════════════════════════════════════════
# 入口闸(2026-08-23 事故的结构性收口):**在任何 app 模块被 import 之前**,把通往
# 真实世界的那几个配置钉死,使「在哪棵树上跑 pytest」不再改变测试行为。
#
# 事故经过:全量门禁被跑在生产树(带 .env + 生产库 + 真 cookie),素脸用例调到真
# note_visibility.start_change → 写进生产 browser_jobs → inline 链真开 Camoufox
# 用真号 cookie 登录、滚创作中心,冻结窗口内烧掉约 4 次真会话(风控红线是 4 次/小时)。
# 更难看的是:那批用例此前一直"绿"——干净树里真调用打到不存在的库、异常被业务侧
# fail-safe 吞掉,于是走不进危险分支。**同一份测试,换棵树就从"绿"变成"放火"。**
#
# 为什么闸落在这里而不是各测试的 fixture 里:pydantic 的 Settings 在
# `app.core.config` **import 那一刻**就实例化并锁定字段值,`app.core.db` 的 engine
# 又在 import 时按它建好 —— 等到 fixture 跑,一切已经指向 .env 里的生产库了。
# conftest 顶层是 pytest 唯一保证"早于测试模块 import"的位置;os.environ 的优先级
# 高于 dotenv,所以在这里赋值就能盖过 .env,而不必去改任何一棵树上的文件。
#
# ⛔ **不提供逃生开关**:"偶尔想让测试打真库"不是合法需求 —— 真库探针走 scripts/,
#    不走 pytest。给一个开关,就等于把这道闸退回成"约定",而约定正是上次失守的东西。
# ══════════════════════════════════════════════════════════════════════════════

import os
import tempfile
from pathlib import Path

# 这棵树上有没有 .env(= 很可能是生产树/带真凭据的树)。只用于报头提示,不改变行为:
# 闸对所有树一视同仁,"干净树不闸"会让两种环境再次分叉。
_TREE_ROOT = Path(__file__).resolve().parents[1]
_TREE_HAS_DOTENV = (_TREE_ROOT / ".env").exists()

# 危险面全部改指到进程私有的临时位置(带 pid:并行跑也不互相踩)
_SANDBOX = Path(tempfile.gettempdir()) / f"nbdpsy-pytest-{os.getpid()}"
_NEUTRALIZED = {
    # ① 库:真件走 current_db_path() → db_module.engine.url,也就是这一行。
    #    事故里写进生产 browser_jobs 的就是它。
    "DATABASE_URL": f"sqlite+aiosqlite:///{_SANDBOX}/pytest.db",
    # ② 推送三键置空 = 告警链路关闭(ops_notify 见空即跳过发送),绝不发到老板微信
    "NBDPSY_WECHAT_NOTIFY_URL": "",
    "NBDPSY_WECHAT_NOTIFY_SOURCE": "",
    "NBDPSY_WECHAT_NOTIFY_SECRET": "",
    # ③ 事故台账改指沙箱:默认路径是 NBDpsy 那份**多线共写、只追加**的 events.jsonl,
    #    往里写一行就是往别人的台账里塞垃圾,而且删不掉
    "OPS_EVENTS_PATH": str(_SANDBOX / "events.jsonl"),
    # ④ role=api → spawn_inline 直接返回。这一条是"不开浏览器"的总闸:
    #    即便有任务被 enqueue,进程内也不会有人去执行它
    "NBDPSY_ROLE": "api",
}
_SANDBOX.mkdir(parents=True, exist_ok=True)
for _key, _value in _NEUTRALIZED.items():
    os.environ[_key] = _value


def pytest_report_header(config):
    """把中和结果打进 pytest 报头 —— 报头不受输出捕获影响,永远看得见。

    看不见的防线等于没有防线:上次失守时,没有任何一行输出提示"你正在生产树上跑"。
    """
    lines = [
        f"入口闸:DATABASE_URL / 推送三键 / OPS_EVENTS_PATH / NBDPSY_ROLE 已中和 → {_SANDBOX}",
        # 面包屑:role=api 下"需要 inline 执行"的用例死法是**轮询超时 + 误导性报错**
        # (真实标本:e2e 发布冒烟会报「cookie 已失效,先重新导出再跑」——把人支去查一个
        # 根本不存在的 cookie 问题)。把病因写在第一眼看得到的地方,省下一轮空排查。
        "  ↳ NBDPSY_ROLE 已钉 api:POST 后轮询不到终态的用例,先查是否需要显式声明 "
        'monkeypatch.setenv("NBDPSY_ROLE", "all"),而不是去查 cookie/网络',
    ]
    if _TREE_HAS_DOTENV:
        lines.append(
            "⚠️ 本树存在 .env(生产树?):其中的库地址、推送密钥、role 已被入口闸覆盖,"
            "测试行为与干净树一致"
        )
    return lines


def pytest_sessionfinish(session, exitstatus):
    """收工删掉沙箱(没人写过就只是个空目录),不在 /tmp 留驻。"""
    import shutil

    shutil.rmtree(_SANDBOX, ignore_errors=True)


# 关键背景:app.core.db 的 engine 在 import 时依 settings.DATABASE_URL 建好,
# 测试仅 monkeypatch 环境变量并不会重建它。因此这里提供独立的 `db` fixture,
# 为每个测试单建临时 sqlite async engine + sessionmaker,建表 → yield 会话 →
# 结束 drop/dispose 清理,彻底与生产库文件隔离(入口闸已把全局 engine 也指进沙箱,
# 两层互不替代:闸管"打不到生产",db fixture 管"用例之间互不串味")。

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


@pytest.fixture(scope="session", autouse=True)
def _debug_mode_for_tests():
    """全测试会话置 DEBUG=True,放行 create_app 的 SECRET_KEY 生产闸(N2)。

    单测用默认占位 SECRET_KEY;生产闸仅在 DEBUG=False 才强制非默认 key。DEBUG 在 app 内除该闸
    外无其它读取,置 True 无副作用。N2 的闸测试用函数级 monkeypatch 覆写 DEBUG=False 独立验证。
    """
    from app.core.config import settings

    original = settings.DEBUG
    settings.DEBUG = True
    yield
    settings.DEBUG = original


@pytest_asyncio.fixture
async def db(tmp_path):
    """每个测试独立的临时 sqlite AsyncSession,自动建表并在结束时清理。"""
    from app.core.db import Base

    url = f"sqlite+aiosqlite:///{tmp_path}/test.db"
    engine = create_async_engine(url, future=True)

    # 导入模型完成注册后建表(当前模型为空亦不报错,Task 0.4 起填充)
    import app.models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    session = session_factory()
    try:
        yield session
    finally:
        await session.close()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest_asyncio.fixture
async def db_factory(tmp_path):
    """隔离的 async_sessionmaker(会话工厂),供需要多会话的组件用(如发布调度器)。

    与 db fixture 同源(每测试独立临时 sqlite + 建表 + 结束清理),但暴露的是会话工厂
    而非单一会话——调度器/队列每次操作各开一个短事务会话,须共享同一底层引擎。
    """
    from app.core.db import Base

    url = f"sqlite+aiosqlite:///{tmp_path}/test.db"
    engine = create_async_engine(url, future=True)

    import app.models  # noqa: F401  触发模型注册到 Base.metadata

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    try:
        yield session_factory
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
