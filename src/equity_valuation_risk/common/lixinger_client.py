"""Standalone Lixinger OpenAPI HTTP client and token resolver.

Zero external repository dependencies.
"""

from __future__ import annotations

import configparser
import os
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

API_BASE = "https://open.lixinger.com/api"
USER_AGENT = (
    "Mozilla/5.0 (compatible; EquityValuationRisk/1.0; "
    "+https://github.com/yuping322/equity-valuation-risk)"
)


def _read_token_cfg(path: Path) -> str:
    if not path.exists() or not path.is_file():
        return ""
    txt = path.read_text(encoding="utf-8", errors="ignore").strip()
    if not txt:
        return ""
    if txt.startswith("["):
        cp = configparser.ConfigParser()
        try:
            cp.read_string(txt)
        except configparser.Error:
            return ""
        return cp.get("lixinger", "token", fallback="").strip()
    return txt.splitlines()[0].strip()


def resolve_lixinger_token(explicit_token: str | None = None) -> str:
    """Resolve Lixinger OpenAPI token in priority order:

    1. explicit_token argument
    2. LIXINGER_TOKEN environment variable
    3. token.cfg in cwd or any parent directory
    4. ~/.config/equity-valuation-risk/token.cfg
    """
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()

    env_token = os.getenv("LIXINGER_TOKEN", "").strip()
    if env_token:
        return env_token

    curr = Path.cwd().resolve()
    for p in [curr, *curr.parents]:
        t = _read_token_cfg(p / "token.cfg")
        if t:
            return t

    cfg_home = Path.home() / ".config" / "equity-valuation-risk" / "token.cfg"
    return _read_token_cfg(cfg_home)


def build_endpoint_url(endpoint: str) -> str:
    normalized = endpoint.strip().replace(".", "/").lstrip("/")
    return f"{API_BASE}/{normalized}"


def _create_retry_session(max_retries: int = 3) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=max_retries,
        backoff_factor=1.0,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def query_json(
    endpoint: str,
    params: dict[str, Any],
    *,
    token: str | None = None,
    timeout: float = 30.0,
    max_retries: int = 3,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """POST JSON payload to Lixinger OpenAPI and return parsed JSON dict.

    Does not mutate caller's ``params`` dictionary.
    """
    resolved_token = resolve_lixinger_token(token)
    if not resolved_token:
        raise RuntimeError(
            "LIXINGER_TOKEN is not configured (set env LIXINGER_TOKEN or create token.cfg)."
        )

    payload = dict(params)
    payload["token"] = resolved_token
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    url = build_endpoint_url(endpoint)

    owns_session = session is None
    sess = session if session is not None else _create_retry_session(max_retries=max_retries)
    try:
        resp = sess.post(url, json=payload, headers=headers, timeout=timeout)
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Lixinger API returned non-JSON body ({endpoint}): {exc}") from exc
        return data if isinstance(data, dict) else {"code": -1, "data": data}
    finally:
        if owns_session:
            sess.close()
