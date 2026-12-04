from unittest.mock import Mock

from agents.adaptive_investigator import AdaptiveAlertInvestigator


def test_extract_alert_id_from_investigation_request():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=Mock(),
        genai_client=None,
    )

    assert investigator.extract_alert_id("Investigate alert A1234") == "A1234"
    assert investigator.extract_alert_id("Investigate A1234") == "A1234"


def test_extract_alert_id_returns_none_for_general_alert_question():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=Mock(),
        genai_client=None,
    )

    assert investigator.extract_alert_id("Show recent alerts") is None


def test_extract_alert_id_accepts_alt_style_id():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=Mock(),
        genai_client=None,
    )

    assert investigator.extract_alert_id("Investigate ALT-202611-001") == "ALT-202611-001"


def test_synthesis_reports_supported_unverified_and_missing_evidence():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=Mock(),
        genai_client=None,
    )
    alert = {
        "alert_id": "ALT-86438148",
        "campaign_id": "CMP_101",
        "merchant_id": "M001",
        "metric_name": "redemption_rate",
        "metric_value": 3.0,
        "threshold_value": 5.0,
        "min_spend": 2000,
    }
    evidence = [
        {"status": "VERIFIED_BY_QUERY", "row": {"campaign_id": "CMP_101", "merchant_id": "M001", "targeted_customer_count": 100, "redeeming_customer_count": 3, "redemption_rate_pct": 3.0}},
        {"status": "VERIFIED_BY_QUERY", "row": {"merchant_id": "M001", "median_txn_amount": 1165.0, "avg_txn_amount": 1253.49}},
        {"status": "VERIFIED_BY_QUERY", "row": {"customer_city": "Bengaluru", "targeted_customer_count": 25}},
        {"status": "VERIFIED_BY_QUERY", "row": {"customer_city": "Delhi", "targeted_customer_count": 25}},
        {"status": "VERIFIED_BY_QUERY", "row": {"customer_city": "Pune", "targeted_customer_count": 25}},
    ]

    report = investigator._synthesize_report(
        alert=alert,
        evidence=evidence,
        queries=[
            {"purpose": "Establish campaign baseline", "tables_accessed": ["offers_gold.gold_campaign_results"]},
            {"purpose": "Establish merchant ticket profile", "tables_accessed": ["offers_gold.gold_merchant_spend_profile"]},
        ],
        investigation_path=[],
        hypotheses=[],
    )

    statuses = {item["status"] for item in report["hypotheses"]}
    text = " ".join(item["text"] for item in report["hypotheses"])
    assert "SUPPORTED" in statuses
    assert "UNVERIFIED" in statuses
    assert "Minimum-spend friction" in text
    assert "Geographic audience mismatch" in text
    assert report["limitations"]["root_cause_status"] == "NOT_ENOUGH_EVIDENCE"


def test_synthesis_normalizes_send_count_city_evidence():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=Mock(),
        genai_client=None,
    )
    alert = {
        "alert_id": "ALT-86438148",
        "campaign_id": "CMP_101",
        "merchant_id": "M001",
        "threshold_value": 5.0,
        "min_spend": 2500,
    }

    report = investigator._synthesize_report(
        alert=alert,
        evidence=[
            {"status": "VERIFIED_BY_QUERY", "row": {"customer_city": "Bengaluru", "send_count": 25}},
            {"status": "VERIFIED_BY_QUERY", "row": {"customer_city": "Pune", "send_count": 25}},
        ],
        queries=[{"purpose": "Verify audience cities", "tables_accessed": ["offers_silver.offer_sends", "offers_silver.customers"]}],
        investigation_path=[],
        hypotheses=[],
        evidence_missing=["Customer review or sentiment evidence"],
    )

    city_finding = next(item for item in report["findings"] if "audience city distribution" in item["observation"])
    assert "Bengaluru (25 targeted)" in city_finding["observation"]
    assert "Pune (25 targeted)" in city_finding["observation"]
    assert report["limitations"]["missing_evidence"].count("Customer review or sentiment evidence") == 1


def test_llm_proposal_is_validated_against_allowlist():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=Mock(),
        genai_client=None,
    )

    approved = investigator._validate_llm_proposal({
        "type": "TEST",
        "min_spend": 2000,
        "cashback_pct": 10,
        "cashback_cap": 200,
    })
    rejected = investigator._validate_llm_proposal({
        "type": "TEST",
        "min_spend": 2300,
        "cashback_pct": 10,
        "cashback_cap": 200,
    })

    assert approved["policy_status"] == "APPROVED"
    assert approved["human_approval_required"] is True
    assert approved["campaign_update_allowed"] is False
    assert rejected["policy_status"] == "REJECTED"
