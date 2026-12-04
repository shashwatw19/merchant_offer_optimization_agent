"""Adaptive Alert Investigation for the Merchant Offer analyst chatbot.

Phase 1 intentionally separates LLM planning from SQL execution:
- the LLM chooses a purpose and generates a read-only SQL candidate;
- existing catalog validation, row limits, cost ceilings, and retry controls execute it;
- follow-up decisions are bounded and recorded for auditability.
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from google import genai
from google.genai import types

from analytics.client import AnalyticsBigQueryClient, sanitize_pii
from analytics.catalog import MetadataCatalog
from core.bigquery_client import execute_query
from core.config import get_config


logger = logging.getLogger("adaptive.investigator")

ALERT_ID_PATTERN = re.compile(r"\b[A-Z][A-Z0-9_-]{2,127}\b", re.IGNORECASE)


class AdaptiveAlertInvestigator:
    """Investigates one alert through governed LLM-selected follow-up queries."""

    def __init__(
        self,
        bq_client: Optional[AnalyticsBigQueryClient] = None,
        catalog: Optional[MetadataCatalog] = None,
        model_name: Optional[str] = None,
        genai_client: Optional[Any] = None,
        max_iterations: int = 6,
    ) -> None:
        self.config = get_config()
        self.catalog = catalog
        self.bq_client = bq_client or AnalyticsBigQueryClient()
        self.model_name = model_name or getattr(
            getattr(self.config, "agent", None), "model", "gemini-2.5-flash"
        )
        self.genai_client = genai_client
        self.max_iterations = max(1, min(max_iterations, 8))

    def _proposal_policy(self) -> Dict[str, Any]:
        """Return the centralized LLM proposal policy used by adaptive investigations."""
        adaptive = getattr(getattr(self.config, "policy", None), "adaptive_proposals", None)
        if not isinstance(adaptive, dict):
            return {
                "allowed_min_spends": list(getattr(getattr(self.config, "policy", None), "allowed_thresholds", []) or []),
                "cashback_percent": getattr(getattr(self.config, "policy", None), "cashback_percent", 10.0),
                "cashback_cap": getattr(getattr(self.config, "policy", None), "cashback_cap", 200.0),
                "maximum_budget": getattr(getattr(self.config, "policy", None), "budget_ceiling", 40000.0),
                "human_approval_required": True,
                "forecast_allowed": False,
                "campaign_update_allowed": False,
                "replay_tool_required": False,
            }
        return dict(adaptive)

    def _validate_llm_proposal(self, proposal: Any) -> Dict[str, Any]:
        """Conservatively reject malformed proposals and values outside centralized policy."""
        policy = self._proposal_policy()
        result = dict(proposal) if isinstance(proposal, dict) else {}

        try:
            min_spend = float(result.get("min_spend"))
        except (TypeError, ValueError):
            min_spend = None

        allowed = [float(value) for value in policy.get("allowed_min_spends", [])]
        allowed_match = min_spend in allowed if min_spend is not None else False

        try:
            pct_match = float(result.get("cashback_pct")) == float(policy.get("cashback_percent", 10.0))
        except (TypeError, ValueError):
            pct_match = False
        try:
            cap_match = float(result.get("cashback_cap")) == float(policy.get("cashback_cap", 200.0))
        except (TypeError, ValueError):
            cap_match = False

        if not allowed_match:
            result["policy_status"] = "REJECTED"
            result["policy_reason"] = f"min_spend is not in the allowlist: {allowed}"
        elif not pct_match or not cap_match:
            result["policy_status"] = "REJECTED"
            result["policy_reason"] = "cashback_pct or cashback_cap conflicts with fixed campaign policy"
        else:
            result["policy_status"] = "APPROVED"
            result["policy_reason"] = "All proposed values are within centralized policy"

        result["human_approval_required"] = True
        result["campaign_update_allowed"] = False
        result["forecast_allowed"] = False
        return result

    def extract_alert_id(self, question: str) -> Optional[str]:
        """Extract an Alert ID only when the question clearly requests investigation."""
        lowered = question.lower()
        if not any(term in lowered for term in ("investigate", "investigation", "alert")):
            return None

        patterns = (
            r"(?:investigate|investigation)\s+(?:alert\s*)?(?:id\s*)?[:#]?\s*(A[A-Z0-9_-]+)",
            r"alert\s+(?:id\s*)?[:#]?\s*(A[A-Z0-9_-]+)",
            r"(?:^|\s)(A(?:LT)?[-_]?[A-Z0-9]+[-_A-Z0-9]*)(?=$|\s|[.,!?])",
        )
        for pattern in patterns:
            match = re.search(pattern, question, re.IGNORECASE)
            if match:
                value = match.group(1).strip().upper()
                generic_words = {
                    "A", "ALERT", "ALERTS", "ALT", "INVESTIGATE",
                    "INVESTIGATEALERT", "INVESTIGATION", "ID",
                }
                if value not in generic_words:
                    return value
        return None

    def resolve_alert(self, alert_id: str) -> Dict[str, Any]:
        """Resolve an alert and basic campaign/merchant context with parameterized SQL."""
        project = self.config.gcp.project_id
        gold = self.config.gcp.gold_dataset
        silver = self.config.gcp.silver_dataset
        sql = f"""
        SELECT
          a.alert_id,
          a.campaign_id,
          a.merchant_id,
          a.rule_id,
          a.metric_name,
          a.metric_value,
          a.threshold_value,
          a.status,
          a.created_at,
          a.summary,
          c.objective,
          c.start_date,
          c.end_date,
          c.min_spend,
          c.cashback_pct,
          c.cashback_cap,
          c.budget,
          c.status AS campaign_status,
          m.name AS merchant_name,
          m.category AS merchant_category,
          m.city AS merchant_city
        FROM `{project}.{gold}.alerts` a
        LEFT JOIN `{project}.{silver}.campaigns` c
          ON c.campaign_id = a.campaign_id
        LEFT JOIN `{project}.{silver}.merchants` m
          ON m.merchant_id = COALESCE(a.merchant_id, c.merchant_id)
        WHERE a.alert_id = @alert_id
        LIMIT 1
        """

        from google.cloud import bigquery

        rows = execute_query(
            sql,
            parameters=[bigquery.ScalarQueryParameter("alert_id", "STRING", alert_id)],
        )
        if not rows:
            return {"success": False, "error": f"Alert '{alert_id}' was not found."}
        return {"success": True, "alert": rows[0]}

    def investigate(self, alert_id: str) -> Dict[str, Any]:
        """Run a bounded adaptive evidence-gathering loop and return a dossier."""
        resolved = self.resolve_alert(alert_id)
        if not resolved["success"]:
            return {
                "success": False,
                "alert_id": alert_id,
                "answer": resolved["error"],
                "evidence": [],
                "queries": [],
                "tables_accessed": [],
            }

        alert = resolved["alert"]
        schema_context = (
            self.catalog.get_full_schema_context()
            if self.catalog is not None
            else ""
        )
        accumulated_evidence: List[Dict[str, Any]] = []
        queries: List[Dict[str, Any]] = []
        investigation_path: List[str] = []
        hypotheses: List[Dict[str, Any]] = []
        investigation_trace: List[Dict[str, Any]] = []
        final_decision: Dict[str, Any] = {}

        for iteration in range(1, self.max_iterations + 1):
            if self.genai_client is None:
                decision = self._fallback_plan(iteration, alert)
            else:
                decision = self._ask_llm_for_next_step(
                    schema_context=schema_context,
                    alert=alert,
                    evidence=accumulated_evidence,
                    investigation_path=investigation_path,
                    hypotheses=hypotheses,
                    iteration=iteration,
                )

            if not isinstance(decision, dict):
                break

            action = str(decision.get("decision", "STOP")).upper()
            if action == "STOP":
                hypotheses = decision.get("hypotheses") or hypotheses
                stop_reason = str(decision.get("reason") or decision.get("decision_reason") or "Investigation stopped after evidence review.")
                investigation_path.append(stop_reason)
                final_decision = decision
                investigation_trace.append({
                    "iteration": iteration,
                    "decision": "STOP",
                    "purpose": decision.get("purpose") or "Conclude investigation",
                    "hypothesis_before": decision.get("hypothesis_before"),
                    "decision_reason": decision.get("decision_reason") or stop_reason,
                    "hypotheses": decision.get("hypotheses") or hypotheses,
                    "evidence_missing": decision.get("evidence_missing") or [],
                    "sql": None,
                    "rows_returned": 0,
                })
                break

            purpose = str(decision.get("purpose") or "Investigate alert evidence")
            sql = str(decision.get("sql") or "").strip()
            if not sql:
                investigation_path.append(f"{purpose}: no SQL was produced")
                break

            sql = sql.rstrip(";")
            try:
                rows, validation, metric = self.bq_client.execute_readonly_query(
                    sql=sql,
                    user_question=f"Investigate alert {alert_id}: {purpose}",
                    request_limit=min(int(decision.get("row_limit") or 100), 200),
                )
            except Exception as exc:
                safe_error = sanitize_pii(str(exc))
                investigation_path.append(f"{purpose}: blocked or failed ({safe_error})")
                investigation_trace.append({
                    "iteration": iteration,
                    "decision": "QUERY_FAILED",
                    "purpose": purpose,
                    "hypothesis_before": decision.get("hypothesis_before"),
                    "decision_reason": decision.get("decision_reason"),
                    "sql": sql,
                    "rows_returned": 0,
                    "status": "FAILED",
                    "error": safe_error,
                })
                accumulated_evidence.append({
                    "source": "query_failure",
                    "record_id": alert_id,
                    "fact": f"Query could not be used: {safe_error}",
                    "purpose": purpose,
                    "status": "UNAVAILABLE",
                })
                continue

            query_record = {
                "iteration": iteration,
                "purpose": purpose,
                "sql": validation.sanitized_sql,
                "tables_accessed": validation.tables_accessed,
                "rows_returned": len(rows),
                "bytes_processed": metric.bytes_processed,
            }
            queries.append(query_record)
            investigation_path.append(purpose)
            for row in rows[:20]:
                accumulated_evidence.append({
                    "source": ",".join(validation.tables_accessed),
                    "record_id": str(next(iter(row.values()), alert_id))[:128],
                    "fact": json.dumps(row, default=str, ensure_ascii=False)[:1000],
                    "row": row,
                    "purpose": purpose,
                    "status": "VERIFIED_BY_QUERY",
                })

            for hypothesis in decision.get("hypotheses") or []:
                if isinstance(hypothesis, dict) and hypothesis.get("text"):
                    item = dict(hypothesis)
                    item.setdefault("status", "UNVERIFIED")
                    hypotheses.append(item)

            investigation_trace.append({
                "iteration": iteration,
                "decision": "QUERY_EXECUTED",
                "purpose": purpose,
                "hypothesis_before": decision.get("hypothesis_before"),
                "decision_reason": decision.get("decision_reason") or purpose,
                "sql": validation.sanitized_sql,
                "tables_accessed": validation.tables_accessed,
                "row_limit": decision.get("row_limit"),
                "rows_returned": len(rows),
                "hypotheses_after": decision.get("hypotheses") or [],
                "status": "SUCCESS",
            })

        recommendations = [
            item for item in (final_decision.get("recommendations") or [])
            if isinstance(item, dict)
        ]
        proposal = self._validate_llm_proposal(final_decision.get("proposal") or {
            "type": "INVESTIGATE",
            "rationale": "Adaptive evidence review completed; human review is required.",
        })

        report = self._synthesize_report(
            alert=alert,
            evidence=accumulated_evidence,
            queries=queries,
            investigation_path=investigation_path,
            hypotheses=hypotheses,
            evidence_missing=final_decision.get("evidence_missing") or [],
        )
        report["alert_id"] = alert_id
        report["campaign_id"] = alert.get("campaign_id")
        report["merchant_id"] = alert.get("merchant_id")
        report["queries"] = queries
        report["queries_executed"] = queries
        report["investigation_path"] = investigation_path
        report["evidence"] = accumulated_evidence
        report["tables_accessed"] = sorted({
            table
            for query in queries
            for table in query.get("tables_accessed", [])
        })
        report["success"] = True
        report["investigation_trace"] = investigation_trace
        report["final_decision"] = final_decision

        unique_hypotheses: Dict[str, Dict[str, Any]] = {}
        for hypothesis in report.get("hypotheses") or []:
            text = str(hypothesis.get("text") or "").strip()
            normalized = " ".join(text.lower().split())
            if text and normalized not in unique_hypotheses:
                unique_hypotheses[normalized] = hypothesis

        report["hypotheses"] = list(unique_hypotheses.values())
        report["recommendations"] = recommendations
        report["proposal"] = proposal
        report["alert_id"] = alert_id
        return report

    def _ask_llm_for_next_step(
        self,
        schema_context: str,
        alert: Dict[str, Any],
        evidence: List[Dict[str, Any]],
        investigation_path: List[str],
        hypotheses: List[Dict[str, Any]],
        iteration: int,
    ) -> Dict[str, Any]:
        evidence_text = json.dumps(evidence[-30:], default=str, ensure_ascii=False)
        policy_text = json.dumps(self._proposal_policy(), default=str, ensure_ascii=False)
        prompt = f"""
You are conducting an adaptive, evidence-led investigation for one merchant offer alert.
Use only the supplied schema context and choose the next useful fact to establish.
Do not follow fixed R1/R2/R3 playbook branches. You may stop whenever the evidence is sufficient,
insufficient, conflicting, or the maximum useful investigation depth has been reached.

ITERATION: {iteration}
ALERT:
{json.dumps(alert, default=str, ensure_ascii=False)}
INVESTIGATION PATH:
{json.dumps(investigation_path, ensure_ascii=False)}
CURRENT HYPOTHESIS STATES:
{json.dumps(hypotheses[-20:], ensure_ascii=False)}
ACCUMULATED EVIDENCE:
{evidence_text}
PROPOSAL POLICY:
{policy_text}

Return only a JSON object:
{{
  "decision": "QUERY | STOP",
  "purpose": "Shortest description of why this query is needed",
  "hypothesis_before": "The hypothesis or evidence gap being tested",
  "decision_reason": "Concise reason for choosing this query or stopping",
  "sql": "A single GoogleSQL SELECT or WITH statement, or null",
  "row_limit": 100,
  "hypotheses": [
    {{"text": "Hypothesis", "status": "UNVERIFIED | SUPPORTED | REFUTED", "rationale": "Reason"}}
  ],
  "evidence_missing": ["Evidence categories not yet investigated"],
  "recommendations": [
    {{
      "action_type": "ADJUST_THRESHOLD | TARGETING_OVERHAUL | MERCHANT_ESCALATION | MONITOR_VELOCITY",
      "priority": "PRIMARY | SECONDARY | CONTINGENCY",
      "parameter_changes": {{}},
      "expected_impact": "Evidence-based expected direction without future revenue promises",
      "risk_level": "LOW | MEDIUM | HIGH",
      "rationale": "Why this action is recommended"
    }}
  ],
  "proposal": {{
    "type": "TEST | MONITOR | INVESTIGATE | REJECT",
    "min_spend": null,
    "cashback_pct": null,
    "cashback_cap": null,
    "rationale": "Why this proposal follows the evidence"
  }},
  "reason": "Required if stopping"
}}

Rules:
- Generate one read-only query only.
- Use exact table and column names from the schema context.
- Fully qualify all tables with the project prefix.
- Prefer Gold aggregates for performance facts and Silver event tables for detailed evidence.
- Use parameter literals only through static, non-PII-safe values or entity IDs already in the alert context.
- Never select customer email, phone, account number, card number, or raw PII.
- Never use DDL or DML.
- Include a LIMIT no greater than 200.
- If data is missing or evidence is weak, report that explicitly and stop rather than inventing facts.

SCHEMA CONTEXT:
{schema_context}
"""

        try:
            response = self.genai_client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            text = getattr(response, "text", "") or ""
            cleaned = text.strip()
            match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL | re.IGNORECASE)
            if match:
                cleaned = match.group(1).strip()
            return json.loads(cleaned)
        except Exception as exc:
            logger.warning("Adaptive investigation planning failed: %s", sanitize_pii(str(exc)))
            return {
                "decision": "STOP",
                "reason": "The LLM investigation planner could not produce a valid next step.",
                "hypotheses": hypotheses,
            }

    @staticmethod
    def _fallback_plan(iteration: int, alert: Dict[str, Any]) -> Dict[str, Any]:
        """Provide a conservative deterministic fallback when no LLM client is configured."""
        project = get_config().gcp.project_id
        gold = get_config().gcp.gold_dataset
        campaign_id = str(alert.get("campaign_id") or "")
        merchant_id = str(alert.get("merchant_id") or "")

        if iteration == 1:
            return {
                "decision": "QUERY",
                "purpose": "Establish campaign baseline performance",
                "sql": f"SELECT * FROM `{project}.{gold}.gold_campaign_results` WHERE campaign_id = '{campaign_id}' LIMIT 100",
                "row_limit": 100,
                "hypotheses": [{"text": "Observed alert is confirmed by campaign-level performance.", "status": "UNVERIFIED", "rationale": "Requires direct baseline evidence."}],
            }
        if iteration == 2:
            return {
                "decision": "QUERY",
                "purpose": "Establish merchant transaction and ticket profile",
                "sql": f"SELECT * FROM `{project}.{gold}.gold_merchant_spend_profile` WHERE merchant_id = '{merchant_id}' LIMIT 100",
                "row_limit": 100,
                "hypotheses": [{"text": "Merchant ticket economics may explain the alert.", "status": "UNVERIFIED", "rationale": "Compare ticket size with campaign terms."}],
            }
        return {
            "decision": "STOP",
            "reason": "No LLM client is configured, so adaptive follow-up investigation is unavailable.",
            "hypotheses": [],
        }

    def _synthesize_report(
        self,
        alert: Dict[str, Any],
        evidence: List[Dict[str, Any]],
        queries: List[Dict[str, Any]],
        investigation_path: List[str],
        hypotheses: List[Dict[str, Any]],
        evidence_missing: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if not evidence:
            summary = (
                f"Alert {alert.get('alert_id')} could not be investigated because no verifiable evidence was returned."
            )
        else:
            metric_name = alert.get("metric_name") or "the observed metric"
            metric_value = alert.get("metric_value")
            threshold = alert.get("threshold_value")
            summary = (
                f"Investigated alert {alert.get('alert_id')} for campaign {alert.get('campaign_id')}. "
                f"The alert observed {metric_name}={metric_value} against threshold {threshold}. "
                f"{len(evidence)} evidence records were collected across {len(queries)} governed query step(s)."
            )

        findings = []
        campaign_row = None
        city_rows = []

        for item in evidence:
            if item.get("status") == "UNAVAILABLE":
                continue
            row = item.get("row")
            if not isinstance(row, dict):
                continue
            if "campaign_id" in row:
                if campaign_row is None:
                    campaign_row = {}
                campaign_row.update(row)
            elif "merchant_id" in row and campaign_row is not None:
                campaign_row.update(row)
            if "customer_city" in row:
                normalized_city_row = dict(row)
                normalized_city_row.setdefault(
                    "targeted_customer_count",
                    row.get("send_count", row.get("count", 0)),
                )
                city_rows.append(normalized_city_row)

        if campaign_row:
            redeeming = campaign_row.get("redeeming_customer_count")
            targeted = campaign_row.get("targeted_customer_count")
            observed = campaign_row.get("redemption_rate_pct")
            threshold_value = alert.get("threshold_value")
            threshold_text = (
                f" below the {float(threshold_value):.1f}% alert threshold"
                if threshold_value is not None
                else ""
            )
            findings.append({
                "observation": (
                    f"Campaign {campaign_row.get('campaign_id')} redeemed {redeeming} of "
                    f"{targeted} targeted customers ({observed}%)" + threshold_text + "."
                ),
                "evidence": [f"offers_gold.gold_campaign_results:{campaign_row.get('campaign_id')}"],
            })

            min_spend = alert.get("min_spend")
            median_spend = campaign_row.get("median_txn_amount")
            if min_spend is not None and median_spend is not None:
                try:
                    median_value = float(median_spend)
                    threshold_value = float(min_spend)
                    if median_value < threshold_value:
                        hypotheses.append({
                            "text": "Minimum-spend friction may be reducing redemption eligibility.",
                            "status": "SUPPORTED",
                            "rationale": (
                                f"Median ticket ₹{median_value:,.0f} is below the "
                                f"₹{threshold_value:,.0f} campaign minimum spend."
                            ),
                        })
                    else:
                        hypotheses.append({
                            "text": "Minimum-spend friction is not the primary supported explanation.",
                            "status": "REFUTED",
                            "rationale": (
                                f"Median ticket ₹{median_value:,.0f} is not below the "
                                f"₹{threshold_value:,.0f} campaign minimum spend."
                            ),
                        })
                except (TypeError, ValueError):
                    pass

            median_spend = campaign_row.get("median_txn_amount") if campaign_row else None
            avg_spend = campaign_row.get("avg_txn_amount")
            if median_spend is not None or avg_spend is not None:
                spend_parts = []
                if median_spend is not None:
                    spend_parts.append(f"median ticket ₹{float(median_spend):,.0f}")
                if avg_spend is not None:
                    spend_parts.append(f"average ticket ₹{float(avg_spend):,.0f}")
                min_spend = alert.get("min_spend")
                threshold_text = (
                    f" against the campaign minimum spend of ₹{float(min_spend):,.0f}"
                    if min_spend is not None
                    else ""
                )
                findings.append({
                    "observation": f"Merchant spend profile shows {' and '.join(spend_parts)}{threshold_text}.",
                    "evidence": [f"offers_gold.gold_merchant_spend_profile:{alert.get('merchant_id') or campaign_row.get('merchant_id')}"],
                })

        if city_rows:
            city_summary = ", ".join(
                f"{row.get('customer_city')} ({row.get('targeted_customer_count')} targeted)"
                for row in city_rows
                if row.get("customer_city") is not None
            )
            if city_summary:
                findings.append({
                    "observation": f"Observed audience city distribution: {city_summary}.",
                    "evidence": ["offers_silver.offer_sends"],
                })

            city_count = sum(int(row.get("targeted_customer_count") or 0) for row in city_rows)
            targeted_count = int(campaign_row.get("targeted_customer_count") or 0) if campaign_row else 0
            if targeted_count > 0 and city_count < targeted_count:
                missing_count = targeted_count - city_count
                hypotheses.append({
                    "text": "Geographic audience mismatch may be contributing to low redemption.",
                    "status": "UNVERIFIED",
                    "rationale": (
                        f"City evidence covers {city_count} of {targeted_count} targeted customers; "
                        f"{missing_count} customers are not represented in the city breakdown."
                    ),
                })

        if not hypotheses:
            hypotheses = [{
                "text": "Low redemption has not yet been attributed to a specific root cause.",
                "status": "UNVERIFIED",
                "rationale": "The evidence collected is insufficient for a definitive root-cause conclusion.",
            }]

        queried_text = " ".join(
            f"{query.get('purpose', '')} {' '.join(query.get('tables_accessed', []))}"
            for query in queries
        ).lower()
        missing_evidence = []

        if evidence_missing:
            missing_evidence.extend(str(item).strip() for item in evidence_missing if str(item).strip())

        if not (campaign_row and campaign_row.get("delivered_customer_count") is not None):
            missing_evidence.append("Conversion and delivery-success evidence")
        if "customer_reviews" not in queried_text:
            missing_evidence.append("Customer review or sentiment evidence")
        if "merchant_feedback" not in queried_text:
            missing_evidence.append("Merchant operational-disruption evidence")

        missing_evidence = list(dict.fromkeys(missing_evidence))

        limitations = {
            "missing_evidence": missing_evidence,
            "root_cause_status": "NOT_ENOUGH_EVIDENCE" if missing_evidence else "EVIDENCE_COVERAGE_SUBSTANTIAL",
            "summary": (
                "Not enough evidence: " + "; ".join(missing_evidence) + " were not investigated."
                if missing_evidence
                else "No major evidence category was identified as missing by the governed investigation."
            ),
        }

        return {
            "status": "COMPLETE" if evidence else "INCONCLUSIVE",
            "summary": summary,
            "findings": findings,
            "hypotheses": hypotheses,
            "limitations": limitations,
            "recommendations": [],
            "proposal": {"type": "INVESTIGATE", "rationale": "Adaptive evidence review completed; human review is required before operational action."},
            "human_approval_required": True,
            "simulation_type": None,
            "future_incremental_spend": None,
        }
