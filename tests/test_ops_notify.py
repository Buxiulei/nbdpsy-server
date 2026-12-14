"""ops_notify:签名正确性 / 字段截断 / 异常吞噬 / 密钥不入日志 / events 追加。

这一层是**告警链路自己**,它的失败模式最阴:哨兵报了、以为报到人了,其实签名错被 401
挡回来,而错误又被吞掉 —— 于是"有哨兵"变成了比"没哨兵"更危险的错觉。故逐条钉死。
"""

import hashlib
import hmac
import json

import pytest

from app.services import ops_notify


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b"{}"):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.content = content

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _no_live_fire(tmp_path, monkeypatch):
    """本模块同样不许打到真实世界(2026-08-23 生产树门禁事故的同族防线)。

    - ``httpx.post`` 默认是个会炸的哨兵:忘了 patch 就红,而不是**真的把告警发到老板微信**
      (生产树里三键是真的,这条路是通的);要发的用例自己 monkeypatch 覆盖它;
    - 事故台账路径钉到 tmp:``append_event`` 的默认路径是 NBDpsy 那份**共享** events.jsonl,
      多线在写、只追加不可回滚,测试往里写一行就是往别人的台账里塞垃圾;
    - 三键默认置空(=推送关闭),要测发送的用例走 ``notify_configured`` 显式打开。
    """
    from app.core.config import settings

    def _boom(*_a, **_k):
        raise AssertionError(
            "测试触碰了真 httpx.post!要测发送请在用例里 monkeypatch 掉它。"
        )

    monkeypatch.setattr(ops_notify.httpx, "post", _boom)
    monkeypatch.setattr(settings, "OPS_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    for key in ("NBDPSY_WECHAT_NOTIFY_URL", "NBDPSY_WECHAT_NOTIFY_SOURCE",
                "NBDPSY_WECHAT_NOTIFY_SECRET"):
        monkeypatch.setattr(settings, key, "")


@pytest.fixture
def notify_configured(monkeypatch):
    """把三键配成固定测试值(⛔ 绝不读生产 .env 的真密钥)。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_URL", "https://example.invalid/send")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SOURCE", "xhs-test")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SECRET", "test-shared-secret")
    return settings


# ---------------- 签名 ----------------


def test_signature_matches_reference_algorithm(monkeypatch, notify_configured):
    """签名 = hex(HMAC_SHA256(secret, "{ts}\\n{raw_body}")),带 sha256= 前缀,签的是发出去的字节。

    自签自验是循环论证,所以这里**独立重算**一遍:拿拦到的 ts 与 body 原字节,用
    hmac 标准库重算,断言与请求头一致。任何"签完又重新序列化一次 body"的改动都会红。
    """
    captured = {}

    def fake_post(url, content=None, headers=None, timeout=None):
        captured.update(url=url, content=content, headers=headers)
        return _FakeResponse(200, {"ok": True, "delivered": 1, "failed": 0, "dedupe_hit": False})

    monkeypatch.setattr(ops_notify.httpx, "post", fake_post)

    res = ops_notify.notify("xhs.queue_stall", "xhs.queue_stall:1755800000", {"first": "队列疑似僵死"})

    assert res["ok"] is True and res["delivered"] == 1
    ts = captured["headers"]["X-Timestamp"]
    raw = captured["content"]
    expect = hmac.new(
        b"test-shared-secret", f"{ts}\n{raw.decode('utf-8')}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    assert captured["headers"]["X-Signature"] == "sha256=" + expect
    assert captured["headers"]["X-Source"] == "xhs-test"
    # body 契约:event_type / audience 标签 / dedupe_key / fields 四件套
    body = json.loads(raw.decode("utf-8"))
    assert body["event_type"] == "xhs.queue_stall"
    assert body["audience"] == ["tag:ops_alerts"]
    assert body["dedupe_key"] == "xhs.queue_stall:1755800000"


def test_notify_skips_when_not_configured(monkeypatch):
    """三键缺任一 → 不发请求、不报异常,返回 notify_not_configured(配置态不是故障)。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_URL", "https://example.invalid/send")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SOURCE", "xhs-test")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SECRET", "")

    def boom(*_a, **_k):  # 一旦真发请求即失败
        raise AssertionError("未配置时不该发请求")

    monkeypatch.setattr(ops_notify.httpx, "post", boom)

    res = ops_notify.notify("xhs.queue_stall", "k", {"first": "x"})
    assert res["ok"] is False and res["error"] == "notify_not_configured"


# ---------------- 字段长度 ----------------


def test_fields_truncated_to_template_caps(monkeypatch, notify_configured):
    """keyword 每格 20 字、remark 30 字:超长在**发出去之前**截断,不指望端点宽容。"""
    captured = {}
    monkeypatch.setattr(
        ops_notify.httpx, "post",
        lambda url, content=None, headers=None, timeout=None: (
            captured.update(content=content) or _FakeResponse(200, {"delivered": 1})
        ),
    )

    ops_notify.notify("t", "k", {"first": "一" * 50, "keyword1": "二" * 21, "remark": "三" * 80})

    fields = json.loads(captured["content"].decode("utf-8"))["fields"]
    assert len(fields["first"]) == 20 and fields["first"].endswith("…")
    assert len(fields["keyword1"]) == 20
    assert len(fields["remark"]) == 30
    # 未超限的原样不动(别把没病的字段也加上省略号)
    assert ops_notify.clamp("刚好", 20) == "刚好"


# ---------------- 异常吞噬 ----------------


def test_notify_swallows_transport_exception(monkeypatch, notify_configured):
    """网络异常只 warning、返回 ok=False,**绝不外抛** —— 告警挂了不许把主流程拖下水。"""

    def boom(*_a, **_k):
        raise ConnectionError("dns 挂了")

    monkeypatch.setattr(ops_notify.httpx, "post", boom)

    res = ops_notify.notify("t", "k", {"first": "x"})
    assert res["ok"] is False and "exception" in res["error"]


def test_dedupe_hit_is_not_counted_as_delivered(monkeypatch, notify_configured):
    """端点说 dedupe_hit → 未证实送达,不计成功(判据纪律:别把"没重复推"读成"推到了")。"""
    monkeypatch.setattr(
        ops_notify.httpx, "post",
        lambda *a, **k: _FakeResponse(200, {"delivered": 0, "dedupe_hit": True}),
    )
    res = ops_notify.notify("t", "k", {"first": "x"})
    assert res["ok"] is False and res["dedupe_hit"] is True


def test_secret_never_appears_in_logs(monkeypatch, notify_configured, caplog):
    """成功路径与失败路径的日志里都不许出现共享密钥(它只该进 HMAC)。"""
    import logging

    class _Propagate(logging.Handler):
        def emit(self, record):
            logging.getLogger("caplog-bridge").handle(record)

    handler_id = ops_notify.logger.add(
        lambda msg: caplog.records.append(
            logging.LogRecord("loguru", logging.WARNING, __file__, 0, str(msg), (), None)
        )
    )
    try:
        monkeypatch.setattr(
            ops_notify.httpx, "post",
            lambda *a, **k: _FakeResponse(401, {"error": "bad signature"}),
        )
        res = ops_notify.notify("t", "k", {"first": "x"})
        assert res["ok"] is False

        def boom(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(ops_notify.httpx, "post", boom)
        ops_notify.notify("t", "k", {"first": "x"})
    finally:
        ops_notify.logger.remove(handler_id)

    blob = "\n".join(r.getMessage() for r in caplog.records)
    assert "test-shared-secret" not in blob
    assert blob  # 确实抓到了日志(否则这条断言是空转的假绿)


# ---------------- events 追加 ----------------


def test_append_event_writes_single_valid_json_line(tmp_path):
    """events 行必须是**单行合法 JSON**,且带秘书状态层约定的必填键。"""
    target = tmp_path / "events.jsonl"
    ok = ops_notify.append_event(
        "队列疑似僵死:20 单 queued 零认领", evidence=["job-abc"], next_="查 worker 是否活着",
        path=str(target),
    )
    assert ok is True
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    for key in ("ts", "actor", "type", "subject", "status"):
        assert key in row
    assert row["actor"] == "xhs-server-sentinel"
    assert row["type"] == "incident"
    assert isinstance(row["evidence"], list)


def test_append_event_is_append_only(tmp_path):
    """第二次写不许覆盖第一次(多条线共写一个文件,整份重写会静默吃掉别人的行)。"""
    target = tmp_path / "events.jsonl"
    target.write_text('{"ts":"x","actor":"别人","type":"progress","subject":"在写","status":"doing"}\n',
                      encoding="utf-8")
    ops_notify.append_event("哨兵的事故", path=str(target))
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["actor"] == "别人"


def test_append_event_swallows_unwritable_path(tmp_path):
    """路径写不进去(跨仓目录不存在/无权限)只返回 False,不抛。"""
    assert ops_notify.append_event("x", path=str(tmp_path / "无此目录" / "events.jsonl")) is False


def test_raise_alert_writes_event_before_push_and_records_push_failure(tmp_path, monkeypatch,
                                                                      notify_configured):
    """双写次序:事故行先落地;推送失败再补一条"告警没送到"的事故行。"""
    target = tmp_path / "events.jsonl"
    monkeypatch.setattr(ops_notify.httpx, "post", lambda *a, **k: _FakeResponse(500, {}))

    res = ops_notify.raise_alert(
        "xhs.queue_stall", "xhs.queue_stall:1", {"first": "队列疑似僵死"},
        subject="队列疑似僵死", evidence=["job-abc"], events_path=str(target),
    )

    assert res["ok"] is False
    rows = [json.loads(x) for x in target.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert rows[0]["subject"] == "队列疑似僵死"
    assert "告警推送未送达" in rows[1]["subject"]


def test_raise_alert_no_extra_event_when_delivered(tmp_path, monkeypatch, notify_configured):
    """推送成功就只留一条事故行(别把成功也写成两行,台账会被自己刷脏)。"""
    target = tmp_path / "events.jsonl"
    monkeypatch.setattr(ops_notify.httpx, "post", lambda *a, **k: _FakeResponse(200, {"delivered": 2}))

    res = ops_notify.raise_alert("t", "k", {"first": "x"}, subject="事故", events_path=str(target))

    assert res["ok"] is True
    assert len(target.read_text(encoding="utf-8").splitlines()) == 1


def test_not_configured_does_not_write_a_fake_failed_event(tmp_path, monkeypatch):
    """推送**没配**不是故障:只留事故那一行,不补写「告警推送未送达」。

    三键出厂即空(开发/测试环境本就不该外发)。给配置态也补一条 failed,等于每出一次
    真事故就往共享台账多写一行假事故,还指人去查一个刻意留空的配置——台账从此不再是
    可信的事故计数。
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SECRET", "")
    target = tmp_path / "events.jsonl"

    res = ops_notify.raise_alert("t", "k", {"first": "x"}, subject="事故", events_path=str(target))

    assert res["error"] == "notify_not_configured"
    rows = target.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    assert json.loads(rows[0])["subject"] == "事故"


def test_real_push_failure_still_writes_the_failed_event(tmp_path, monkeypatch, notify_configured):
    """配了但发不出去 = 真故障,那一行必须照写(别把上面那条修成一刀切的沉默)。"""
    target = tmp_path / "events.jsonl"
    monkeypatch.setattr(ops_notify.httpx, "post", lambda *a, **k: _FakeResponse(502, {}))

    ops_notify.raise_alert("t", "k", {"first": "x"}, subject="事故", events_path=str(target))

    rows = target.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2
    assert "告警推送未送达" in json.loads(rows[1])["subject"]


# ---------------- 槽契约(可见面只有 keyword1/keyword2)----------------


def test_compose_fields_leaves_time_slot_empty():
    """keyword3 恒空串:端点见空自填北京时间,自己拼只多一种拼错的方式。"""
    f = ops_notify.compose_fields(keyword1="a", keyword2="b")
    assert set(f) == set(ops_notify.FIELD_KEYS)
    assert f["keyword3"] == ""
    # 两个可见格没有默认值(写告警时必须先想清楚这两格说什么)
    with pytest.raises(TypeError):
        ops_notify.compose_fields(first="只写了看不见的那格")


def test_notify_repairs_and_shouts_when_a_path_bypasses_composer(monkeypatch,
                                                                 notify_configured, caplog):
    """绕开 composer 的 fields 在发送前被就地修补,并按 ERROR 大声记。

    两种修:①可见格空着(=把人叫来了什么都没说);②keyword3 非空(那一格是 time6,
    端点会拿它当时间解析,存量调用方塞文案已经害端点加过一层兜底)。
    **修本身就是 bug 的证据**,所以日志必须刺眼。
    """
    captured = []
    sink = ops_notify.logger.add(lambda m: captured.append(str(m)), level="ERROR")
    got = {}
    monkeypatch.setattr(
        ops_notify.httpx, "post",
        lambda url, content=None, headers=None, timeout=None: (
            got.update(body=json.loads(content.decode("utf-8")))
            or _FakeResponse(200, {"delivered": 1})
        ),
    )
    try:
        ops_notify.notify("t", "k", {"first": "x", "keyword3": "链路验收"})
    finally:
        ops_notify.logger.remove(sink)

    fields = got["body"]["fields"]
    assert set(fields) == set(ops_notify.FIELD_KEYS)
    assert fields["keyword3"] == ""
    assert fields["keyword1"] and fields["keyword2"]      # 可见格被填上了刺眼的占位
    assert any("绕开了 compose_fields" in line for line in captured)


def test_extra_keys_are_dropped_before_send(monkeypatch, notify_configured):
    """多给的键一律丢掉:端点严格反序列化,多一个也可能 400。"""
    got = {}
    monkeypatch.setattr(
        ops_notify.httpx, "post",
        lambda url, content=None, headers=None, timeout=None: (
            got.update(body=json.loads(content.decode("utf-8")))
            or _FakeResponse(200, {"delivered": 1})
        ),
    )
    ops_notify.notify("t", "k", dict(
        ops_notify.compose_fields(keyword1="a", keyword2="b"), extra="x"))

    assert set(got["body"]["fields"]) == set(ops_notify.FIELD_KEYS)
