"""Synthetic unit tests for budget-capped Monid REST client."""

import json

import httpx
import pytest

from go_organic_gtm.enrich.monid_client import (
    MonidBudget,
    MonidBudgetExceeded,
    MonidClient,
    extract_linkedin_company_slug,
    strip_pec_emails,
)


def test_monid_budget_caps_calls_and_usd():
    b = MonidBudget(max_calls=2, max_spend_usd=0.01)
    b.check_before_run(0.004)
    b.record_run("litescrape", "/linkedin/company", 0.004)
    b.check_before_run(0.004)
    b.record_run("litescrape", "/linkedin/company", 0.004)

    with pytest.raises(MonidBudgetExceeded):
        b.check_before_run(0.0)

    b2 = MonidBudget(max_calls=10, max_spend_usd=0.005)
    with pytest.raises(MonidBudgetExceeded):
        b2.check_before_run(0.006)


def test_extract_linkedin_company_slug_parsing():
    assert extract_linkedin_company_slug("https://www.linkedin.com/company/termotest-srl/") == "termotest-srl"
    assert extract_linkedin_company_slug('["https://it.linkedin.com/company/alfa-impianti/about?trk=1"]') == "alfa-impianti"
    assert extract_linkedin_company_slug(["https://www.linkedin.com/in/mario-rossi"]) is None
    assert extract_linkedin_company_slug(["https://example.invalid/company/foo"]) is None
    assert extract_linkedin_company_slug(["https://www.linkedin.com/company/bad_slug!"]) is None
    assert extract_linkedin_company_slug(None) is None


def test_strip_pec_emails_guardrail():
    cleaned = strip_pec_emails([
        "Info@Termotest.Example.Invalid",
        "termotest@pec.it",
        "legal@legalmail.it",
        "info@termotest.example.invalid",
        "sales@termotest.example.invalid",
    ])
    assert cleaned == [
        "info@termotest.example.invalid",
        "sales@termotest.example.invalid",
    ]


def test_monid_client_sync_and_async_polling():
    poll_count = {"n": 0}
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/wallet/balance":
            return httpx.Response(200, json={"balance": {"value": 1.0, "currency": "USD"}})
        if request.url.path == "/v1/run":
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            if body["provider"] == "hunterio":
                return httpx.Response(200, json={
                    "status": "completed",
                    "cost": {"value": 0.0, "currency": "USD"},
                    "result": {"data": [{"domain": "termotest.example.invalid"}], "meta": {"results": 1}},
                })
            return httpx.Response(200, json={
                "runId": "run_test_123",
                "status": "running",
            })
        if request.url.path == "/v1/runs/run_test_123":
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return httpx.Response(200, json={"runId": "run_test_123", "status": "running"})
            return httpx.Response(200, json={
                "runId": "run_test_123",
                "status": "completed",
                "cost": {"value": 0.00015, "currency": "USD"},
                "result": {"name": "TermoTest S.r.l.", "employeeCount": 85},
            })
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    budget = MonidBudget(max_calls=5, max_spend_usd=0.02)
    with MonidClient(api_key="monid_test_dummy_key", budget=budget, transport=transport) as client:
        assert client.balance_usd() == 1.0

        res_sync = client.run(
            "hunterio",
            "/discover",
            body={"headquarters_location": {"include": [{"country": "IT"}]}, "limit": 1},
            estimated_cost_usd=0.0,
        )
        assert res_sync["status"] == "completed"
        assert seen_bodies[0]["input"] == {"body": {"headquarters_location": {"include": [{"country": "IT"}]}, "limit": 1}}

        res_async = client.run(
            "litescrape",
            "/linkedin/company",
            query_params={"company": "termotest-srl"},
            estimated_cost_usd=0.00015,
            poll_interval_s=0.05,
        )
        assert res_async["status"] == "completed"
        assert res_async["result"]["employeeCount"] == 85
        assert poll_count["n"] == 2
        assert budget.calls_used == 2
        assert budget.spend_usd == pytest.approx(0.00015)
