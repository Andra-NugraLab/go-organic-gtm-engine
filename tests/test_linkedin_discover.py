"""Unit tests for Serper LinkedIn company URL discovery (Batch E3)."""

import json

from go_organic_gtm.db import init_db, upsert_companies, upsert_site_signals
from go_organic_gtm.enrich.linkedin_discover import (
    build_linkedin_query,
    load_checkpoint,
    merge_linkedin_urls_into_db,
    pick_verified_linkedin_url,
    save_checkpoint,
)


def test_build_linkedin_query_short_and_normal():
    assert 'site:linkedin.com/company "TERMO NORD" Lombardia' == build_linkedin_query(
        "TERMO NORD S.R.L.", "termonord.it", "Lombardia"
    )
    assert 'site:linkedin.com/company "AB" "abimpianti" Italia' == build_linkedin_query(
        "AB S.R.L.", "abimpianti.it", "Lazio"
    )


def test_pick_verified_linkedin_url_precision_rules():
    # 1. Domain/SLD match accepted + /about stripped
    res_sld = pick_verified_linkedin_url(
        [
            {
                "link": "https://it.linkedin.com/company/termo-nord-spa/about",
                "title": "Termo Nord S.p.A. | LinkedIn",
                "snippet": "Visita il sito termonord.it",
            }
        ],
        company_name="TERMO NORD S.R.L.",
        domain="termonord.it",
        region="Lombardia",
    )
    assert res_sld == ("https://www.linkedin.com/company/termo-nord-spa", "termo-nord-spa", "DOMAIN_IN_SNIPPET")

    # 2. Distinctive name + Italian context accepted
    res_name = pick_verified_linkedin_url(
        [
            {
                "link": "https://www.linkedin.com/company/brambilla-meccanica",
                "title": "Brambilla Meccanica S.r.l. | LinkedIn",
                "snippet": "Azienda leader a Bergamo, Lombardia.",
            }
        ],
        company_name="BRAMBILLA MECCANICA S.R.L.",
        domain="bm-group.it",
        region="Lombardia",
        province_name="Bergamo",
    )
    assert res_name is not None
    assert res_name[0] == "https://www.linkedin.com/company/brambilla-meccanica"
    assert res_name[2] == "NAME_SINGLE_IT_MATCH"

    # 3. Foreign homonym rejected (no Italian context, different SLD)
    res_foreign = pick_verified_linkedin_url(
        [
            {
                "link": "https://www.linkedin.com/company/brambilla-meccanica-us",
                "title": "Brambilla Meccanica | LinkedIn",
                "snippet": "Industrial engineering firm headquartered in Austin, TX.",
            }
        ],
        company_name="BRAMBILLA MECCANICA S.R.L.",
        domain="bm-group.it",
        region="Lombardia",
    )
    assert res_foreign is None

    # 4. Blocked generic slug rejected
    res_blocked = pick_verified_linkedin_url(
        [
            {
                "link": "https://www.linkedin.com/company/linkedin/jobs",
                "title": "Alpha Tech | LinkedIn",
                "snippet": "alphatech.it Italia",
            }
        ],
        company_name="ALPHA TECH S.R.L.",
        domain="alphatech.it",
        region="Veneto",
    )
    assert res_blocked is None

    # 5. Cross-company slug collision rejected
    res_collision = pick_verified_linkedin_url(
        [
            {
                "link": "https://it.linkedin.com/company/alfa-impianti",
                "title": "Alfa Impianti S.r.l. | LinkedIn",
                "snippet": "alfaimpianti.it",
            }
        ],
        company_name="ALFA IMPIANTI S.R.L.",
        domain="alfaimpianti.it",
        region="Lazio",
        claimed_slugs={"alfa-impianti"},
    )
    assert res_collision is None


def test_merge_linkedin_urls_and_checkpoint(tmp_path):
    db_path = tmp_path / "discover.db"
    conn = init_db(db_path)
    upsert_companies(conn, [
        {
            "piva": "00000000001",
            "company_name": "ALPHA S.R.L.",
            "website_url": "https://alpha.example.invalid",
            "domain": "alpha.example.invalid",
            "website_resolution_status": "PIVA_VERIFIED",
            "source": "anac_soa_v2",
        },
        {
            "piva": "00000000002",
            "company_name": "BETA S.R.L.",
            "website_url": "https://beta.example.invalid",
            "domain": "beta.example.invalid",
            "website_resolution_status": "PIVA_VERIFIED",
            "source": "anac_soa_v2",
        },
    ])
    upsert_site_signals(conn, [
        {
            "domain": "alpha.example.invalid",
            "piva": "00000000001",
            "reachable": True,
            "linkedin_urls": json.dumps(["https://www.linkedin.com/in/existing-person"]),
        },
        {
            "domain": "beta.example.invalid",
            "piva": "00000000002",
            "reachable": True,
            "linkedin_urls": json.dumps(["https://www.linkedin.com/company/beta-existing"]),
        },
    ])

    updated = merge_linkedin_urls_into_db(
        conn,
        [
            {"piva": "00000000001", "domain": "alpha.example.invalid", "linkedin_url": "https://www.linkedin.com/company/alpha-srl"},
            {"piva": "00000000002", "domain": "beta.example.invalid", "linkedin_url": "https://www.linkedin.com/company/beta-new"},
        ],
    )
    assert updated == 1
    alpha_urls = json.loads(conn.execute("SELECT linkedin_urls FROM site_signals WHERE domain = 'alpha.example.invalid'").fetchone()[0])
    beta_urls = json.loads(conn.execute("SELECT linkedin_urls FROM site_signals WHERE domain = 'beta.example.invalid'").fetchone()[0])
    assert alpha_urls == [
        "https://www.linkedin.com/in/existing-person",
        "https://www.linkedin.com/company/alpha-srl",
    ]
    assert beta_urls == ["https://www.linkedin.com/company/beta-existing"]
    conn.close()

    cp_file = tmp_path / "checked.json"
    save_checkpoint(str(cp_file), {"alpha.example.invalid", "miss.example.invalid"})
    assert load_checkpoint(str(cp_file)) == {"alpha.example.invalid", "miss.example.invalid"}
