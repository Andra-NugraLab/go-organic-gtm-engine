"""Budget-capped HTTP REST client for Monid (https://api.monid.ai).

Provides deterministic, zero-CLI/zero-MCP access to Monid's discover/inspect/run
gateway with hard call & USD spend caps and Go/Organic PEC email filtering.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from go_organic_gtm.env import load_local_env
from go_organic_gtm.guardrails.deliverability import is_pec_email

MONID_BASE_URL = "https://api.monid.ai"
LINKEDIN_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,99}$")
PENDING_STATUSES = frozenset({"queued", "running", "pending", "in_progress", "accepted"})


class MonidBudgetExceeded(RuntimeError):
    """Raised before executing a Monid run that would breach call or USD caps."""


class MonidAPIError(RuntimeError):
    """Raised when the Monid REST API returns a non-2xx HTTP response."""


@dataclass
class MonidBudget:
    """Thread-safe deterministic call-count and USD spend guardrail for Monid runs."""

    max_calls: int = 10
    max_spend_usd: float = 0.05
    calls_used: int = 0
    spend_usd: float = 0.0
    _history: list[dict[str, Any]] = field(default_factory=list, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def check_before_run(self, estimated_cost_usd: float = 0.0) -> None:
        est = max(0.0, float(estimated_cost_usd))
        with self._lock:
            if self.calls_used + 1 > self.max_calls:
                raise MonidBudgetExceeded(
                    f"Monid call cap reached ({self.calls_used}/{self.max_calls})"
                )
            if self.spend_usd + est > self.max_spend_usd + 1e-9:
                raise MonidBudgetExceeded(
                    f"Monid USD spend cap would be exceeded "
                    f"(${self.spend_usd + est:.6f} > ${self.max_spend_usd:.6f})"
                )

    def record_run(
        self,
        provider: str,
        endpoint: str,
        actual_cost_usd: float,
    ) -> None:
        cost = max(0.0, float(actual_cost_usd))
        with self._lock:
            self.calls_used += 1
            self.spend_usd = round(self.spend_usd + cost, 8)
            self._history.append({
                "provider": provider,
                "endpoint": endpoint,
                "cost_usd": cost,
            })

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "calls_used": self.calls_used,
                "max_calls": self.max_calls,
                "spend_usd": round(self.spend_usd, 6),
                "max_spend_usd": self.max_spend_usd,
            }


def extract_linkedin_company_slug(urls: list[str] | str | None) -> str | None:
    """Extract a valid LinkedIn company slug from a URL, list, or JSON array string.

    Ignores personal `/in/` profiles and non-company paths.
    """
    if not urls:
        return None
    candidates: list[str]
    if isinstance(urls, str):
        raw = urls.strip()
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                candidates = [str(x) for x in parsed] if isinstance(parsed, list) else [raw]
            except Exception:
                candidates = [raw]
        else:
            candidates = [raw]
    else:
        candidates = [str(x) for x in urls if x]

    for item in candidates:
        u = item.strip()
        if not u:
            continue
        if "://" not in u:
            u = "https://" + u
        try:
            p = urlparse(u)
        except Exception:
            continue
        host = (p.hostname or "").lower()
        if not (host == "linkedin.com" or host.endswith(".linkedin.com")):
            continue
        parts = [seg for seg in (p.path or "").split("/") if seg]
        if len(parts) < 2 or parts[0].lower() != "company":
            continue
        slug = parts[1].strip()
        if LINKEDIN_SLUG_RE.match(slug):
            return slug
    return None


def strip_pec_emails(emails: list[str] | None) -> list[str]:
    """Filter out Italian PEC addresses and return deduplicated lowercase emails."""
    seen: set[str] = set()
    clean: list[str] = []
    for raw in emails or []:
        addr = str(raw or "").strip().lower()
        if not addr or "@" not in addr or is_pec_email(addr):
            continue
        if addr not in seen:
            seen.add(addr)
            clean.append(addr)
    return clean


def _extract_cost_usd(payload: dict[str, Any], fallback: float) -> float:
    for path in (
        ("cost", "value"),
        ("billing", "cost", "value"),
        ("usage", "costUsd"),
        ("usage", "cost", "value"),
        ("meta", "costUsd"),
    ):
        cur: Any = payload
        ok = True
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                ok = False
                break
        if ok and isinstance(cur, (int, float)):
            return max(0.0, float(cur))
    for flat_key in ("costUsd", "cost_usd", "priceUsd"):
        val = payload.get(flat_key)
        if isinstance(val, (int, float)):
            return max(0.0, float(val))
    return max(0.0, float(fallback))


class MonidClient:
    """Thin, budget-capped REST client for https://api.monid.ai."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = MONID_BASE_URL,
        budget: MonidBudget | None = None,
        timeout_s: float = 45.0,
        env_file: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if api_key is None:
            load_local_env(env_file=env_file, override=bool(env_file))
            api_key = os.environ.get("MONID_API_KEY", "").strip()
        if not api_key:
            raise ValueError("MONID_API_KEY is required (set in environment or .env).")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.budget = budget or MonidBudget()
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_s,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "MonidClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resp = self._client.request(method, path, json=json_body)
        if resp.status_code >= 400:
            raise MonidAPIError(f"Monid {method} {path} failed: HTTP {resp.status_code} {resp.text[:300]}")
        data = resp.json()
        return data if isinstance(data, dict) else {"data": data}

    def whoami(self) -> dict[str, Any]:
        return self._request("GET", "/v1/auth/whoami")

    def balance(self) -> dict[str, Any]:
        return self._request("GET", "/v1/wallet/balance")

    def balance_usd(self) -> float:
        data = self.balance()
        bal = data.get("balance")
        if isinstance(bal, dict) and isinstance(bal.get("value"), (int, float)):
            return float(bal["value"])
        if isinstance(bal, (int, float)):
            return float(bal)
        return 0.0

    def discover(self, query: str) -> dict[str, Any]:
        return self._request("POST", "/v1/discover", json_body={"query": query})

    def inspect(self, provider: str, endpoint: str) -> dict[str, Any]:
        return self._request("POST", "/v1/inspect", json_body={"provider": provider, "endpoint": endpoint})

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/runs/{run_id}")

    def run(
        self,
        provider: str,
        endpoint: str,
        *,
        body: dict[str, Any] | None = None,
        query_params: dict[str, Any] | None = None,
        path_params: dict[str, Any] | None = None,
        estimated_cost_usd: float = 0.0,
        poll_timeout_s: float = 60.0,
        poll_interval_s: float = 1.5,
    ) -> dict[str, Any]:
        self.budget.check_before_run(estimated_cost_usd=estimated_cost_usd)

        input_obj: dict[str, Any] = {}
        if body is not None:
            input_obj["body"] = body
        if query_params is not None:
            input_obj["queryParams"] = query_params
        if path_params is not None:
            input_obj["pathParams"] = path_params

        payload: dict[str, Any] = {
            "provider": provider,
            "endpoint": endpoint,
            "input": input_obj,
        }
        res = self._request("POST", "/v1/run", json_body=payload)

        run_id = res.get("runId") or res.get("id")
        status = str(res.get("status") or "").lower()
        deadline = time.monotonic() + max(1.0, float(poll_timeout_s))
        while run_id and status in PENDING_STATUSES and time.monotonic() < deadline:
            time.sleep(max(0.05, float(poll_interval_s)))
            res = self.get_run(str(run_id))
            status = str(res.get("status") or "").lower()

        actual_cost = _extract_cost_usd(res, fallback=estimated_cost_usd)
        self.budget.record_run(provider, endpoint, actual_cost)
        return res
