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
