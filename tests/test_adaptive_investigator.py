import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from agents.adaptive_investigator import AdaptiveAlertInvestigator
from agents.chat_service import SafeChatBotService
from analytics.catalog import MetadataCatalog
from analytics.models import QueryExecutionMetric, SQLValidationResult
from analytics.validator import SQLSafetyValidator


def _fake_genai_client(responses):
    """Build a minimal fake genai_client returning queued JSON responses."""
    queue = list(responses)
    calls = []

    def generate_content(model=None, contents=None, config=None):
        calls.append({"model": model, "contents": contents, "config": config})
        payload = queue.pop(0)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return SimpleNamespace(text=text)

    return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)), calls


def test_investigate_returns_error_when_genai_client_missing():
    bq_client = Mock()
    investigator = AdaptiveAlertInvestigator(
        bq_client=bq_client,
        catalog=MetadataCatalog(),
        genai_client=None,
    )

    result = investigator.investigate("Investigate alert ALT-12345")

    assert result["success"] is False
    assert "not configured" in result["answer"].lower()
    bq_client.execute_readonly_query.assert_not_called()


def test_catalog_loads_new_table_from_schema_context_yaml(tmp_path: Path):
    yaml_file = tmp_path / "schema_context.yaml"
    yaml_file.write_text(
        """
version: 2
dialect: GoogleSQL
tables:
  offers_gold.alerts:
    business_name: Alerts
    description: Alert rows
    synonyms: [alert]
    columns:
      - { name: alert_id, type: STRING, description: Alert ID }
  offers_silver.custom_incidents:
    business_name: Custom Incidents
    description: Dynamically added incident table
    synonyms: [incident]
    columns:
      - { name: incident_id, type: STRING, description: Incident ID }
      - { name: merchant_id, type: STRING, description: Merchant ID }
relationships:
  - from: offers_silver.custom_incidents.merchant_id
    to: offers_gold.alerts.merchant_id
    type: many-to-one
    description: Link incidents to alerts
""".strip(),
        encoding="utf-8",
    )

    catalog = MetadataCatalog(schema_context_path=yaml_file)
    allowed = catalog.get_allowed_tables()

    assert "offers_silver.custom_incidents" in allowed
    validator = SQLSafetyValidator(allowed_tables=allowed, project_id="demo-proj")
    validation = validator.validate(
        "SELECT incident_id FROM `demo-proj.offers_silver.custom_incidents` LIMIT 10"
    )
    assert validation.is_valid is True
    assert validation.tables_accessed == ["offers_silver.custom_incidents"]


def test_generic_investigator_multi_step_and_error_recovery():
    genai_client, llm_calls = _fake_genai_client([
        {
            "decision": "QUERY",
            "purpose": "Fetch live alert and rule configuration",
            "hypothesis_being_tested": "Confirm triggered alert metric and threshold",
            "decision_reason": "Start from alerts and rule_config",
            "sql": "SELECT alert_id, campaign_id, merchant_id, rule_id, metric_name, metric_value, threshold_value FROM `prj-imp-act-campaign.offers_gold.alerts` WHERE alert_id = 'INC-999' LIMIT 1",
            "row_limit": 1,
        },
        {
            "decision": "QUERY",
            "purpose": "Inspect customer reviews for operational issues",
            "hypothesis_being_tested": "Check qualitative sentiment",
            "decision_reason": "Inspect reviews table",
            "sql": "SELECT bad_col FROM `prj-imp-act-campaign.offers_silver.customer_reviews` LIMIT 10",
            "row_limit": 10,
        },
        {
            "decision": "QUERY",
            "purpose": "Retry reviews query with valid column names",
            "hypothesis_being_tested": "Check qualitative sentiment after fixing SQL column",
            "decision_reason": "Previous SQL referenced invalid column; corrected using schema context",
            "sql": "SELECT review_id, rating, review_text FROM `prj-imp-act-campaign.offers_silver.customer_reviews` WHERE merchant_id = 'M009' LIMIT 10",
            "row_limit": 10,
        },
        {
            "decision": "CONCLUDE",
            "purpose": "Synthesize root cause from verified evidence",
            "hypothesis_being_tested": "All hypotheses evaluated",
            "decision_reason": "Root cause isolated to POS outage in reviews",
            "sql": None,
            "alert_found": True,
            "alert_id": "INC-999",
            "campaign_id": "CMP_99",
            "merchant_id": "M009",
            "summary": "Alert INC-999 triggered due to POS terminal outage reported in recent customer reviews.",
            "root_cause": "Merchant POS outage prevented qualifying redemptions.",
            "findings": [
                {
                    "observation": "Alert INC-999 recorded metric_value 1.2 against threshold 5.0.",
                    "evidence": ["offers_gold.alerts:INC-999"],
                },
                {
                    "observation": "Customer review REV-1 (rating 1.0) reported POS terminal offline all week.",
                    "evidence": ["offers_silver.customer_reviews:REV-1"],
                },
            ],
            "hypotheses": [
                {
                    "text": "Merchant POS downtime blocked redemptions.",
                    "status": "SUPPORTED",
                    "rationale": "Verified by review REV-1.",
                }
            ],
            "evidence_gaps": [],
            "recommendations": [
                {
                    "action_type": "MERCHANT_ESCALATION",
                    "priority": "PRIMARY",
                    "parameter_changes": {},
                    "expected_impact": "Restore POS coupon acceptance.",
                    "risk_level": "LOW",
                    "rationale": "Terminal outage confirmed in reviews.",
                }
            ],
            "proposal": {
                "type": "MONITOR",
                "min_spend": None,
                "cashback_pct": None,
                "cashback_cap": None,
                "rationale": "Escalate POS outage rather than changing spend threshold.",
            },
        },
    ])

    bq_client = Mock()
    bq_client.project_id = "prj-imp-act-campaign"
    bq_client.execute_readonly_query.side_effect = [
        (
            [{"alert_id": "INC-999", "campaign_id": "CMP_99", "merchant_id": "M009", "rule_id": "R4", "metric_value": 1.2, "threshold_value": 5.0}],
            SQLValidationResult(is_valid=True, sanitized_sql="SELECT ... LIMIT 1", tables_accessed=["offers_gold.alerts"]),
            QueryExecutionMetric(query_id="Q-1", user_question="q1", sql="s1", validation_status="EXECUTED", tables_accessed=["offers_gold.alerts"], execution_time_ms=10.0, rows_returned=1),
        ),
        RuntimeError("Unrecognized name: bad_col"),
        (
            [{"review_id": "REV-1", "rating": 1.0, "review_text": "POS terminal offline all week"}],
            SQLValidationResult(is_valid=True, sanitized_sql="SELECT ... LIMIT 10", tables_accessed=["offers_silver.customer_reviews"]),
            QueryExecutionMetric(query_id="Q-3", user_question="q3", sql="s3", validation_status="EXECUTED", tables_accessed=["offers_silver.customer_reviews"], execution_time_ms=12.0, rows_returned=1),
        ),
    ]

    investigator = AdaptiveAlertInvestigator(
        bq_client=bq_client,
        catalog=MetadataCatalog(),
        genai_client=genai_client,
        max_iterations=6,
    )

    report = investigator.investigate("Find the root cause of INC-999")

    assert report["success"] is True
    assert report["alert_id"] == "INC-999"
    assert report["root_cause"] == "Merchant POS outage prevented qualifying redemptions."
    assert len(report["findings"]) == 2
    assert "REV-1" in report["findings"][1]["observation"]
    assert report["recommendations"][0]["action_type"] == "MERCHANT_ESCALATION"
    assert report["proposal"]["policy_status"] == "NEEDS_REVIEW"
    assert report["tables_accessed"] == ["offers_gold.alerts", "offers_silver.customer_reviews"]
    assert len(llm_calls) == 4
    # Confirm failed SQL error was fed back into the 3rd LLM prompt for recovery
    assert "Unrecognized name: bad_col" in llm_calls[2]["contents"]


def test_investigate_forces_conclude_on_final_iteration():
    genai_client, _ = _fake_genai_client([
        {
            "decision": "QUERY",
            "purpose": "Fetch alert",
            "sql": "SELECT * FROM `prj-imp-act-campaign.offers_gold.alerts` WHERE alert_id = 'ALT-1' LIMIT 1",
            "row_limit": 1,
        },
        {
            "decision": "CONCLUDE",
            "purpose": "Final synthesis",
            "alert_found": True,
            "alert_id": "ALT-1",
            "campaign_id": "CMP1",
            "merchant_id": "M1",
            "summary": "Forced conclusion completed from initial alert query.",
            "root_cause": "Inconclusive after 1 query.",
            "findings": [{"observation": "Fetched alert ALT-1.", "evidence": ["offers_gold.alerts:ALT-1"]}],
            "hypotheses": [{"text": "Needs deeper data", "status": "UNVERIFIED", "rationale": "Iteration limit reached."}],
            "evidence_gaps": ["Transaction breakdown"],
            "recommendations": [],
            "proposal": {"type": "INVESTIGATE", "rationale": "Review evidence gaps."},
        },
    ])

    bq_client = Mock()
    bq_client.project_id = "prj-imp-act-campaign"
    bq_client.execute_readonly_query.return_value = (
        [{"alert_id": "ALT-1", "campaign_id": "CMP1", "merchant_id": "M1"}],
        SQLValidationResult(is_valid=True, sanitized_sql="SELECT ... LIMIT 1", tables_accessed=["offers_gold.alerts"]),
        QueryExecutionMetric(query_id="Q-1", user_question="q1", sql="s1", validation_status="EXECUTED", tables_accessed=["offers_gold.alerts"], execution_time_ms=5.0, rows_returned=1),
    )

    investigator = AdaptiveAlertInvestigator(
        bq_client=bq_client,
        catalog=MetadataCatalog(),
        genai_client=genai_client,
        max_iterations=1,
    )

    report = investigator.investigate("Analyze alert ALT-1")

    assert report["success"] is True
    assert report["summary"] == "Forced conclusion completed from initial alert query."
    assert report["limitations"]["root_cause_status"] == "NOT_ENOUGH_EVIDENCE"


def test_chatbot_always_runs_live_investigation_with_report_context_and_preserves_general_chat():
    genai_client, _ = _fake_genai_client([
        # 1. Routing call for "Analyze this alert"
        {
            "is_alert_investigation": True,
            "alert_ref": "ALT-777",
            "needs_clarification": False,
            "clarification_question": None,
        },
        # 2. Investigation step 1: live query
        {
            "decision": "QUERY",
            "purpose": "Fetch live alert ALT-777",
            "hypothesis_being_tested": "Retrieve alert threshold and observed metric",
            "decision_reason": "Start from alerts table",
            "sql": "SELECT * FROM `prj-imp-act-campaign.offers_gold.alerts` WHERE alert_id = 'ALT-777' LIMIT 1",
            "row_limit": 1,
        },
        # 3. Investigation step 2: follow-up query
        {
            "decision": "QUERY",
            "purpose": "Fetch campaign terms and spend profile",
            "hypothesis_being_tested": "Check if minimum spend exceeds typical ticket size",
            "decision_reason": "Compare campaign terms with merchant spend",
            "sql": "SELECT campaign_id, min_spend FROM `prj-imp-act-campaign.offers_silver.campaigns` WHERE campaign_id = 'CMP777' LIMIT 1",
            "row_limit": 1,
        },
        # 4. Investigation step 3: conclude
        {
            "decision": "CONCLUDE",
            "purpose": "Conclude live investigation",
            "hypothesis_being_tested": "All hypotheses verified",
            "decision_reason": "Threshold mismatch confirmed",
            "sql": None,
            "alert_found": True,
            "alert_id": "ALT-777",
            "campaign_id": "CMP777",
            "merchant_id": "M777",
            "summary": "Live investigation of ALT-777 completed.",
            "root_cause": "Threshold mismatch.",
            "findings": [{"observation": "Live alert metric is 2.1%.", "evidence": ["offers_gold.alerts:ALT-777"]}],
            "hypotheses": [{"text": "Threshold too high", "status": "SUPPORTED", "rationale": "Verified live."}],
            "evidence_gaps": [],
            "recommendations": [{"action_type": "ADJUST_THRESHOLD", "priority": "PRIMARY", "rationale": "Lower min_spend."}],
            "proposal": {"type": "TEST", "min_spend": 1500, "cashback_pct": 10, "cashback_cap": 200, "rationale": "Within allowlist."},
        },
        # 5. Routing call for non-investigation question "Show recent alerts"
        {
            "is_alert_investigation": False,
            "alert_ref": None,
            "needs_clarification": False,
        },
        # 6. AnalystChatService._detect_intent for "Show recent alerts"
        {"intent": "DATABASE_QUERY", "is_ambiguous": False},
        # 7. AnalystChatService._generate_sql
        "```sql\nSELECT alert_id, status FROM `prj-imp-act-campaign.offers_gold.alerts` LIMIT 5\n```",
        # 8. AnalystChatService._synthesize_results
        {"business_summary": "Here are the 1 recent alert(s).", "result_highlights": ["ALT-777 is OPEN."]},
    ])

    bq_client = Mock()
    bq_client.project = "prj-imp-act-campaign"
    bq_client.query.return_value.result.side_effect = [
        [{"alert_id": "ALT-777", "campaign_id": "CMP777", "merchant_id": "M777", "status": "OPEN"}],
        [{"campaign_id": "CMP777", "min_spend": 2500}],
        [{"alert_id": "ALT-777", "campaign_id": "CMP777", "merchant_id": "M777", "status": "OPEN"}],
    ]
    bq_client.query.return_value.total_bytes_processed = 1024

    chatbot = SafeChatBotService(bq_client=bq_client, ai_client=genai_client)

    inv_res = chatbot.ask(
        "Analyze this alert",
        report_context={"alert_id": "ALT-777", "summary": "Cached summary"},
    )
    assert inv_res["success"] is True
    assert inv_res["intent"] == "ADAPTIVE_ALERT_INVESTIGATION"
    assert "Live investigation of ALT-777 completed." in inv_res["answer"]
    assert "ROOT CAUSE" in inv_res["answer"]
    assert "KEY FINDINGS" in inv_res["answer"]
    assert "HYPOTHESIS ASSESSMENT" in inv_res["answer"]
    assert "INVESTIGATION REASONING STEPS" in inv_res["answer"]
    assert "GENERATED SQL QUERIES" in inv_res["answer"]
    assert "offers_gold.alerts" in inv_res["answer"]
    assert "offers_silver.campaigns" in inv_res["answer"]
    assert len(inv_res["queries_executed"]) == 2
    assert inv_res["proposal"]["policy_status"] == "APPROVED"

    qna_res = chatbot.ask("Show recent alerts")
    assert qna_res["success"] is True
    assert qna_res["intent"] == "DATABASE_QUERY"
    assert "Here are the 1 recent alert(s)." in qna_res["answer"]


def test_chatbot_investigation_without_genai_client_returns_error_not_fallback():
    bq_client = Mock()
    bq_client.project = "prj-imp-act-campaign"
    chatbot = SafeChatBotService(bq_client=bq_client, ai_client=None)
    # Force ai_client None even if env var exists
    chatbot.ai_client = None
    chatbot.adaptive_investigator.genai_client = None

    res = chatbot.ask("Find the root cause of alert ALT-12345")

    assert res["success"] is False
    assert "not configured" in res["answer"].lower()
    bq_client.query.assert_not_called()


def test_chatbot_asks_clarification_for_this_alert_without_report_context():
    genai_client, _ = _fake_genai_client([
        # Even if the LLM tries to pull CMP_101 from old chat history, it must ask for clarification
        {
            "is_alert_investigation": True,
            "alert_ref": "CMP_101",
            "needs_clarification": False,
            "clarification_question": None,
        }
    ])
    bq_client = Mock()
    bq_client.project = "prj-imp-act-campaign"

    chatbot = SafeChatBotService(bq_client=bq_client, ai_client=genai_client)
    res = chatbot.ask(
        "investigate this alert",
        history=[{"role": "assistant", "content": "Campaign CMP_101 has an R1 alert."}],
        report_context=None,
    )

    assert res["success"] is True
    assert res["status"] == "CLARIFICATION_NEEDED"
    assert res["intent"] == "CLARIFICATION"
    assert "alert id" in res["answer"].lower()
    bq_client.query.assert_not_called()


def test_llm_proposal_is_validated_against_allowlist():
    investigator = AdaptiveAlertInvestigator(
        bq_client=Mock(),
        catalog=MetadataCatalog(),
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
