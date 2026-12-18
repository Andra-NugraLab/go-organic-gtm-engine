"""Synthetic unit tests for free Monid Hunter Discover Italian S2/S3 seeder."""

import json

import httpx

from go_organic_gtm.enrich.monid_client import MonidBudget, MonidClient
from go_organic_gtm.ingest.hunter_seed import (
    discover_net_new_domains,
    is_valid_italian_piva,
    piva_office_to_region,
)


def test_italian_piva_checksum_and_office_validation():
    # Valid synthetic P.IVAs (office 015 = Milano, 058 = Roma, 001 = Torino)
    assert is_valid_italian_piva("01234560157") is True
    assert is_valid_italian_piva("11111110588") is True
    assert is_valid_italian_piva("00000010017") is True
    # Invalid check digit
    assert is_valid_italian_piva("01234560153") is False
    # Invalid office code (950 not in 001..111 or special set)
    assert is_valid_italian_piva("01234569500") is False
    # All-zero prefix or wrong length
    assert is_valid_italian_piva("00000000158") is False
    assert is_valid_italian_piva("12345") is False
    assert is_valid_italian_piva("0123456015A") is False


def test_piva_office_to_region():
    assert piva_office_to_region("01234560157") == ("MI", "Lombardia")
    assert piva_office_to_region("11111110588") == ("RM", "Lazio")
    assert piva_office_to_region("00000010017") == ("TO", "Piemonte")
    assert piva_office_to_region("invalid") == ("", "")


def test_discover_net_new_domains_filters_existing_and_directories():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["provider"] == "hunterio"
        assert body["endpoint"] == "/discover"
        return httpx.Response(200, json={
            "status": "COMPLETED",
            "cost": {"value": 0.0, "currency": "USD"},
            "output": {
                "data": [
                    {"domain": "existing-firm.example.invalid", "organization": "Existing Srl"},
                    {"domain": "reportaziende.it", "organization": "Directory Noise"},
                    {"domain": "new-machinery.example.invalid", "organization": "New Machinery SpA"},
                    {"domain": "new-wholesale.example.invalid", "organization": "New Wholesale Srl"},
                ],
                "meta": {"results": 4},
            },
        })

    transport = httpx.MockTransport(handler)
    budget = MonidBudget(max_calls=10, max_spend_usd=0.01)
    with MonidClient(api_key="monid_test_key", budget=budget, transport=transport) as client:
        cands, stats = discover_net_new_domains(
            client,
            existing_domains={"existing-firm.example.invalid"},
            target_domains=2,
        )

    assert [c["domain"] for c in cands] == [
        "new-machinery.example.invalid",
        "new-wholesale.example.invalid",
    ]
    assert cands[0]["sector_cluster"] == "S3_Machinery_Spec"
    assert cands[0]["headcount_tag"] == "HUNTER_51_1000"
    assert cands[0]["estimated_min_eur"] == 10_000_000
    assert stats["total_candidates"] == 2
