"""Unit tests for deliverability & PEC compliance guardrails."""

from go_organic_gtm.guardrails.deliverability import classify_send_eligibility, is_pec_email


def test_pec_blocking():
    assert is_pec_email("azienda@pec.it") is True
    assert is_pec_email("azienda@legalmail.it") is True
    assert is_pec_email("azienda@prontopec.com") is True
    assert is_pec_email("azienda@namirialpec.it") is True
    assert is_pec_email("info@gpdp.it") is True
    assert is_pec_email("commerciale@termotest.it") is False


def test_send_eligibility_gates():
    status, _ = classify_send_eligibility(
        email="azienda@pec.it",
        verification_status="VERIFIED_DELIVERABLE",
        review_status="OK",
        opt_outs=set(),
        replied=set(),
        bounced=set(),
    )
    assert status == "BLOCKED_PEC"

    status, _ = classify_send_eligibility(
        email="mario@termotest.it",
        verification_status="VERIFIED_DELIVERABLE",
        review_status="OK",
        opt_outs=set(),
        replied={"mario@termotest.it"},
        bounced=set(),
    )
    assert status == "BLOCKED_REPLIED"

    status, _ = classify_send_eligibility(
        email="mario@termotest.it",
        verification_status="VERIFIED_DELIVERABLE",
        review_status="OK",
        opt_outs=set(),
        replied=set(),
        bounced=set(),
    )
    assert status == "ELIGIBLE"
