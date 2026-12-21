"""Synthetic unit tests for Monid LinkedIn headcount & people enrichment."""

import json

import httpx

from go_organic_gtm.db import init_db, upsert_companies, upsert_decision_makers, upsert_linkedin_company_profiles
from go_organic_gtm.enrich.linkedin_enrich import (
    normalize_linkedin_person_url,
    run_company_headcount_batch,
    run_people_linkedin_batch,
)
from go_organic_gtm.enrich.monid_client import MonidBudget, MonidClient


def test_normalize_linkedin_person_url():
    assert normalize_linkedin_person_url("linkedin.com/in/mario-rossi") == "https://www.linkedin.com/in/mario-rossi"
    assert normalize_linkedin_person_url("https://www.linkedin.com/in/giulia-bianchi") == "https://www.linkedin.com/in/giulia-bianchi"
    assert normalize_linkedin_person_url("") == ""


def test_company_headcount_and_people_enrichment_mocked(tmp_path):
    bal = {"value": 1.0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/wallet/balance":
            return httpx.Response(200, json={"balance": {"value": bal["value"], "currency": "USD"}})
        if request.url.path == "/v1/run":
            body = json.loads(request.content.decode("utf-8"))
            if body["provider"] == "litescrape":
                slug = body["input"]["queryParams"]["company"]
                if slug == "missing-slug":
                    return httpx.Response(404, json={"status": "COMPLETED", "output": None})
                bal["value"] = round(bal["value"] - 0.00015, 6)
                return httpx.Response(200, json={
                    "status": "COMPLETED",
                    "cost": {"value": 0.00015, "currency": "USD"},
                    "output": {
                        "name": "TermoTest SpA",
                        "employee_count": 145,
                        "company_size": "51-200 employees",
                        "followers": 4200,
                        "industry": "Machinery Manufacturing",
                        "headquarters": "Milano, Lombardia",
                        "founded": 1985,
                        "url": "https://www.linkedin.com/company/termotest-spa",
                    },
                })
            if body["provider"] == "outbound.dev":
                bal["value"] = round(bal["value"] - 0.002, 6)
                return httpx.Response(200, json={
                    "status": "COMPLETED",
                    "cost": {"value": 0.002, "currency": "USD"},
                    "output": {
                        "status": "found",
                        "data": [
                            {
                                "full_name": "Mario Rossi",
                                "job_title": "Chief Executive Officer",
                                "linkedin_url": "linkedin.com/in/mario-rossi-demo",
                                "location_name": "Milan, Italy",
                            }
                        ],
                    },
                })
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    db_path = tmp_path / "li_test.db"
    conn = init_db(db_path)
    upsert_companies(conn, [{
        "piva": "01234560157",
        "company_name": "TERMOTEST SPA",
        "website_url": "https://termotest.example.invalid",
        "domain": "termotest.example.invalid",
        "website_resolution_status": "PIVA_VERIFIED",
        "source": "monid_hunter_discover_v1",
    }])

    with MonidClient(api_key="monid_test", budget=MonidBudget(max_calls=5, max_spend_usd=0.05), transport=transport) as client:
        recs, s1 = run_company_headcount_batch(
            client,
            [
                {"piva": "01234560157", "company_name": "TERMOTEST SPA", "domain": "termotest.example.invalid", "slug": "termotest-spa"},
                {"piva": "01234560157", "company_name": "MISSING", "domain": "missing.example.invalid", "slug": "missing-slug"},
            ],
            workers=2,
        )
        assert s1["hits"] == 1
        assert s1["not_found_404"] == 1
        assert s1["emp_100_plus"] == 1
        assert upsert_linkedin_company_profiles(conn, recs) == 1

        dms, s2 = run_people_linkedin_batch(
            client,
            [{"piva": "01234560157", "company_name": "TERMOTEST SPA", "domain": "termotest.example.invalid", "linkedin_url": "https://www.linkedin.com/company/termotest-spa"}],
            workers=1,
            pacing_delay_s=0.0,
        )
        assert s2["companies_with_hits"] == 1
        assert len(dms) == 1
        assert dms[0]["source_type"] == "MONID_OUTBOUND_LINKEDIN"
        assert dms[0]["source_url"] == "https://www.linkedin.com/in/mario-rossi-demo"
        assert upsert_decision_makers(conn, dms) == 1

    conn.close()


def test_people_linkedin_multi_persona_both_and_growth_filters():
    seen_filters: list[dict] = []
    bal = {"value": 1.0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/wallet/balance":
            return httpx.Response(200, json={"balance": {"value": bal["value"], "currency": "USD"}})
        if request.url.path == "/v1/run":
            body = json.loads(request.content.decode("utf-8"))
            filt = body["input"]["body"]["filters"]
            seen_filters.append(filt)
            bal["value"] = round(bal["value"] - 0.002, 6)
            if "job_title_role" in filt:
                person = {
                    "full_name": "Elena Conti",
                    "job_title": "Marketing Manager",
                    "linkedin_url": "linkedin.com/in/elena-conti-demo",
                    "location_name": "Milan, Italy",
                }
            else:
                person = {
                    "full_name": "Marco Verdi",
                    "job_title": "Chief Executive Officer",
                    "linkedin_url": "linkedin.com/in/marco-verdi-demo",
                    "location_name": "Milan, Italy",
                }
            return httpx.Response(200, json={
                "status": "COMPLETED",
                "providerResponse": {"httpStatus": 200},
                "cost": {"value": 0.002, "currency": "USD"},
                "output": {"status": "found", "data": [person]},
            })
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    target = [{"piva": "01234560157", "company_name": "TERMOTEST SPA", "domain": "termotest.example.invalid", "linkedin_url": "https://www.linkedin.com/company/termotest-spa"}]

    with MonidClient(api_key="monid_test", budget=MonidBudget(max_calls=5, max_spend_usd=0.10), transport=transport) as client:
        g_checked: list[str] = []
        g_dms, gs = run_people_linkedin_batch(
            client, target, workers=1, per_company_limit=2, pacing_delay_s=0.0, persona="growth", out_checked_pivas=g_checked
        )
        assert gs["persona"] == "growth"
        assert g_checked == ["01234560157"]
        assert len(g_dms) == 1
        assert g_dms[0]["source_type"] == "MONID_OUTBOUND_GROWTH"
        assert g_dms[0]["role_priority"] >= 78
        assert seen_filters[0]["job_title_role"] == ["marketing", "sales", "partnerships"]

        b_checked: list[str] = []
        b_dms, bs = run_people_linkedin_batch(
            client, target, workers=1, per_company_limit=2, pacing_delay_s=0.0, persona="both", out_checked_pivas=b_checked
        )
        assert bs["persona"] == "both"
        assert bs["companies_with_hits"] == 1
        assert b_checked == ["01234560157"]
        assert {d["source_type"] for d in b_dms} == {"MONID_OUTBOUND_LINKEDIN", "MONID_OUTBOUND_GROWTH"}
