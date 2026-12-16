"""Canonical Italian B2B taxonomy (ATECO 2025), ANAC SOA thresholds, and guardrails."""

from __future__ import annotations

# Official ANAC Attestazioni SOA v2 open-data CSV endpoints (dati.anticorruzione.it)
ANAC_ATTESTATO_URL = (
    "https://dati.anticorruzione.it/opendata/download/dataset/"
    "attestazioni-soa-v2/filesystem/attestato_CKAN.csv"
)
ANAC_CATEGORIE_URL = (
    "https://dati.anticorruzione.it/opendata/download/dataset/"
    "attestazioni-soa-v2/filesystem/categorie_rilasciate_CKAN.csv"
)

# 5-Cluster ATECO 2025 expansion for All-Italy 5,000 B2B TAM (>= EUR 1.5M)
ATECO_2025_CLUSTERS: dict[str, dict[str, object]] = {
    "S1_HVAC_MEP": {
        "label": "HVAC, MEP & Industrial Plant Installation",
        "ateco_2025": ["43.22", "43.21", "43.24"],
        "ateco_2007_legacy": ["43.22", "43.21", "43.29"],
    },
    "S2_Catalog_Wholesale": {
        "label": "Industrial Catalog & Technical Wholesale",
        "ateco_2025": ["46.84", "46.83", "46.86", "46.61", "46.62", "46.63", "46.64"],
        "ateco_2007_legacy": ["46.74", "46.73", "46.76", "46.6"],
    },
    "S3_Machinery_OEM": {
        "label": "Industrial Machinery, Maintenance & OEM",
        "ateco_2025": ["33.12", "33.20", "28.25", "28.29", "28.9"],
        "ateco_2007_legacy": ["33.12", "33.20", "28.25", "28.29", "28.9"],
    },
    "S4_Metal_Electrical": {
        "label": "Metal Fabrication, CNC & Electrical Panels",
        "ateco_2025": ["25.11", "25.62", "27.12"],
        "ateco_2007_legacy": ["25.11", "25.62", "27.12"],
    },
    "S5_Tech_Engineering": {
        "label": "B2B Technical Engineering (Srl/SpA >= EUR 1.5M)",
        "ateco_2025": ["71.12"],
        "ateco_2007_legacy": ["71.12"],
    },
}

# Target Go/Organic technical SOA categories
TARGET_SOA_CATEGORIES: dict[str, str] = {
    "OG11": "S1_HVAC_MEP",
    "OS28": "S1_HVAC_MEP",
    "OS3": "S1_HVAC_MEP",
    "OS30": "S1_HVAC_MEP",
    "OG9": "S1_HVAC_MEP",
    "OG6": "S1_HVAC_MEP",
    "OS19": "S1_HVAC_MEP",
    "OG1": "S1_HVAC_MEP",
    "OG10": "S4_Metal_Electrical",
    "OS22": "S3_Machinery_OEM",
    "OS14": "S3_Machinery_OEM",
    "OS4": "S3_Machinery_OEM",
    "OS18-A": "S4_Metal_Electrical",
    "OS18-B": "S4_Metal_Electrical",
}

# Per-category minimum classifica overrides (OG1 >= IV / EUR 2.58M for higher B2B fit)
CATEGORY_MIN_CLASSIFICA_DEFAULT: dict[str, str] = {
    "OG1": "IV",
}

# Italian SOA Classifica order & statutory EUR thresholds (D.Lgs. 36/2023 Allegato II.12)
SOA_CLASSIFICA_RANK: dict[str, int] = {
    "I": 1,
    "II": 2,
    "III": 3,
    "III-BIS": 4,
    "IV": 5,
    "IV-BIS": 6,
    "V": 7,
    "VI": 8,
    "VII": 9,
    "VIII": 10,
}

SOA_CLASSIFICA_EUR: dict[str, int] = {
    "I": 258_000,
    "II": 516_000,
    "III": 1_033_000,
    "III-BIS": 1_500_000,
    "IV": 2_582_000,
    "IV-BIS": 3_500_000,
    "V": 5_165_000,
    "VI": 10_329_000,
    "VII": 15_494_000,
    "VIII": 20_000_000,
}

# Non-negotiable Italian PEC / blocked email domains
PEC_MARKERS: tuple[str, ...] = (
    "@pec.",
    ".pec@",
    "pec.it",
    "pec.com",
    "pec.eu",
    "pec.net",
    "prontopec",
    "namirialpec",
    "actaliscertymail",
    "legalmail",
    "legalmail.it",
    "postecert.it",
    "postacert",
    "arubapec.it",
    "gigapec.it",
    "lamiapec.it",
    "registerpec",
    "telecompost",
    "infocert",
    "sicurezzapostale",
    "gpdp.it",
    "garanteprivacy",
)

BAD_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "example.com", "example.org", "example.invalid", "domain.com", "email.com",
    "yourdomain.com", "mail.com", "sentry.io", "wixpress.com",
    "sentry-next.wixpress.com", "yoursite.com", "website.com", "company.com",
    "test.com", "wix.com", "w3.org", "schema.org", "wordpress.org",
    "wordpress.com", "gravatar.com", "mysite.com", "yourcompany.com",
    "azienda.it", "google.com", "facebook.com", "instagram.com",
    "linkedin.com", "youtube.com", "twitter.com", "privacy.it",
    "gdpr.eu", "gpdp.it", "garanteprivacy.it",
})

BLOCKED_EMAIL_LOCALS: frozenset[str] = frozenset({
    "privacy", "dpo", "noreply", "no-reply", "donotreply",
    "postmaster", "webmaster", "hostmaster", "abuse",
    "you", "your", "name", "email", "user", "test", "example",
    "placeholder", "nome", "cognome", "tuonome",
})

# Italian ISO-3166-2 province codes -> Region
PROVINCE_TO_REGION: dict[str, str] = {
    # Lombardia
    "IT-BG": "Lombardia", "IT-BS": "Lombardia", "IT-CO": "Lombardia", "IT-CR": "Lombardia",
    "IT-LC": "Lombardia", "IT-LO": "Lombardia", "IT-MB": "Lombardia", "IT-MI": "Lombardia",
    "IT-MN": "Lombardia", "IT-PV": "Lombardia", "IT-SO": "Lombardia", "IT-VA": "Lombardia",
    # Veneto
    "IT-BL": "Veneto", "IT-PD": "Veneto", "IT-RO": "Veneto", "IT-TV": "Veneto",
    "IT-VE": "Veneto", "IT-VI": "Veneto", "IT-VR": "Veneto",
    # Emilia-Romagna
    "IT-BO": "Emilia-Romagna", "IT-FC": "Emilia-Romagna", "IT-FE": "Emilia-Romagna",
    "IT-MO": "Emilia-Romagna", "IT-PC": "Emilia-Romagna", "IT-PR": "Emilia-Romagna",
    "IT-RA": "Emilia-Romagna", "IT-RE": "Emilia-Romagna", "IT-RN": "Emilia-Romagna",
    # Piemonte
    "IT-AL": "Piemonte", "IT-AT": "Piemonte", "IT-BI": "Piemonte", "IT-CN": "Piemonte",
    "IT-NO": "Piemonte", "IT-TO": "Piemonte", "IT-VB": "Piemonte", "IT-VC": "Piemonte",
    # Lazio
    "IT-FR": "Lazio", "IT-LT": "Lazio", "IT-RI": "Lazio", "IT-RM": "Lazio", "IT-VT": "Lazio",
    # Toscana
    "IT-AR": "Toscana", "IT-FI": "Toscana", "IT-GR": "Toscana", "IT-LI": "Toscana",
    "IT-LU": "Toscana", "IT-MS": "Toscana", "IT-PI": "Toscana", "IT-PO": "Toscana",
    "IT-PT": "Toscana", "IT-SI": "Toscana",
    # Campania
    "IT-AV": "Campania", "IT-BN": "Campania", "IT-CE": "Campania", "IT-NA": "Campania", "IT-SA": "Campania",
    # Sicilia
    "IT-AG": "Sicilia", "IT-CL": "Sicilia", "IT-CT": "Sicilia", "IT-EN": "Sicilia",
    "IT-ME": "Sicilia", "IT-PA": "Sicilia", "IT-RG": "Sicilia", "IT-SR": "Sicilia", "IT-TP": "Sicilia",
    # Puglia
    "IT-BA": "Puglia", "IT-BR": "Puglia", "IT-BT": "Puglia", "IT-FG": "Puglia", "IT-LE": "Puglia", "IT-TA": "Puglia",
    # Marche
    "IT-AN": "Marche", "IT-AP": "Marche", "IT-FM": "Marche", "IT-MC": "Marche", "IT-PU": "Marche",
    # Friuli-Venezia Giulia
    "IT-GO": "Friuli-Venezia Giulia", "IT-PN": "Friuli-Venezia Giulia",
    "IT-TS": "Friuli-Venezia Giulia", "IT-UD": "Friuli-Venezia Giulia",
    # Liguria
    "IT-GE": "Liguria", "IT-IM": "Liguria", "IT-SP": "Liguria", "IT-SV": "Liguria",
    # Trentino-Alto Adige
    "IT-BZ": "Trentino-Alto Adige", "IT-TN": "Trentino-Alto Adige",
    # Abruzzo
    "IT-AQ": "Abruzzo", "IT-CH": "Abruzzo", "IT-PE": "Abruzzo", "IT-TE": "Abruzzo",
    # Calabria
    "IT-CS": "Calabria", "IT-CZ": "Calabria", "IT-KR": "Calabria", "IT-RC": "Calabria", "IT-VV": "Calabria",
    # Sardegna
    "IT-CA": "Sardegna", "IT-NU": "Sardegna", "IT-OR": "Sardegna", "IT-SS": "Sardegna", "IT-SU": "Sardegna",
    # Umbria
    "IT-PG": "Umbria", "IT-TR": "Umbria",
    # Basilicata
    "IT-MT": "Basilicata", "IT-PZ": "Basilicata",
    # Molise
    "IT-CB": "Molise", "IT-IS": "Molise",
    # Valle d'Aosta
    "IT-AO": "Valle d'Aosta",
}
