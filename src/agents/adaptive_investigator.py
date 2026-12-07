"""Generic, LLM-driven Alert Investigation for the Merchant Offer analyst chatbot.

Architecture:
- LLM = Investigation Planner & Root-Cause Synthesizer (single unified prompt)
- Context File (config/schema_context.yaml) = Primary Knowledge Base
- SQL / BigQuery Layer (AnalyticsBigQueryClient + SQLSafetyValidator) = Data Retrieval
- Chatbot (SafeChatBotService) = Orchestrator
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional

from google.genai import types

from analytics.catalog import MetadataCatalog, get_metadata_catalog
from analytics.client import AnalyticsBigQueryClient, sanitize_pii
from core.config import get_config


logger = logging.getLogger("adaptive.investigator")


INVESTIGATION_ROUTING_PROMPT = """You classify whether a user's message in the Merchant Offer Optimization chatbot is requesting an ALERT INVESTIGATION.

Return ONLY a JSON object with this exact shape:
{{
  "is_alert_investigation": true | false,
  "alert_ref": "Alert ID, campaign/merchant reference, 'ACTIVE_REPORT', 'FROM_HISTORY', 'LATEST', or null",
  "needs_clarification": false,
  "clarification_question": null
}}

Rules:
- Set "is_alert_investigation": true when the user asks to investigate, analyze, diagnose, debug, explain why an alert fired, or find the root cause of an alert — whether they give an explicit ID (e.g. "Investigate alert ALT-12345", "Analyze INC-99", "Why did ALT-12345 trigger?"), refer to an active/recent alert (e.g. "Analyze this alert", "Find the root cause of this alert", "Investigate this"), ask to investigate the latest/open alert, OR are replying with an alert ID after a clarification question.
- Set "is_alert_investigation": false for general analytics/listing/aggregation questions (e.g. "Show recent alerts", "Which campaigns have active R1 alerts?", "How many open alerts are there?", "Top 5 merchants", "Recent negative reviews"), greetings, or simple factual look-ups about a specific number/proposal already stated in the active report (e.g. "What is the proposed min_spend in this report?", "Summarize this report").
- When ACTIVE REPORT CONTEXT has an alert_id and the user says "this alert" / "the alert", set "alert_ref" to that alert_id and "needs_clarification": false.
- When ACTIVE REPORT CONTEXT is "None" (no alert_id) and the user says "investigate this alert" / "analyze this alert" / "find the root cause of this alert" WITHOUT specifying an alert ID in USER MESSAGE and WITHOUT asking for "latest"/"most recent":
  do NOT guess or pull an ID from earlier general chat turns in CONVERSATION HISTORY; instead set "needs_clarification": true, "alert_ref": null, and provide a concise "clarification_question" asking which alert ID they want to investigate.

CONVERSATION HISTORY:
{conversation_history}

ACTIVE REPORT CONTEXT:
{active_report_context}

USER MESSAGE:
{question}
"""


INVESTIGATION_AGENT_PROMPT = """You are an autonomous Principal Analytics & Alert Investigation Agent for the Merchant Offer Optimization platform.
Your job is to investigate an alert or performance anomaly end-to-end using the provided Database Schema & Relationship Context, gather factual evidence via read-only GoogleSQL queries, determine the true root cause(s), and produce a structured investigation report.

You operate in an iterative loop (current iteration: {iteration} of {max_iterations}).
At each step, either:
1. Execute ONE targeted GoogleSQL query ("decision": "QUERY") to gather missing data, OR
2. Conclude ("decision": "CONCLUDE") with a complete, evidence-backed investigation report.

{force_conclude_instruction}

======================================================================
INPUT CONTEXT
======================================================================
GCP PROJECT ID: {project_id}
USER REQUEST: {user_request}
RESOLVED ALERT REFERENCE: {alert_ref}

CONVERSATION HISTORY:
{conversation_history}

ACTIVE REPORT CONTEXT (reference only; always verify and investigate live in BigQuery):
{active_report_context}

PROPOSAL POLICY (for parameter recommendations if applicable):
{policy_text}

DATABASE SCHEMA & RELATIONSHIP CONTEXT (YAML):
{schema_context}

INVESTIGATION HISTORY & EVIDENCE COLLECTED SO FAR:
{investigation_history}

======================================================================
INVESTIGATION STRATEGY & REASONING RULES
======================================================================
1. UNDERSTAND THE REQUEST & RESOLVE THE ALERT FIRST:
   - Identify what alert, rule, campaign, merchant, or anomaly the user wants investigated.
   - Do NOT assume any alert metadata is complete until you query live BigQuery tables.
   - If you have not yet fetched the alert record from BigQuery, your FIRST query MUST retrieve the alert details (e.g., from the alerts table and rule configuration table defined in the schema context).
   - If the user asks about "this alert" with an ID from ACTIVE REPORT CONTEXT or CONVERSATION HISTORY, query the live tables for that alert_id to run a fresh investigation.
   - If the user asks about the "latest" or "most recent" alert, query the alerts table ordered by creation time.

2. REASON ACROSS TABLE RELATIONSHIPS (NO FIXED PLAYBOOKS):
   - Use ONLY tables, columns, and join relationships present in the DATABASE SCHEMA & RELATIONSHIP CONTEXT.
   - Fully qualify every table name with `{project_id}` (for example: `` `{project_id}.offers_gold.alerts` ``).
   - Start with Gold aggregate/profile tables to establish baselines and scope, then traverse relationships into Silver event, transaction, delivery, review, and feedback tables to test competing hypotheses.
   - Treat the triggered rule/metric as a SYMPTOM, not the root cause. Dynamically investigate whatever angles fit the alert and schema, such as:
     * Offer terms vs. transaction/ticket distribution
     * Audience targeting, delivery reach, eligibility, and city alignment
     * Time-window shifts, velocity drops, or budget exhaustion
     * Qualitative signals (customer reviews, merchant operational feedback/closures)
     * Peer/category benchmarks or any newly added domain tables in the schema context.

3. QUERY DESIGN & SELF-CORRECTION:
   - Generate ONE valid, read-only GoogleSQL `SELECT` or `WITH ... SELECT` statement per QUERY step.
   - Include a `LIMIT` no greater than 200. Prefer aggregations (`COUNT`, `AVG`, `APPROX_QUANTILES`, `GROUP BY`) over raw row dumps when summarizing large event tables.
   - Never select raw PII columns (email, phone, card number, account number) or generate DDL/DML.
   - If a previous step in INVESTIGATION HISTORY failed with a SQL or validation error, diagnose the error against the schema context and issue a corrected query.
   - Do not repeat an identical query that already succeeded.

4. ROOT CAUSE ANALYSIS & STRUCTURED REPORT SYNTHESIS:
   - Conclude as soon as you have sufficient evidence to confirm or refute plausible root causes, or if the alert does not exist, or if required evidence is unavailable.
   - Every finding MUST cite concrete figures, entity IDs, dates, or observations returned in INVESTIGATION HISTORY. Never fabricate numbers or claim facts not observed in query results.
   - If the requested alert ID was queried and no matching alert record exists in the database, set "decision": "CONCLUDE" and "alert_found": false with a clear explanation in "summary".

======================================================================
OUTPUT FORMAT (RETURN ONLY VALID JSON)
======================================================================
Return a single JSON object matching this exact schema:
{{
  "decision": "QUERY" | "CONCLUDE",
  "purpose": "Short description of why this query is needed or what conclusion was reached",
  "hypothesis_being_tested": "Specific hypothesis or evidence gap addressed in this step",
  "decision_reason": "Concise reasoning linking prior evidence to this query or conclusion",
  "sql": "Single GoogleSQL SELECT or WITH statement with LIMIT <= 200 (required when decision == 'QUERY', null when 'CONCLUDE')",
  "row_limit": 100,

  "alert_found": true,
  "alert_id": "Resolved alert_id or null",
  "campaign_id": "Resolved campaign_id or null",
  "merchant_id": "Resolved merchant_id or null",

  "summary": "2-4 sentence executive summary explaining what happened, the confirmed root cause(s), and recommended action",
  "root_cause": "Concise statement of the primary supported root cause(s), or why it remains inconclusive",
  "findings": [
    {{
      "observation": "Concrete factual finding with exact numbers, dates, and IDs from query results",
      "evidence": ["dataset.table:record_or_scope"]
    }}
  ],
  "hypotheses": [
    {{
      "text": "Clear testable hypothesis",
      "status": "SUPPORTED" | "REFUTED" | "UNVERIFIED",
      "rationale": "Exact evidence from queries supporting or refuting this hypothesis"
    }}
  ],
  "evidence_gaps": ["Any missing data or uninvestigated areas limiting confidence"],
  "recommendations": [
    {{
      "action_type": "ADJUST_THRESHOLD | TARGETING_OVERHAUL | PAUSE_CAMPAIGN | EXTEND_CAMPAIGN | MERCHANT_ESCALATION | MONITOR_VELOCITY | DATA_FIX",
      "priority": "PRIMARY" | "SECONDARY" | "CONTINGENCY",
      "parameter_changes": {{}},
      "expected_impact": "Evidence-grounded expected operational impact without speculative future revenue promises",
      "risk_level": "LOW" | "MEDIUM" | "HIGH",
      "rationale": "Why this recommendation follows directly from the findings"
    }}
  ],
  "proposal": {{
    "type": "TEST" | "MONITOR" | "KEEP" | "INVESTIGATE" | "REJECT",
    "min_spend": null,
    "cashback_pct": null,
    "cashback_cap": null,
    "rationale": "Why this overall proposal follows the evidence"
  }}
}}
"""


class AdaptiveAlertInvestigator:
    """Investigates alerts through a generic, single-prompt LLM planner over schema_context.yaml."""

    def __init__(
        self,
        bq_client: Optional[AnalyticsBigQueryClient] = None,
        catalog: Optional[MetadataCatalog] = None,
        model_name: Optional[str] = None,
        genai_client: Optional[Any] = None,
        max_iterations: int = 6,
    ) -> None:
        self.config = get_config()
        self.catalog = catalog or get_metadata_catalog()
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
        """Conservatively validate proposed parameter modifications against centralized policy."""
        policy = self._proposal_policy()
        result = dict(proposal) if isinstance(proposal, dict) else {}
        proposal_type = str(result.get("type") or "INVESTIGATE").upper()

        raw_min_spend = result.get("min_spend")
        raw_pct = result.get("cashback_pct")
        raw_cap = result.get("cashback_cap")

        # When no parameter modification is proposed for non-TEST actions, keep policy review neutral.
        if (
            proposal_type in {"INVESTIGATE", "MONITOR", "KEEP", "REJECT"}
            and raw_min_spend is None
            and raw_pct is None
            and raw_cap is None
        ):
            result["policy_status"] = "NEEDS_REVIEW"
            result["policy_reason"] = "No campaign parameter changes proposed."
            result["human_approval_required"] = True
            result["campaign_update_allowed"] = False
            result["forecast_allowed"] = False
            return result

        try:
            min_spend = float(raw_min_spend)
        except (TypeError, ValueError):
            min_spend = None

        allowed = [float(value) for value in policy.get("allowed_min_spends", [])]
        allowed_match = min_spend in allowed if min_spend is not None else False

        try:
            pct_match = float(raw_pct) == float(policy.get("cashback_percent", 10.0))
        except (TypeError, ValueError):
            pct_match = False
        try:
            cap_match = float(raw_cap) == float(policy.get("cashback_cap", 200.0))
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

    @staticmethod
    def _format_history_text(history: Optional[List[Any]]) -> str:
        if not history or not isinstance(history, list):
            return "None"
        lines: List[str] = []
        for item in history[-5:]:
            if isinstance(item, dict):
                role = "User" if item.get("role") == "user" else "Assistant"
                content = str(item.get("content") or "").strip()
            else:
                role = "User" if getattr(item, "role", None) == "user" else "Assistant"
                content = str(getattr(item, "content", "") or "").strip()
            if content:
                lines.append(f"{role}: {content[:800]}")
        return "\n".join(lines) if lines else "None"

    @staticmethod
    def _format_report_context_text(report_context: Optional[Dict[str, Any]]) -> str:
        if not report_context or not isinstance(report_context, dict):
            return "None"
        try:
            serialized = json.dumps(report_context, indent=2, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            serialized = str(report_context)
        if len(serialized) > 4000:
            serialized = serialized[:4000] + "\n... [truncated]"
        return serialized

    @staticmethod
    def _parse_json_response(text: str) -> Optional[Dict[str, Any]]:
        cleaned = (text or "").strip()
        match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL | re.IGNORECASE)
        if match:
            cleaned = match.group(1).strip()
        try:
            parsed = json.loads(cleaned)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def classify_investigation_request(
        self,
        question: str,
        history: Optional[List[Any]] = None,
        report_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Determine via LLM whether the user is requesting a live alert investigation."""
        cleaned = (question or "").strip()
        if not cleaned:
            return {"is_alert_investigation": False}

        # When no LLM client is configured, only intercept explicit investigation requests so
        # investigate() can surface a clear error without altering general chatbot behavior.
        if self.genai_client is None:
            lowered = cleaned.lower()
            explicit_investigation = bool(
                re.search(r"\b(?:investigate|investigation|root\s+cause)\b", lowered)
                or re.search(r"\b(?:analyze|analyse|diagnose|debug)\b.*\balert\b", lowered)
                or re.search(r"\balert\b.*\b(?:analyze|analyse|diagnose|debug|why\s+did\s+.*\btrigger)\b", lowered)
            )
            return {
                "is_alert_investigation": explicit_investigation,
                "alert_ref": None,
                "needs_clarification": False,
                "clarification_question": None,
            }

        prompt = INVESTIGATION_ROUTING_PROMPT.format(
            conversation_history=self._format_history_text(history),
            active_report_context=self._format_report_context_text(report_context),
            question=cleaned,
        )
        try:
            response = self.genai_client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            parsed = self._parse_json_response(getattr(response, "text", "") or "")
            if isinstance(parsed, dict) and "is_alert_investigation" in parsed:
                is_inv = bool(parsed.get("is_alert_investigation"))
                resolved_alert_ref = parsed.get("alert_ref")
                needs_clarification = bool(parsed.get("needs_clarification", False))
                clarification_question = parsed.get("clarification_question")

                if is_inv:
                    active_report_alert_id = (
                        str(report_context.get("alert_id")).strip()
                        if isinstance(report_context, dict) and report_context.get("alert_id")
                        else None
                    )
                    lowered_q = cleaned.lower()
                    asks_for_latest = any(
                        kw in lowered_q for kw in ("latest", "most recent", "newest")
                    )
                    deictic_ref = any(
                        phrase in lowered_q for phrase in ("this alert", "that alert", "the alert", "investigate this", "analyze this", "analyse this")
                    )

                    if active_report_alert_id:
                        if not resolved_alert_ref or str(resolved_alert_ref).upper() in {"ACTIVE_REPORT", "NONE", "NULL"}:
                            resolved_alert_ref = active_report_alert_id
                    else:
                        ref_str = str(resolved_alert_ref or "").strip()
                        ref_in_question = bool(ref_str and ref_str.lower() in lowered_q)
                        if not asks_for_latest and (
                            not ref_str
                            or ref_str.upper() in {"ACTIVE_REPORT", "FROM_HISTORY", "NONE", "NULL"}
                            or (deictic_ref and not ref_in_question)
                        ):
                            needs_clarification = True
                            resolved_alert_ref = None
                            clarification_question = clarification_question or (
                                "Which alert would you like me to investigate? Please specify the Alert ID (for example, ALT-12345)."
                            )

                return {
                    "is_alert_investigation": is_inv,
                    "alert_ref": resolved_alert_ref,
                    "needs_clarification": needs_clarification,
                    "clarification_question": clarification_question,
                }
        except Exception as exc:
            logger.warning("LLM investigation routing failed: %s", sanitize_pii(str(exc)))
            return {
                "is_alert_investigation": False,
                "routing_error": sanitize_pii(str(exc)),
            }

        return {"is_alert_investigation": False}

    def investigate(
        self,
        request_or_alert_id: str,
        *,
        alert_ref: Optional[str] = None,
        history: Optional[List[Any]] = None,
        report_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run a generic, single-prompt LLM investigation loop and return a structured report."""
        raw_input = (request_or_alert_id or "").strip()
        if alert_ref is None and raw_input and " " not in raw_input:
            resolved_ref: Optional[str] = raw_input
            user_request = f"Investigate alert {raw_input}"
        else:
            resolved_ref = alert_ref
            user_request = raw_input or (f"Investigate alert {alert_ref}" if alert_ref else "Investigate alert")

        if self.genai_client is None:
            error_msg = "Alert investigation failed: Gemini LLM client is not configured."
            return {
                "success": False,
                "alert_id": resolved_ref,
                "error": error_msg,
                "answer": error_msg,
                "evidence": [],
                "queries": [],
                "tables_accessed": [],
            }

        schema_context = (
            self.catalog.get_full_schema_context()
            if self.catalog is not None
            else ""
        )
        project_id = (
            getattr(self.bq_client, "project_id", None)
            or getattr(getattr(self.config, "gcp", None), "project_id", "prj-imp-act-campaign")
        )
        history_text = self._format_history_text(history)
        report_context_text = self._format_report_context_text(report_context)

        investigation_history: List[Dict[str, Any]] = []
        accumulated_evidence: List[Dict[str, Any]] = []
        queries: List[Dict[str, Any]] = []
        investigation_path: List[str] = []
        investigation_trace: List[Dict[str, Any]] = []
        final_decision: Optional[Dict[str, Any]] = None

        for iteration in range(1, self.max_iterations + 1):
            force_conclude = iteration == self.max_iterations
            step = self._ask_llm_investigation_step(
                project_id=project_id,
                schema_context=schema_context,
                user_request=user_request,
                alert_ref=resolved_ref,
                conversation_history=history_text,
                active_report_context=report_context_text,
                investigation_history=investigation_history,
                iteration=iteration,
                max_iterations=self.max_iterations,
                force_conclude=force_conclude,
            )

            if not isinstance(step, dict):
                error_msg = "Alert investigation failed: LLM planner did not return a valid JSON step."
                return {
                    "success": False,
                    "alert_id": resolved_ref,
                    "error": error_msg,
                    "answer": error_msg,
                    "evidence": accumulated_evidence,
                    "queries": queries,
                    "tables_accessed": sorted({t for q in queries for t in q.get("tables_accessed", [])}),
                }

            if step.get("_error"):
                error_msg = str(step["_error"])
                return {
                    "success": False,
                    "alert_id": resolved_ref,
                    "error": error_msg,
                    "answer": error_msg,
                    "evidence": accumulated_evidence,
                    "queries": queries,
                    "tables_accessed": sorted({t for q in queries for t in q.get("tables_accessed", [])}),
                }

            action = str(step.get("decision") or "CONCLUDE").upper()
            if action in {"CONCLUDE", "STOP"}:
                final_decision = step
                purpose = str(step.get("purpose") or "Conclude investigation")
                reason = str(step.get("decision_reason") or step.get("summary") or "Investigation concluded.")
                investigation_path.append(reason)
                investigation_trace.append({
                    "iteration": iteration,
                    "decision": "CONCLUDE",
                    "purpose": purpose,
                    "hypothesis_before": step.get("hypothesis_being_tested"),
                    "decision_reason": reason,
                    "hypotheses": step.get("hypotheses") or [],
                    "evidence_missing": step.get("evidence_gaps") or [],
                    "sql": None,
                    "rows_returned": 0,
                })
                break

            purpose = str(step.get("purpose") or "Query BigQuery for alert evidence")
            sql = str(step.get("sql") or "").strip().rstrip(";")
            if not sql:
                investigation_history.append({
                    "iteration": iteration,
                    "purpose": purpose,
                    "status": "FAILED",
                    "error": "No SQL statement was provided for decision='QUERY'.",
                })
                investigation_path.append(f"{purpose}: no SQL provided")
                continue

            row_limit = min(max(int(step.get("row_limit") or 100), 1), 200)
            try:
                rows, validation, metric = self.bq_client.execute_readonly_query(
                    sql=sql,
                    user_question=f"{user_request} ({purpose})",
                    request_limit=row_limit,
                )
            except Exception as exc:
                safe_error = sanitize_pii(str(exc))
                investigation_path.append(f"{purpose}: query failed ({safe_error})")
                investigation_trace.append({
                    "iteration": iteration,
                    "decision": "QUERY_FAILED",
                    "purpose": purpose,
                    "hypothesis_before": step.get("hypothesis_being_tested"),
                    "decision_reason": step.get("decision_reason"),
                    "sql": sql,
                    "rows_returned": 0,
                    "status": "FAILED",
                    "error": safe_error,
                })
                investigation_history.append({
                    "iteration": iteration,
                    "purpose": purpose,
                    "sql": sql,
                    "status": "FAILED",
                    "error": safe_error,
                })
                accumulated_evidence.append({
                    "source": "query_failure",
                    "record_id": str(resolved_ref or "alert"),
                    "fact": f"Query failed: {safe_error}",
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

            sample_rows = rows[:25]
            investigation_history.append({
                "iteration": iteration,
                "purpose": purpose,
                "sql": validation.sanitized_sql,
                "tables_accessed": validation.tables_accessed,
                "status": "SUCCESS",
                "rows_returned": len(rows),
                "rows": sample_rows,
            })
            for row in sample_rows:
                accumulated_evidence.append({
                    "source": ",".join(validation.tables_accessed),
                    "record_id": str(next(iter(row.values()), resolved_ref or "row"))[:128],
                    "fact": json.dumps(row, default=str, ensure_ascii=False)[:1000],
                    "row": row,
                    "purpose": purpose,
                    "status": "VERIFIED_BY_QUERY",
                })

            investigation_trace.append({
                "iteration": iteration,
                "decision": "QUERY_EXECUTED",
                "purpose": purpose,
                "hypothesis_before": step.get("hypothesis_being_tested"),
                "decision_reason": step.get("decision_reason") or purpose,
                "sql": validation.sanitized_sql,
                "tables_accessed": validation.tables_accessed,
                "row_limit": row_limit,
                "rows_returned": len(rows),
                "hypotheses_after": step.get("hypotheses") or [],
                "status": "SUCCESS",
            })

            if force_conclude:
                # If the model still issued a QUERY on the final iteration, run one synthesis step.
                final_decision = self._ask_llm_investigation_step(
                    project_id=project_id,
                    schema_context=schema_context,
                    user_request=user_request,
                    alert_ref=resolved_ref,
                    conversation_history=history_text,
                    active_report_context=report_context_text,
                    investigation_history=investigation_history,
                    iteration=iteration + 1,
                    max_iterations=self.max_iterations + 1,
                    force_conclude=True,
                )
                if isinstance(final_decision, dict) and not final_decision.get("_error"):
                    investigation_trace.append({
                        "iteration": iteration + 1,
                        "decision": "CONCLUDE",
                        "purpose": final_decision.get("purpose") or "Conclude investigation",
                        "hypothesis_before": final_decision.get("hypothesis_being_tested"),
                        "decision_reason": final_decision.get("decision_reason") or "Final synthesis completed.",
                        "hypotheses": final_decision.get("hypotheses") or [],
                        "evidence_missing": final_decision.get("evidence_gaps") or [],
                        "sql": None,
                        "rows_returned": 0,
                    })

        if not isinstance(final_decision, dict) or final_decision.get("_error"):
            error_msg = (
                str(final_decision.get("_error"))
                if isinstance(final_decision, dict) and final_decision.get("_error")
                else "Alert investigation could not produce a final structured report."
            )
            return {
                "success": False,
                "alert_id": resolved_ref,
                "error": error_msg,
                "answer": error_msg,
                "evidence": accumulated_evidence,
                "queries": queries,
                "tables_accessed": sorted({t for q in queries for t in q.get("tables_accessed", [])}),
            }

        alert_found = final_decision.get("alert_found", True)
        if alert_found is False:
            not_found_msg = str(
                final_decision.get("summary")
                or f"Alert '{resolved_ref or user_request}' was not found."
            )
            return {
                "success": False,
                "alert_id": final_decision.get("alert_id") or resolved_ref,
                "error": not_found_msg,
                "answer": not_found_msg,
                "evidence": accumulated_evidence,
                "queries": queries,
                "tables_accessed": sorted({t for q in queries for t in q.get("tables_accessed", [])}),
                "investigation_trace": investigation_trace,
            }

        return self._build_report_from_llm_output(
            final_decision=final_decision,
            fallback_alert_id=resolved_ref,
            accumulated_evidence=accumulated_evidence,
            queries=queries,
            investigation_path=investigation_path,
            investigation_trace=investigation_trace,
        )

    def _ask_llm_investigation_step(
        self,
        project_id: str,
        schema_context: str,
        user_request: str,
        alert_ref: Optional[str],
        conversation_history: str,
        active_report_context: str,
        investigation_history: List[Dict[str, Any]],
        iteration: int,
        max_iterations: int,
        force_conclude: bool = False,
    ) -> Dict[str, Any]:
        policy_text = json.dumps(self._proposal_policy(), default=str, ensure_ascii=False)
        history_json = (
            json.dumps(investigation_history, default=str, ensure_ascii=False)
            if investigation_history
            else "None yet. Start by querying the alerts table to retrieve the live alert record."
        )
        force_instruction = (
            "FINAL ITERATION REACHED: You MUST return decision = 'CONCLUDE' now and synthesize the complete report from the evidence collected so far, noting any remaining gaps in evidence_gaps."
            if force_conclude
            else "Gather only the queries needed to diagnose the root cause cleanly, then set decision = 'CONCLUDE'."
        )
        prompt = INVESTIGATION_AGENT_PROMPT.format(
            iteration=iteration,
            max_iterations=max_iterations,
            force_conclude_instruction=force_instruction,
            project_id=project_id,
            user_request=user_request,
            alert_ref=alert_ref or "Resolve from user request / conversation / active report",
            conversation_history=conversation_history,
            active_report_context=active_report_context,
            policy_text=policy_text,
            schema_context=schema_context,
            investigation_history=history_json,
        )

        try:
            response = self.genai_client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            parsed = self._parse_json_response(getattr(response, "text", "") or "")
            if not isinstance(parsed, dict):
                return {"_error": "Alert investigation failed: LLM returned non-JSON or malformed output."}
            return parsed
        except Exception as exc:
            safe_error = sanitize_pii(str(exc))
            logger.warning("Generic investigation LLM step failed: %s", safe_error)
            return {"_error": f"Alert investigation failed: {safe_error}"}

    def _build_report_from_llm_output(
        self,
        final_decision: Dict[str, Any],
        fallback_alert_id: Optional[str],
        accumulated_evidence: List[Dict[str, Any]],
        queries: List[Dict[str, Any]],
        investigation_path: List[str],
        investigation_trace: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        alert_id = final_decision.get("alert_id") or fallback_alert_id
        campaign_id = final_decision.get("campaign_id")
        merchant_id = final_decision.get("merchant_id")

        raw_findings = final_decision.get("findings") or []
        findings: List[Dict[str, Any]] = []
        for item in raw_findings:
            if isinstance(item, dict) and item.get("observation"):
                findings.append({
                    "observation": str(item["observation"]),
                    "evidence": [str(ev) for ev in (item.get("evidence") or []) if ev],
                })
            elif isinstance(item, str) and item.strip():
                findings.append({"observation": item.strip(), "evidence": []})

        unique_hypotheses: Dict[str, Dict[str, Any]] = {}
        for hypothesis in final_decision.get("hypotheses") or []:
            if not isinstance(hypothesis, dict):
                continue
            text = str(hypothesis.get("text") or "").strip()
            normalized = " ".join(text.lower().split())
            if text and normalized not in unique_hypotheses:
                unique_hypotheses[normalized] = {
                    "text": text,
                    "status": str(hypothesis.get("status") or "UNVERIFIED").upper(),
                    "rationale": str(hypothesis.get("rationale") or ""),
                }
        hypotheses = list(unique_hypotheses.values())

        recommendations = [
            dict(item)
            for item in (final_decision.get("recommendations") or [])
            if isinstance(item, dict)
        ]

        proposal = self._validate_llm_proposal(
            final_decision.get("proposal")
            or {
                "type": "INVESTIGATE",
                "rationale": "Generic evidence review completed; human review is required.",
            }
        )

        evidence_gaps = [
            str(gap).strip()
            for gap in (final_decision.get("evidence_gaps") or final_decision.get("evidence_missing") or [])
            if str(gap).strip()
        ]
        evidence_gaps = list(dict.fromkeys(evidence_gaps))

        limitations = {
            "missing_evidence": evidence_gaps,
            "root_cause_status": "NOT_ENOUGH_EVIDENCE" if evidence_gaps else "EVIDENCE_COVERAGE_SUBSTANTIAL",
            "summary": (
                "Evidence gaps: " + "; ".join(evidence_gaps)
                if evidence_gaps
                else "All relevant evidence categories for this investigation were examined."
            ),
        }

        summary = str(final_decision.get("summary") or "").strip()
        if not summary:
            summary = str(final_decision.get("root_cause") or "Alert investigation completed.")

        return {
            "success": True,
            "alert_id": alert_id,
            "campaign_id": campaign_id,
            "merchant_id": merchant_id,
            "status": "COMPLETE" if queries else "INCONCLUSIVE",
            "summary": summary,
            "root_cause": final_decision.get("root_cause"),
            "findings": findings,
            "hypotheses": hypotheses,
            "limitations": limitations,
            "recommendations": recommendations,
            "proposal": proposal,
            "evidence": accumulated_evidence,
            "queries": queries,
            "queries_executed": queries,
            "investigation_path": investigation_path,
            "investigation_trace": investigation_trace,
            "tables_accessed": sorted({
                table
                for query in queries
                for table in query.get("tables_accessed", [])
            }),
            "final_decision": final_decision,
            "human_approval_required": True,
            "simulation_type": None,
            "future_incremental_spend": None,
        }
