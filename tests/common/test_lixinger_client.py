"""Unit tests for standalone Lixinger OpenAPI client."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.common.lixinger_client import (
    build_endpoint_url,
    query_json,
    resolve_lixinger_token,
)


def test_build_endpoint_url_handles_slashes_and_dots() -> None:
    assert build_endpoint_url("cn/company") == "https://open.lixinger.com/api/cn/company"
    assert build_endpoint_url("/cn/company") == "https://open.lixinger.com/api/cn/company"
    assert build_endpoint_url("cn.company.fs.non_financial") == (
        "https://open.lixinger.com/api/cn/company/fs/non_financial"
    )


def test_resolve_token_priority(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LIXINGER_TOKEN", raising=False)

    assert resolve_lixinger_token() == ""

    # plain text token.cfg
    (tmp_path / "token.cfg").write_text("cfg-token-1\n", encoding="utf-8")
    assert resolve_lixinger_token() == "cfg-token-1"

    # INI token.cfg
    (tmp_path / "token.cfg").write_text("[lixinger]\ntoken = ini-token-2\n", encoding="utf-8")
    assert resolve_lixinger_token() == "ini-token-2"

    # env overrides cfg
    monkeypatch.setenv("LIXINGER_TOKEN", "env-token-3")
    assert resolve_lixinger_token() == "env-token-3"

    # explicit overrides env
    assert resolve_lixinger_token("explicit-token-4") == "explicit-token-4"


def test_query_json_requires_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LIXINGER_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="LIXINGER_TOKEN"):
        query_json("cn/company", {"stockCodes": ["600519"]})


def test_query_json_posts_without_mutating_params() -> None:
    captured: dict[str, Any] = {}

    class _FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"code": 1, "data": [{"stockCode": "600519"}]}

    class _FakeSession:
        def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _FakeResponse:
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            captured["timeout"] = timeout
            return _FakeResponse()

    params = {"stockCodes": ["600519"]}
    resp = query_json("cn.company", params, token="tok-123", session=_FakeSession())  # type: ignore[arg-type]
    assert resp == {"code": 1, "data": [{"stockCode": "600519"}]}
    assert "token" not in params
    assert captured["url"] == "https://open.lixinger.com/api/cn/company"
    assert captured["json"]["token"] == "tok-123"
    assert captured["json"]["stockCodes"] == ["600519"]
