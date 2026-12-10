from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from unittest.mock import Mock

import pytest

from app.services import email_adapter, webhook_adapter


class _FakeClientFactory:
    def __init__(self, post_fn):
        self.post_fn = post_fn
        self.created = 0
        self.closed = 0

    def __call__(self, *, timeout=None):
        self.created += 1
        factory = self

        class _Client:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                factory.closed += 1

            def post(self, url, **kwargs):
                return factory.post_fn(url, timeout=timeout, **kwargs)

        return _Client()


def test_custom_webhook_posts_stable_signed_json(monkeypatch):
    captured = {}

    class Response:
        status_code = 204
        text = ""

    def fake_post(url, *, content, headers, timeout):
        captured.update(url=url, content=content, headers=headers, timeout=timeout)
        return Response()

    monkeypatch.setattr("httpx.Client", _FakeClientFactory(fake_post))
    monkeypatch.setattr(webhook_adapter.time, "time", lambda: 1_700_000_000)

    assert webhook_adapter.send_custom(
        "https://example.com/tickflow",
        "价格预警",
        "600000.SH 触发",
        "monitor_alert",
        {"symbol": "600000.SH"},
        "shared-secret",
    )
    payload = json.loads(captured["content"])
    assert payload == {
        "event": "monitor_alert",
        "timestamp": 1_700_000_000,
        "title": "价格预警",
        "body": "600000.SH 触发",
        "data": {"symbol": "600000.SH"},
    }
    expected = hmac.new(b"shared-secret", captured["content"], hashlib.sha256).hexdigest()
    assert captured["headers"]["X-TickFlow-Signature"] == f"sha256={expected}"
    assert captured["headers"]["X-TickFlow-Timestamp"] == "1700000000"


def test_custom_webhook_rejects_non_http_urls(monkeypatch):
    monkeypatch.setattr(
        "httpx.Client",
        _FakeClientFactory(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError)),
    )
    assert not webhook_adapter.send_custom("file:///tmp/hook", "title", "body", "test")


def test_email_adapter_uses_starttls_login_and_multiple_recipients(monkeypatch):
    instances = []

    class FakeSmtp:
        def __init__(self, host, port, timeout):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.calls = []
            instances.append(self)

        def ehlo(self):
            self.calls.append(("ehlo",))

        def starttls(self, *, context=None):
            assert context is not None
            self.calls.append(("starttls",))

        def login(self, username, password):
            self.calls.append(("login", username, password))

        def send_message(self, message):
            self.calls.append(("send", message))

        def quit(self):
            self.calls.append(("quit",))

        def close(self):
            self.calls.append(("close",))

    monkeypatch.setattr(email_adapter.smtplib, "SMTP", FakeSmtp)
    config = {
        "host": "smtp.example.com",
        "port": 587,
        "security": "starttls",
        "username": "bot@example.com",
        "from_address": "bot@example.com",
        "to_addresses": ["one@example.com", "two@example.com"],
    }

    assert email_adapter.send_email(config, "smtp-password", "监控告警", "正文")
    smtp = instances[0]
    assert smtp.calls[:4] == [
        ("ehlo",),
        ("starttls",),
        ("ehlo",),
        ("login", "bot@example.com", "smtp-password"),
    ]
    message = next(call[1] for call in smtp.calls if call[0] == "send")
    assert message["To"] == "one@example.com, two@example.com"
    assert message["Subject"] == "监控告警"
    assert smtp.calls[-1] == ("quit",)


@pytest.mark.parametrize("options,attempts,backoff", [
    ({"max_attempts": 1}, 1, []),  # 设置页试发
    ({}, 3, [1, 2]),               # 后台通知的默认重试
])
def test_feishu_failure_reports_attempts_and_observes_backoff(monkeypatch, caplog, options, attempts, backoff):
    post = Mock(side_effect=ConnectionError("unreachable"))
    factory = _FakeClientFactory(post)
    waits = []
    monkeypatch.setattr("httpx.Client", factory)
    monkeypatch.setattr(webhook_adapter.time, "sleep", waits.append)

    ok = webhook_adapter.send_feishu("https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                                     "标题", "正文", **options)
    assert not ok
    assert post.call_count == attempts
    assert factory.created == 1
    assert factory.closed == 1
    assert waits == backoff
    assert any(r.name == webhook_adapter.__name__ and r.levelno >= logging.WARNING
               and re.search(rf"(?<!\d){attempts}(?!\d)", r.getMessage()) for r in caplog.records)


def test_wecom_retries_transient_5xx_reusing_client_and_stops_on_business_error(monkeypatch):
    class _Resp:
        def __init__(self, status_code, body=None, text=""):
            self.status_code = status_code
            self._body = body
            self.text = text

        def json(self):
            return self._body

    responses = iter([
        _Resp(502, text="bad gateway"),
        _Resp(200, {"errcode": 0, "errmsg": "ok"}),
    ])
    waits = []
    factory = _FakeClientFactory(lambda *a, **k: next(responses))
    monkeypatch.setattr("httpx.Client", factory)
    monkeypatch.setattr(webhook_adapter.time, "sleep", waits.append)

    assert webhook_adapter.send_wecom(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=valid-test-key",
        "标题",
        "正文",
    )
    assert factory.created == 1
    assert factory.closed == 1
    assert waits == [1]

    # 业务错误不重试
    biz_calls = []
    monkeypatch.setattr(
        "httpx.Client",
        _FakeClientFactory(lambda *a, **k: (biz_calls.append(1), _Resp(200, {"errcode": 93000}))[1]),
    )
    waits.clear()
    assert not webhook_adapter.send_wecom(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=valid-test-key",
        "标题",
        "正文",
    )
    assert len(biz_calls) == 1
    assert waits == []


@pytest.mark.parametrize("url,expected", [
    ("https://open.feishu.cn/open-apis/bot/v2/hook/abc-123", True),
    ("https://open.feishu.cn/open-apis/bot/v2/hook/", False),
    ("https://open.feishu.cn/open-apis/bot/v2/hook/a/b", False),
    ("https://open.feishu.cn/open-apis/bot/v2/hook/..", False),
    ("http://open.feishu.cn/open-apis/bot/v2/hook/abc", False),
    ("https://open.feishu.cn.evil.com/open-apis/bot/v2/hook/abc", False),
    ("https://open.feishu.cn:8443/open-apis/bot/v2/hook/abc", False),
    ("https://user@open.feishu.cn/open-apis/bot/v2/hook/abc", False),
])
def test_is_valid_feishu_url_strict(url, expected):
    assert webhook_adapter.is_valid_feishu_url(url) is expected


@pytest.mark.parametrize("url,expected", [
    ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc-123", True),
    ("12345678-1234-1234-1234-1234567890ab", True),
    ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send.evil.com?key=abc", False),
    ("https://qyapi.weixin.qq.com.evil.com/cgi-bin/webhook/send?key=abc", False),
    ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send", False),
    ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=", False),
    ("http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc", False),
    ("https://user@qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc", False),
    ("https://qyapi.weixin.qq.com:8443/cgi-bin/webhook/send?key=abc", False),
    ("https://evil.com/hook", False),
    ("short-key", False),
])
def test_is_valid_wecom_url_strict(url, expected):
    assert webhook_adapter.is_valid_wecom_url(url) is expected
    if "://" in url and not expected:
        assert webhook_adapter.is_valid_wecom_url(webhook_adapter.normalize_wecom_url(url)) is False
