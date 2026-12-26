"""Zero-dependency Webhook notifier for EVR GitHub Actions & local workflows.

Supports DingTalk (``dingding`` with optional HMAC-SHA256 signing), Feishu
(``feishu`` with optional HMAC-SHA256 signing), WeCom (``wecom``), and
``generic_json``. Uses only the Python standard library and never leaks
webhook URLs or signing secrets into stdout/stderr.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json

from equity_valuation_risk.common.numerics import strict_json_dumps
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUPPORTED_WEBHOOK_TYPES = frozenset({"dingding", "feishu", "wecom", "generic_json"})

_SECRET_URL_RE = re.compile(
    r"https?://[^\s\"'<>]*(?:token|key|hook|bot|secret|sign|webhook|passwd|password|auth)[^\s\"'<>]*",
    flags=re.IGNORECASE,
)
_SECRET_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_KV_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])([\"']?(?:[A-Za-z0-9_.-]*[_.-])?"
    r"(?:access_token|api_key|webhook_url|webhook|secret|token|sign|passwd|password|authorization)"
    r"[\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s&,;}\]\)\"']+)"
)


def redact_secrets(text: str) -> str:
    """Mask webhook URLs, tokens, and signing secrets before logging or sending."""
    masked = _SECRET_URL_RE.sub("[REDACTED_URL]", str(text))
    masked = _SECRET_BEARER_RE.sub(r"\1 [REDACTED]", masked)
    masked = _SECRET_KV_RE.sub(r"\1[REDACTED]", masked)
    return masked


def _validate_webhook_url(webhook_url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(webhook_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Invalid webhook URL: must be a valid http(s) URL.")
    return parsed


def detect_webhook_type(webhook_url: str, explicit_type: str = "") -> str:
    """Resolve webhook protocol type from explicit hint or target hostname."""
    hint = str(explicit_type or "").strip().lower()
    if hint in {"dingtalk", "dingding"}:
        return "dingding"
    if hint in {"feishu", "lark"}:
        return "feishu"
    if hint in {"wecom", "wechat", "qywx"}:
        return "wecom"
    if hint in {"generic", "generic_json", "json"}:
        return "generic_json"
    if hint:
        raise ValueError(f"Unsupported webhook type: {explicit_type!r}")

    host = (urllib.parse.urlparse(str(webhook_url or "")).hostname or "").lower()
    if "dingtalk.com" in host:
        return "dingding"
    if "feishu.cn" in host or "larksuite.com" in host:
        return "feishu"
    if "weixin.qq.com" in host:
        return "wecom"
    return "generic_json"


def build_dingtalk_signed_url(
    webhook_url: str,
    secret: str = "",
    *,
    timestamp_ms: int | None = None,
) -> str:
    """Append DingTalk custom robot HMAC-SHA256 timestamp/sign params when secret is set."""
    _validate_webhook_url(webhook_url)
    if not secret:
        return webhook_url
    ts = str(int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms))
    string_to_sign = f"{ts}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={ts}&sign={sign}"


def build_feishu_sign(
    secret: str,
    *,
    timestamp_sec: int | None = None,
) -> tuple[str, str]:
    """Compute Feishu custom robot HMAC-SHA256 signature."""
    ts = str(int(time.time()) if timestamp_sec is None else int(timestamp_sec))
    key = f"{ts}\n{secret}".encode("utf-8")
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return ts, base64.b64encode(digest).decode("utf-8")


def build_webhook_payload(
    *,
    webhook_type: str,
    title: str,
    text: str,
    level: str = "info",
    secret: str = "",
    timestamp_sec: int | None = None,
) -> dict[str, Any]:
    """Construct protocol-specific JSON payload for DingTalk, Feishu, WeCom, or generic JSON."""
    wtype = detect_webhook_type("", explicit_type=webhook_type) if webhook_type else "generic_json"
    clean_title = redact_secrets(title).strip() or "EVR Notification"
    clean_text = redact_secrets(text).strip()

    if wtype == "dingding":
        return {
            "msgtype": "markdown",
            "markdown": {"title": clean_title, "text": clean_text or clean_title},
        }
    if wtype == "feishu":
        payload: dict[str, Any] = {
            "msg_type": "post",
            "content": {
                "post": {
                    "zh_cn": {
                        "title": clean_title,
                        "content": [[{"tag": "text", "text": clean_text or clean_title}]],
                    }
                }
            },
        }
        if secret:
            ts, sign = build_feishu_sign(secret, timestamp_sec=timestamp_sec)
            payload["timestamp"] = ts
            payload["sign"] = sign
        return payload
    if wtype == "wecom":
        return {
            "msgtype": "markdown",
            "markdown": {"content": f"### {clean_title}\n{clean_text}" if clean_text else f"### {clean_title}"},
        }
    return {
        "level": str(level or "info").lower(),
        "title": clean_title,
        "text": clean_text,
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }


def resolve_webhook_config(
    env: Mapping[str, str] | None = None,
    *,
    webhook_url: str = "",
    webhook_type: str = "",
    webhook_secret: str = "",
) -> tuple[str, str, str]:
    """Resolve ``(url, type, secret)`` from explicit args and EVR_* environment variables."""
    src = os.environ if env is None else env
    url = str(webhook_url or "").strip()
    wtype = str(webhook_type or "").strip()
    secret = str(webhook_secret or "").strip()

    if not url:
        if src.get("EVR_WEBHOOK_URL", "").strip():
            url = src["EVR_WEBHOOK_URL"].strip()
            wtype = wtype or src.get("EVR_WEBHOOK_TYPE", "").strip()
            secret = secret or src.get("EVR_WEBHOOK_SECRET", "").strip()
        elif src.get("EVR_DINGTALK_WEBHOOK", "").strip():
            url = src["EVR_DINGTALK_WEBHOOK"].strip()
            wtype = wtype or "dingding"
            secret = secret or src.get("EVR_DINGTALK_SECRET", "").strip()
        elif src.get("EVR_FEISHU_WEBHOOK", "").strip():
            url = src["EVR_FEISHU_WEBHOOK"].strip()
            wtype = wtype or "feishu"
            secret = secret or src.get("EVR_FEISHU_SECRET", "").strip()
        elif src.get("EVR_WECOM_WEBHOOK", "").strip():
            url = src["EVR_WECOM_WEBHOOK"].strip()
            wtype = wtype or "wecom"

    if not url:
        return "", "", ""
    return url, detect_webhook_type(url, wtype), secret


def format_report_notification(
    *,
    title: str,
    markdown_file: str | Path | None = None,
    json_file: str | Path | None = None,
    summary_text: str = "",
    run_url: str = "",
    max_chars: int = 3500,
) -> tuple[str, str]:
    """Compose a concise Chinese notification body from Markdown/JSON report outputs."""
    parts: list[str] = []
    if summary_text.strip():
        parts.append(summary_text.strip())

    if markdown_file:
        md_path = Path(markdown_file)
        if md_path.is_file():
            md_txt = md_path.read_text(encoding="utf-8", errors="replace").strip()
            if md_txt:
                parts.append(md_txt)
    elif json_file:
        js_path = Path(json_file)
        if js_path.is_file():
            try:
                data = json.loads(js_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    compact = {
                        k: v
                        for k, v in data.items()
                        if k in {
                            "as_of",
                            "symbol",
                            "name",
                            "stage",
                            "qa_verdict",
                            "new_entrants_count",
                            "warnings",
                            "summary",
                        }
                    }
                    parts.append(json.dumps(compact or data, ensure_ascii=False, indent=2, allow_nan=False))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

    if run_url.strip():
        parts.append(f"\n运行详情: {run_url.strip()}")

    body = redact_secrets("\n\n".join(parts).strip())
    limit = max(200, int(max_chars))
    suffix = "\n\n...(内容已截断，详见 Actions 报告)"
    if len(body) > limit:
        body = body[: max(0, limit - len(suffix))].rstrip() + suffix
    return redact_secrets(title).strip() or "EVR Notification", body


def send_webhook(
    *,
    webhook_url: str,
    webhook_type: str = "",
    secret: str = "",
    title: str,
    text: str,
    level: str = "info",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send a JSON webhook POST using stdlib urllib with strict timeout and redaction."""
    resolved_type = detect_webhook_type(webhook_url, webhook_type)
    target_url = (
        build_dingtalk_signed_url(webhook_url, secret)
        if resolved_type == "dingding"
        else webhook_url
    )
    _validate_webhook_url(target_url)
    payload = build_webhook_payload(
        webhook_type=resolved_type,
        title=title,
        text=text,
        level=level,
        secret=secret,
    )
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            resp_body = resp.read().decode("utf-8", errors="replace")[:500]
            return {
                "sent": 200 <= status_code < 300,
                "status_code": status_code,
                "webhook_type": resolved_type,
                "response": redact_secrets(resp_body),
            }
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError) as exc:
        return {
            "sent": False,
            "status_code": None,
            "webhook_type": resolved_type,
            "error": redact_secrets(str(exc)),
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="evr notify",
        description="Send DingTalk/Feishu/WeCom/generic JSON webhook notifications (no-op exit 0 if unset).",
    )
    parser.add_argument("--title", default="EVR Report", help="Notification title.")
    parser.add_argument("--markdown-file", default=None, help="Optional Markdown report path.")
    parser.add_argument("--json-file", default=None, help="Optional JSON summary path.")
    parser.add_argument("--text", default="", help="Optional summary text prefix.")
    parser.add_argument("--run-url", default="", help="Optional GitHub Actions run URL.")
    parser.add_argument("--level", choices=["info", "warn", "error"], default="info")
    parser.add_argument("--webhook-url", default="", help="Override webhook URL env var.")
    parser.add_argument("--webhook-type", default="", help="dingding / feishu / wecom / generic_json.")
    parser.add_argument("--webhook-secret", default="", help="Optional signing secret.")
    parser.add_argument("--max-chars", type=int, default=3500)
    parser.add_argument("--dry-run", action="store_true", help="Print payload without sending HTTP POST.")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if delivery fails.")
    ns = parser.parse_args(list(argv) if argv is not None else None)

    try:
        url, wtype, secret = resolve_webhook_config(
            webhook_url=ns.webhook_url,
            webhook_type=ns.webhook_type,
            webhook_secret=ns.webhook_secret,
        )
        title, body = format_report_notification(
            title=ns.title,
            markdown_file=ns.markdown_file,
            json_file=ns.json_file,
            summary_text=ns.text,
            run_url=ns.run_url or os.getenv("EVR_RUN_URL", ""),
            max_chars=ns.max_chars,
        )
        if not url and not ns.dry_run:
            print(strict_json_dumps({"sent": False, "skipped": True, "reason": "no_webhook_configured"}, indent=None))
            return 0

        if ns.dry_run:
            preview_type = wtype or "generic_json"
            payload = build_webhook_payload(
                webhook_type=preview_type,
                title=title,
                text=body,
                level=ns.level,
                secret=secret,
            )
            print(strict_json_dumps({"dry_run": True, "webhook_type": preview_type, "payload": payload}, ensure_ascii=False, indent=2))
            return 0

        result = send_webhook(
            webhook_url=url,
            webhook_type=wtype,
            secret=secret,
            title=title,
            text=body,
            level=ns.level,
        )
    except ValueError as exc:
        print(strict_json_dumps({"sent": False, "error": redact_secrets(str(exc))}, indent=None))
        return 1 if ns.strict else 0

    print(strict_json_dumps(result, ensure_ascii=False, indent=None))
    if ns.strict and not result.get("sent"):
        return 1
    return 0


__all__ = [
    "SUPPORTED_WEBHOOK_TYPES",
    "build_dingtalk_signed_url",
    "build_feishu_sign",
    "build_webhook_payload",
    "detect_webhook_type",
    "format_report_notification",
    "main",
    "redact_secrets",
    "resolve_webhook_config",
    "send_webhook",
]
