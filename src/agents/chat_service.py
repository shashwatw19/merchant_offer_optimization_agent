"""Compatibility adapter for the modular analytics chatbot service."""

from typing import Any, Dict, List, Optional, Set

from analytics.catalog import BUILTIN_TABLE_CATALOG
from analytics.client import AnalyticsBigQueryClient
from analytics.models import AnalystChatRequest, AnalystChatResponse, ChatMessage
from analytics.service import AnalystChatService
from analytics.validator import SQLSafetyValidator
from core.config import get_config
from agents.adaptive_investigator import AdaptiveAlertInvestigator

ALLOWED_TABLES: Set[str] = set(BUILTIN_TABLE_CATALOG)


class SafeChatBotService:
    """Preserves the original UI-facing API while delegating to analytics modules."""

    def __init__(
        self,
        config: Optional[Any] = None,
        bq_client: Optional[Any] = None,
        ai_client: Optional[Any] = None,
    ):
        self.config = config or get_config()
        self.project_id = getattr(
            getattr(self.config, "gcp", None),
            "project_id",
            "prj-imp-act-campaign",
        )
        self.bq_client = bq_client or None
        self.analytics_client = AnalyticsBigQueryClient(base_client=bq_client)
        self.validator = self.analytics_client.validator
        model_name = getattr(getattr(self.config, "agent", None), "model", None)
        self.service = AnalystChatService(
            bq_client=self.analytics_client,
            model_name=model_name,
            genai_client=ai_client,
        )
        self.ai_client = self.service.genai_client
        self.adaptive_investigator = AdaptiveAlertInvestigator(
            bq_client=self.analytics_client,
            catalog=self.service.catalog,
            model_name=model_name,
            genai_client=self.ai_client,
        )

    def validate_sql_safety(self, sql: str) -> None:
        result = self.validator.validate(sql)
        if result.is_valid:
            return
        reason = "; ".join(result.violation_reasons)
        if any("outside the permitted catalog" in item for item in result.violation_reasons):
            raise ValueError(f"Access Denied: {reason}")
        raise ValueError(f"Safety Policy Violation: {reason}")

    def enforce_safe_limit(
        self,
        sql: str,
        default_limit: int = 100,
        max_limit: int = 200,
    ) -> str:
        validator = SQLSafetyValidator(
            max_allowed_limit=max_limit,
            default_limit=default_limit,
            allowed_tables=self.service.catalog.get_allowed_tables(),
            project_id=self.project_id,
        )
        result = validator.validate(sql, request_limit=default_limit)
        if not result.is_valid:
            raise ValueError("; ".join(result.violation_reasons))
        return result.sanitized_sql

    def generate_sql(self, question: str) -> str:
        context = self.service.catalog.get_full_schema_context()
        return self.service._generate_sql(question, context)

    def synthesize_grounded_answer(
        self,
        question: str,
        sql: str,
        rows: List[Dict[str, Any]],
    ) -> str:
        synthesized = self.service._synthesize_results(question, sql, rows)
        highlights = synthesized.get("result_highlights", [])
        if highlights:
            return synthesized["business_summary"] + "\n" + "\n".join(
                f"- {highlight}" for highlight in highlights
            )
        return synthesized["business_summary"]

    def correct_sql_with_error(self, question: str, failed_sql: str, error_message: str) -> str:
        return self.service._correct_sql_with_error(question, failed_sql, error_message)

    def ask(
        self,
        question: str,
        history: Optional[List[Any]] = None,
        report_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cleaned_question = question.strip() if isinstance(question, str) else ""
        if not cleaned_question:
            return {
                "success": False,
                "error": "Question cannot be empty.",
                "answer": "Please ask about campaigns, merchants, customers, transactions, reviews, or alerts.",
                "sql": None,
                "records_found": 0,
                "data": [],
            }

        routing = self.adaptive_investigator.classify_investigation_request(
            cleaned_question,
            history=history,
            report_context=report_context,
        )
        if routing.get("is_alert_investigation"):
            if routing.get("needs_clarification"):
                clarification = routing.get("clarification_question") or (
                    "Please specify which alert ID you would like me to investigate."
                )
                return {
                    "success": True,
                    "error": None,
                    "answer": clarification,
                    "sql": None,
                    "records_found": 0,
                    "data": [],
                    "status": "CLARIFICATION_NEEDED",
                    "intent": "CLARIFICATION",
                    "clarification_question": clarification,
                }

            investigation = self.adaptive_investigator.investigate(
                cleaned_question,
                alert_ref=routing.get("alert_ref"),
                history=history,
                report_context=report_context,
            )
            if not investigation.get("success"):
                return {
                    "success": False,
                    "error": investigation.get("error") or investigation.get("answer") or "Alert investigation failed.",
                    "answer": investigation.get("answer") or "Alert investigation failed.",
                    "sql": None,
                    "records_found": 0,
                    "data": [],
                }

            findings = investigation.get("findings") or []
            highlights = [str(item.get("observation") or item) for item in findings[:6]]
            answer = investigation.get("summary") or "Adaptive alert investigation completed."
            if highlights:
                answer += "\n" + "\n".join(f"- {highlight}" for highlight in highlights)

            root_cause = investigation.get("root_cause")
            if root_cause:
                answer += f"\n\nRoot cause: {root_cause}"

            hypotheses = investigation.get("hypotheses") or []
            if hypotheses:
                answer += "\n\nHypothesis assessment:"
                for hypothesis in hypotheses[:5]:
                    status = str(hypothesis.get("status") or "UNVERIFIED").upper()
                    text = hypothesis.get("text") or ""
                    rationale = hypothesis.get("rationale") or ""
                    answer += f"\n- {status}: {text}"
                    if rationale:
                        answer += f" {rationale}"

            limitations = investigation.get("limitations") or {}
            limitation_summary = limitations.get("summary")
            if limitation_summary:
                answer += f"\n\nEvidence status: {limitation_summary}"

            recommendations = investigation.get("recommendations") or []
            if recommendations:
                answer += "\n\nRecommended actions:"
                for recommendation in recommendations[:5]:
                    action = recommendation.get("action_type") or "MONITOR_VELOCITY"
                    priority = recommendation.get("priority") or "PRIMARY"
                    rationale = recommendation.get("rationale") or ""
                    answer += f"\n- {priority}: {action}"
                    if rationale:
                        answer += f" - {rationale}"

            proposal = investigation.get("proposal") or {}
            if proposal:
                answer += "\n\nLLM proposal:"
                answer += f"\n- Type: {proposal.get('type') or 'INVESTIGATE'}"
                if proposal.get("min_spend") is not None:
                    answer += f"\n- Minimum spend: ₹{proposal.get('min_spend')}"
                if proposal.get("cashback_pct") is not None:
                    answer += f"\n- Cashback: {proposal.get('cashback_pct')}%"
                if proposal.get("cashback_cap") is not None:
                    answer += f"\n- Cashback cap: ₹{proposal.get('cashback_cap')}"
                answer += f"\n- Policy: {proposal.get('policy_status') or 'NEEDS_REVIEW'}"
                if proposal.get('policy_reason'):
                    answer += f"\n- Reason: {proposal.get('policy_reason')}"
                answer += "\n- Human approval required: true"

            investigation_trace = investigation.get("investigation_trace") or []
            if investigation_trace:
                answer += "\n\nInvestigation process:"
                for step in investigation_trace:
                    iteration = step.get("iteration")
                    purpose = step.get("purpose") or step.get("decision") or "Investigation step"
                    decision_reason = step.get("decision_reason") or step.get("reason") or ""
                    answer += f"\n- Step {iteration}: {purpose}"
                    if decision_reason:
                        answer += f" — {decision_reason}"

            queries = investigation.get("queries") or []
            return {
                "success": True,
                "error": None,
                "answer": answer,
                "sql": queries[-1].get("sql") if queries else None,
                "records_found": sum(int(q.get("rows_returned") or 0) for q in queries),
                "data": investigation,
                "status": investigation.get("status"),
                "intent": "ADAPTIVE_ALERT_INVESTIGATION",
                "result_highlights": highlights,
                "investigation_trace": investigation_trace,
                "queries_executed": queries,
                "recommendations": recommendations,
                "proposal": proposal,
                "tables_accessed": investigation.get("tables_accessed") or [],
            }

        chat_history: List[ChatMessage] = []
        if history and isinstance(history, list):
            for item in history[-5:]:
                if isinstance(item, dict) and "role" in item and "content" in item:
                    chat_history.append(ChatMessage(role=str(item["role"]), content=str(item["content"])))
                elif isinstance(item, ChatMessage):
                    chat_history.append(item)

        response = self.service.process_question(
            AnalystChatRequest(
                question=cleaned_question,
                history=chat_history,
                report_context=report_context,
            )
        )
        return self._to_legacy_response(response)

    @staticmethod
    def _to_legacy_response(response: AnalystChatResponse) -> Dict[str, Any]:
        answer = response.business_summary
        if response.result_highlights:
            answer += "\n" + "\n".join(f"- {item}" for item in response.result_highlights)
        if response.clarification_options:
            answer += "\n\nPlease choose:\n" + "\n".join(
                f"- {option.label}: {option.value}"
                for option in response.clarification_options
            )
        return {
            "success": response.status != "ERROR",
            "error": response.error_message,
            "answer": answer,
            "sql": response.generated_sql,
            "records_found": response.rows_count,
            "data": response.detailed_data[:20],
            "status": response.status,
            "intent": response.intent,
            "result_highlights": response.result_highlights,
            "data_columns": response.data_columns,
            "tables_accessed": response.tables_accessed,
            "execution_time_ms": response.execution_time_ms,
            "bytes_processed": response.bytes_processed,
            "clarification_question": response.clarification_question,
        }
