"""Tests for zero-dependency Webhook notifier (`evr notify`)."""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.common.notify_webhook import (
    build_dingtalk_signed_url,
    build_feishu_sign,
    build_webhook_payload,
    detect_webhook_type,
    format_report_notification,
    main as notify_main,
    redact_secrets,
    resolve_webhook_config,
    send_webhook,
)


def test_detect_and_resolve_webhook_config() -> None:
    assert detect_webhook_type("https://oapi.dingtalk.com/robot/send?access_token=abc") == "dingding"
    assert detect_webhook_type("https://open.feishu.cn/open-apis/bot/v2/hook/xyz") == "feishu"
    assert detect_webhook_type("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=123") == "wecom"
    assert detect_webhook_type("https://example.com/hook") == "generic_json"
    assert detect_webhook_type("https://example.com/hook", "lark") == "feishu"

    url, wtype, sec = resolve_webhook_config(
        {
            "EVR_FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "EVR_FEISHU_SECRET": "s3cr3t",
        }
    )
    assert url.endswith("/abc") and wtype == "feishu" and sec == "s3cr3t"

    # Empty config returns empty tuple
    assert resolve_webhook_config({}) == ("", "", "")


def test_signing_and_payload_builders() -> None:
    signed = build_dingtalk_signed_url(
        "https://oapi.dingtalk.com/robot/send?access_token=tok",
        secret="SECtest",
        timestamp_ms=1700000000000,
    )
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(signed).query)
    assert qs["timestamp"] == ["1700000000000"]
    assert qs["sign"][0]

    ts, fsign = build_feishu_sign("SECfeishu", timestamp_sec=1700000000)
    assert ts == "1700000000" and len(fsign) > 10

    feishu_p = build_webhook_payload(
        webhook_type="feishu",
        title="周度初筛",
        text="新增 3 只标的",
        secret="SECfeishu",
        timestamp_sec=1700000000,
    )
    assert feishu_p["msg_type"] == "post"
    assert feishu_p["timestamp"] == "1700000000"
    assert feishu_p["sign"] == fsign

    ding_p = build_webhook_payload(webhook_type="dingding", title="T", text="B")
    assert ding_p["msgtype"] == "markdown"

    wecom_p = build_webhook_payload(webhook_type="wecom", title="T", text="B")
    assert wecom_p["markdown"]["content"].startswith("### T")


def test_redact_secrets_and_truncation(tmp_path: Path) -> None:
    raw = "POST https://oapi.dingtalk.com/robot/send?access_token=SUPERSECRET token=abc123"
    red = redact_secrets(raw)
    assert "SUPERSECRET" not in red
    assert "abc123" not in red

    md = tmp_path / "r.md"
    md.write_text("# 标题\n" + "内容" * 500, encoding="utf-8")
    title, body = format_report_notification(
        title="EVR 报告",
        markdown_file=md,
        run_url="https://github.com/yuping322/equity-valuation-risk/actions/runs/1",
        max_chars=300,
    )
    assert title == "EVR 报告"
    assert len(body) <= 300
    assert "截断" in body


def test_notify_cli_no_op_when_unset_and_mocked_send(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in (
        "EVR_WEBHOOK_URL",
        "EVR_WEBHOOK_TYPE",
        "EVR_WEBHOOK_SECRET",
        "EVR_DINGTALK_WEBHOOK",
        "EVR_DINGTALK_SECRET",
        "EVR_FEISHU_WEBHOOK",
        "EVR_FEISHU_SECRET",
        "EVR_WECOM_WEBHOOK",
    ):
        monkeypatch.delenv(key, raising=False)

    rc = notify_main(["--title", "Test", "--text", "Hello"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["skipped"] is True

    # Mock urlopen for send_webhook
    captured: dict[str, Any] = {}

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return b'{"errcode":0,"errmsg":"ok"}'

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: Any, timeout: float = 0.0) -> _FakeResp:
        captured["url"] = req.full_url
        captured["timeout"] = timeout
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    res = send_webhook(
        webhook_url="https://oapi.dingtalk.com/robot/send?access_token=dummy",
        title="周报",
        text="完成",
        timeout=10.0,
    )
    assert res["sent"] is True
    assert captured["timeout"] == 10.0
    assert captured["body"]["msgtype"] == "markdown"


def test_notify_cli_isolates_invalid_webhook_url_unless_strict(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("EVR_WEBHOOK_URL", "not-a-valid-url")
    rc_soft = notify_main(["--title", "T", "--text", "B"])
    assert rc_soft == 0
    payload_soft = json.loads(capsys.readouterr().out)
    assert payload_soft["sent"] is False
    assert "error" in payload_soft

    rc_strict = notify_main(["--title", "T", "--text", "B", "--strict"])
    assert rc_strict == 1
    payload_strict = json.loads(capsys.readouterr().out)
    assert payload_strict["sent"] is False

