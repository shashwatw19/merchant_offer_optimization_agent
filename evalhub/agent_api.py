import sys
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"

sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SRC_ROOT))

from fastapi import FastAPI, HTTPException
from google.cloud import bigquery
from pydantic import BaseModel

from agents.agent import process_alert_async
import core.bigquery_client as bq_client
from core.config import get_config


app = FastAPI(title="Merchant Offer Optimization Agent")


class AgentInput(BaseModel):
    alert_id: str


class AgentRequest(BaseModel):
    input: AgentInput | Dict[str, Any]


def fetch_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    config = get_config()
    table = (
        f"`{config.gcp.project_id}.{config.gcp.gold_dataset}.alerts`"
    )

    sql = f"""
    SELECT
        alert_id,
        campaign_id,
        merchant_id,
        rule_id,
        metric_name,
        metric_value,
        threshold_value,
        status,
        created_at
    FROM {table}
    WHERE alert_id = @alert_id
    LIMIT 1
    """

    parameters = [
        bigquery.ScalarQueryParameter(
            "alert_id",
            "STRING",
            alert_id,
        )
    ]

    rows = bq_client.execute_query(sql, parameters=parameters)
    return rows[0] if rows else None


@app.post("/investigate")
async def investigate(request: AgentRequest) -> Dict[str, Any]:
    if isinstance(request.input, dict):
        alert_id = request.input.get("alert_id")
    else:
        alert_id = request.input.alert_id

    if not alert_id:
        raise HTTPException(
            status_code=400,
            detail="agent_input.alert_id is required",
        )

    alert = fetch_alert(alert_id)

    if alert is None:
        return {
            "output": {
                "alert_id": alert_id,
                "campaign_id": None,
                "alert_found": False,
                "status": "INCONCLUSIVE",
                "summary": f"Alert {alert_id} was not found in BigQuery.",
                "findings": [],
                "hypotheses": [],
                "evidence": [],
                "recommendations": [],
                "root_cause": "The requested alert record is unavailable.",
                "evidence_gaps": [
                    "Alert record",
                    "Campaign identifier",
                    "Campaign performance",
                ],
                "proposal": None,
                "simulation_type": "HISTORICAL_REPLAY",
                "future_incremental_spend": None,
                "human_approval_required": True,
            }
        }

    result = await process_alert_async(alert)

    if not result["success"]:
        raise HTTPException(
            status_code=500,
            detail=result.get("error", "Agent investigation failed"),
        )

    return {"output": result["report"]}


@app.get("/health")
async def health() -> Dict[str, str]:
    return {"status": "healthy"}