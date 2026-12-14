"""AI 用量台账:挂账点(成功/失败两分支)+ 游标端点增量语义 + usage 缺失落 NULL。

覆盖 T5 的三条硬约束(设计 §3.2):
- **成功与失败都入账**——只挂成功分支会让 success/error 成死列,失败调用在监控页消失;
- **usage 缺失落 NULL 不落 0**——0 会被消费方读成"免费",NULL 才是"未记录";
- **记账绝不炸主流程**——生图已付费,不能因写台账失败把成品弄丢。

全程零上游调用(client 注入假对象)、零生产库(隔离 tmp sqlite)。
"""

import base64

import pytest
from sqlalchemy import select

import app.core.db as db_module
from app.core.config import settings
from app.imagegen import openai_image
from app.imagegen.openai_image import OpenAIImageProvider
from app.models.ai_usage_log import AiUsageLog
from app.services import ai_usage
from tests.rest_helpers import ADMIN_KEY, bearer, make_operator, rest_client


class _FakeUsage:
    """仿官方 usage(分项为带属性的对象,与 SDK 一致)。"""

    class _Details:
        image_tokens = 1024
        text_tokens = 431
        cached_tokens = 0

    input_tokens = 1455
    output_tokens = 1600
    total_tokens = 3055
    input_tokens_details = _Details()


class _FakeImageData:
    def __init__(self, b64: str):
        self.b64_json = b64


class _FakeResponse:
    def __init__(self, payload: str, usage=None):
        self.data = [_FakeImageData(base64.b64encode(payload.encode()).decode())]
        self.usage = usage


class _FakeImages:
    def __init__(self, handler):
        self._handler = handler

    async def generate(self, **kwargs):
        return await self._handler(kwargs["prompt"])

    async def edit(self, **kwargs):
        return await self._handler(kwargs["prompt"])


class _FakeClient:
    def __init__(self, handler):
        self.images = _FakeImages(handler)


@pytest.fixture
def isolated_db(db_factory, monkeypatch):
    """把模块级 async_session 指到隔离 tmp 库(record_image_call 内部走它)。"""
    monkeypatch.setattr(db_module, "async_session", db_factory)
    return db_factory


def _provider(tmp_path, handler, job_id=None) -> OpenAIImageProvider:
    p = OpenAIImageProvider(str(tmp_path / "out"), job_id=job_id)
    p._client = _FakeClient(handler)
    return p


async def _rows(factory) -> list[AiUsageLog]:
    async with factory() as s:
        return list(
            (await s.execute(select(AiUsageLog).order_by(AiUsageLog.id))).scalars().all()
        )


# ---------------- ① 挂账点:成功分支 ----------------


async def test_success_call_records_usage_row(tmp_path, isolated_db, monkeypatch):
    """一次成功生图落一行:success=True、usage 分项齐、张数 1、质量取当次请求值。"""
    monkeypatch.setattr(settings, "OPENAI_IMAGE_QUALITY", "high")

    async def handler(prompt: str):
        return _FakeResponse(prompt, usage=_FakeUsage())

    p = _provider(tmp_path, handler, job_id="sess-abc")
    result = await p.generate("画一页", aspect_ratio="3:4")
    assert result.success, result.error

    rows = await _rows(isolated_db)
    assert len(rows) == 1
    row = rows[0]
    assert (row.kind, row.request_kind, row.model) == (
        "image", "generate", settings.OPENAI_IMAGE_MODEL)
    assert row.success is True and row.error is None
    assert row.image_count == 1
    assert (row.image_size, row.image_quality) == ("1024x1536", "high")
    assert row.job_id == "sess-abc"
    assert (row.input_tokens, row.output_tokens) == (1455, 1600)
    assert (row.image_input_tokens, row.text_input_tokens, row.cached_input_tokens) == (
        1024, 431, 0)


def _capture(fn, sink):
    """包一层记录调用 kwargs 的壳(验证请求与记账同源)。"""

    async def _wrapped(**kwargs):
        sink.update(kwargs)
        return await fn(**kwargs)

    return _wrapped


async def test_quality_taken_from_actual_request_not_later_config(
    tmp_path, isolated_db, monkeypatch
):
    """质量档记的是**当次请求实际传上去的值**,配置事后被改也不影响已记的账。"""
    monkeypatch.setattr(settings, "OPENAI_IMAGE_QUALITY", "low")
    sent = {}

    async def handler(prompt: str):
        return _FakeResponse(prompt, usage=_FakeUsage())

    p = _provider(tmp_path, handler)
    p._client.images.generate = _capture(p._client.images.generate, sent)
    await p.generate("画一页")
    monkeypatch.setattr(settings, "OPENAI_IMAGE_QUALITY", "high")  # 事后改配置

    rows = await _rows(isolated_db)
    assert sent["quality"] == "low"          # 真正发出去的
    assert rows[0].image_quality == "low"    # 账上记的,与发出去的一致


# ---------------- ② 挂账点:失败分支 ----------------


async def test_failed_call_records_error_row(tmp_path, isolated_db):
    """上游失败同样入账:success=False、error 有原因、张数 0、usage 全 NULL。"""

    async def handler(prompt: str):
        raise RuntimeError(f"400 invalid size; prompt={prompt}; api_key=synthetic-secret")

    p = _provider(tmp_path, handler)
    result = await p.generate("画一页")
    assert not result.success

    rows = await _rows(isolated_db)
    assert len(rows) == 1
    row = rows[0]
    assert row.success is False
    assert row.error == "upstream_error"
    assert row.image_count == 0
    assert row.input_tokens is None and row.output_tokens is None


async def test_moderation_block_also_records_error_row(tmp_path, isolated_db):
    """内容审查拦截(不重试的业务失败)一样有行,不静默消失。"""

    async def handler(prompt: str):
        raise RuntimeError("Your request was rejected as a result of our safety system")

    p = _provider(tmp_path, handler)
    await p.generate("敏感内容")

    rows = await _rows(isolated_db)
    assert len(rows) == 1 and rows[0].success is False
    assert rows[0].error == "moderation_blocked"


async def test_retries_record_once(tmp_path, isolated_db, monkeypatch):
    """先限流再超时，最终成功仅记一行，保留实际请求次数和横版尺寸。"""
    monkeypatch.setattr(openai_image, "_RATE_LIMIT_BACKOFF_BASE", 0)
    monkeypatch.setattr(openai_image, "_TIMEOUT_BACKOFF_BASE", 0)
    monkeypatch.setattr(settings, "OPENAI_IMAGE_TIMEOUT_RETRIES", 1)
    failures = iter([RuntimeError("429 Too many requests"), TimeoutError()])

    async def handler(prompt: str):
        exc = next(failures, None)
        if exc is not None:
            raise exc
        return _FakeResponse(prompt, usage=_FakeUsage())

    result = await _provider(tmp_path, handler).generate("横版", aspect_ratio="16:9")
    assert result.success and result.metadata["upstream_attempts"] == 3
    row, = await _rows(isolated_db)
    assert row.success and row.image_size == "1536x1024"


async def test_edit_timeout_records_once(tmp_path, isolated_db, monkeypatch):
    """锚点图成功，后续 edit 超时耗尽时只记最终失败。"""
    monkeypatch.setattr(openai_image, "_TIMEOUT_BACKOFF_BASE", 0)
    monkeypatch.setattr(settings, "OPENAI_IMAGE_TIMEOUT_RETRIES", 1)

    async def handler(prompt: str):
        if prompt == "edit":
            raise TimeoutError()
        return _FakeResponse(prompt)

    results = await _provider(tmp_path, handler).generate_batch(["anchor", "edit"])
    assert [r.metadata["upstream_attempts"] for r in results] == [1, 2]
    anchor, edit = await _rows(isolated_db)
    assert anchor.success and not edit.success
    assert edit.request_kind == "edit" and edit.error == "timeout"


# ---------------- ③ usage 缺失 → NULL 而非 0 ----------------


async def test_missing_usage_falls_back_to_null_not_zero(tmp_path, isolated_db):
    """上游不返 usage(中转常见)时 token 列一律 NULL——0 会被读成'免费'。"""

    async def handler(prompt: str):
        return _FakeResponse(prompt, usage=None)  # 上游未返回 usage

    p = _provider(tmp_path, handler)
    result = await p.generate("画一页")
    assert result.success  # 缺 usage 绝不影响生图本身

    row = (await _rows(isolated_db))[0]
    assert row.success is True and row.image_count == 1
    for field in ("input_tokens", "output_tokens", "image_input_tokens",
                  "text_input_tokens", "cached_input_tokens"):
        assert getattr(row, field) is None, f"{field} 应为 NULL(未记录),不得落 0"


# ---------------- ④ 覆盖全部生图入口(批量的每一页) ----------------


async def test_batch_records_one_row_per_page(tmp_path, isolated_db, monkeypatch):
    """内部锚点批量:P1 走 generate、其余走 edit,**每页各一行**,失败页也在。"""
    monkeypatch.setattr(settings, "OPENAI_IMAGE_CONCURRENCY", 3)

    async def handler(prompt: str):
        if prompt == "page-2":
            raise RuntimeError("upstream boom")
        return _FakeResponse(prompt, usage=_FakeUsage())

    p = _provider(tmp_path, handler, job_id="sess-batch")
    results = await p.generate_batch([f"page-{i}" for i in range(4)])
    assert len(results) == 4 and not results[2].success

    rows = await _rows(isolated_db)
    assert len(rows) == 4, "4 页应有 4 行(含失败页)"
    assert [r.request_kind for r in rows].count("generate") == 1
    assert [r.request_kind for r in rows].count("edit") == 3
    assert sum(1 for r in rows if not r.success) == 1
    assert all(r.job_id == "sess-batch" for r in rows)


async def test_op_images_execute_propagates_session_id_to_ledger(
    tmp_path, isolated_db, monkeypatch
):
    """走 op_images.execute 这条真实入口:每页各一行,job_id 即对外轮询的 session_id。"""
    from app.services import op_images

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(op_images, "dewatermark", _fake_dewatermark)
    real_cls = op_images.OpenAIImageProvider

    async def handler(prompt: str):
        return _FakeResponse(prompt, usage=_FakeUsage())

    def _factory(save_dir, job_id=None):
        p = real_cls(save_dir, job_id=job_id)
        p._client = _FakeClient(handler)
        return p

    monkeypatch.setattr(op_images, "OpenAIImageProvider", _factory)
    result = await op_images.execute(
        {"prompts": ["p1", "p2"], "anchor_url": None, "session_id": "sess-e2e",
         "aspect_ratio": "16:9"})
    assert result["attempts"] == [1, 1]
    assert all(result["orig_urls"]) and not any(result["urls"])

    rows = await _rows(isolated_db)
    assert len(rows) == 2
    assert all(r.job_id == "sess-e2e" and r.image_size == "1536x1024" for r in rows)


async def _fake_dewatermark(path: str):
    """去水印替身:本用例只关心记账,不起无头浏览器。"""
    return None


async def test_start_images_job_puts_session_id_into_payload(monkeypatch):
    """建任务时 session_id 必须进 payload——否则 execute 拿不到,台账关联断链。"""
    from app.services import browser_jobs_repo, op_images

    captured = {}

    def _fake_enqueue(kind, payload, account_id=None, job_id=None):
        captured.update(payload)
        return job_id

    monkeypatch.setattr(
        browser_jobs_repo, "enqueue_from_request", _fake_enqueue)
    monkeypatch.setattr(
        browser_jobs_repo, "spawn_inline", lambda job_id, call: None)

    _job_id, session_id = op_images.start_images_job(["p1"], None, aspect_ratio="16:9")
    assert captured["aspect_ratio"] == "16:9"
    assert captured["session_id"] == session_id


# ---------------- ⑤ 记账绝不炸主流程 ----------------


async def test_ledger_failure_never_breaks_generation(tmp_path, isolated_db, monkeypatch):
    """写台账炸了(库挂/表缺)也只吞掉打日志——图已经付过钱,不能因此丢成品。"""

    def _boom():
        raise RuntimeError("db is gone")

    monkeypatch.setattr(ai_usage, "get_session", _boom)

    async def handler(prompt: str):
        return _FakeResponse(prompt, usage=_FakeUsage())

    p = _provider(tmp_path, handler)
    result = await p.generate("画一页")
    assert result.success, "记账失败不得把已成功的生图弄失败"
    assert await _rows(isolated_db) == []


# ---------------- ⑥ 游标端点 ----------------


async def _seed(factory, n: int, *, success=True) -> None:
    async with factory() as s:
        for i in range(n):
            s.add(AiUsageLog(
                kind="image", model="gpt-image-2", request_kind="edit",
                image_count=1 if success else 0, success=success,
                image_size="1024x1536", image_quality="medium",
                input_tokens=100 + i, output_tokens=200 + i,
                error=None if success else "boom",
            ))
        await s.commit()


async def test_ai_usage_endpoint_requires_apikey(tmp_path, monkeypatch):
    async with rest_client(tmp_path, monkeypatch) as client:
        r = await client.get("/api/admin/ai-usage")
        assert r.status_code == 401


async def test_ai_usage_endpoint_rejects_operator(tmp_path, monkeypatch):
    async with rest_client(tmp_path, monkeypatch) as client:
        op_key = "ai-usage-op-key"
        await make_operator(op_key)
        r = await client.get("/api/admin/ai-usage", headers=bearer(op_key))
        assert r.status_code == 403


async def test_ai_usage_endpoint_cursor_is_incremental(tmp_path, monkeypatch):
    """翻页两遍:第一遍拿到全部,带 next_after_id 再拉第二遍 0 新增(幂等游标)。"""
    async with rest_client(tmp_path, monkeypatch) as client:
        await _seed(db_module.async_session, 3)

        r1 = await client.get("/api/admin/ai-usage", headers=bearer(ADMIN_KEY))
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["count"] == 3
        ids = [row["id"] for row in body1["rows"]]
        assert ids == sorted(ids), "必须按 id 升序"
        assert body1["next_after_id"] == ids[-1]

        r2 = await client.get(
            f"/api/admin/ai-usage?after_id={body1['next_after_id']}",
            headers=bearer(ADMIN_KEY))
        body2 = r2.json()
        assert body2["count"] == 0 and body2["rows"] == []
        assert body2["next_after_id"] == body1["next_after_id"], "无新行时游标原样回传"

        # 再来 2 行 → 只吐增量
        await _seed(db_module.async_session, 2, success=False)
        r3 = await client.get(
            f"/api/admin/ai-usage?after_id={body1['next_after_id']}",
            headers=bearer(ADMIN_KEY))
        body3 = r3.json()
        assert body3["count"] == 2
        assert all(row["success"] is False and row["error"] == "boom"
                   for row in body3["rows"])


async def test_ai_usage_endpoint_limit_and_row_shape(tmp_path, monkeypatch):
    """limit 生效;行字段齐全,created_at 带 +00:00 显式 UTC 偏移。"""
    async with rest_client(tmp_path, monkeypatch) as client:
        await _seed(db_module.async_session, 5)
        r = await client.get("/api/admin/ai-usage?limit=2", headers=bearer(ADMIN_KEY))
        body = r.json()
        assert body["count"] == 2
        row = body["rows"][0]
        for key in ("id", "created_at", "kind", "model", "request_kind",
                    "input_tokens", "output_tokens", "image_input_tokens",
                    "text_input_tokens", "cached_input_tokens", "image_count",
                    "image_size", "image_quality", "success", "job_id", "error"):
            assert key in row, f"行缺字段 {key}"
        assert row["created_at"].endswith("+00:00")
        assert row["success"] is True

        r_bad = await client.get(
            "/api/admin/ai-usage?limit=0", headers=bearer(ADMIN_KEY))
        assert r_bad.status_code == 422
