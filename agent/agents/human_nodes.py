import logging
from typing import Dict, Any
from langgraph.types import interrupt
from graph.state import PipelineState
from utils.observability import (
    HUMAN_REVIEW_ATTEMPTS,
    REVIEW_CAP_ESCALATIONS_TOTAL,
    start_span,
)

logger = logging.getLogger("agent_worker.human_nodes")

def human_correction_node(state: PipelineState) -> PipelineState:
    """Human-in-the-Loop Node for document field extraction correction.
    Triggered when extraction confidence is low across retries.
    Interrupts execution until the operator supplies corrected field values.
    """
    logs = list(state.get("logs", []))
    shipment_id = state.get("shipment_id", "unknown_shipment")
    low_fields = state.get("low_confidence_fields", [])
    extracted_data = state.get("extracted_data", {})

    logs.append(
        f"Human Correction Node: Low extraction confidence on {low_fields}. "
        "Interrupting workflow for human operator correction..."
    )

    # Suspend execution and persist state checkpoint
    human_input = interrupt({
        "type": "human_correction",
        "shipment_id": shipment_id,
        "low_confidence_fields": low_fields,
        "extracted_data": extracted_data,
        "message": "Please review and correct extracted fields with low confidence."
    })

    # Resumed by operator with corrected field values
    human_edits = human_input if isinstance(human_input, dict) else {}
    logs.append(
        f"Human Correction Node: Received human overrides for fields: {list(human_edits.keys())}. "
        "Resuming workflow into validator agent..."
    )

    return {
        **state,
        "human_correction_data": human_edits,
        "human_correction_required": False,
        "status": "validating",
        "logs": logs
    }

def human_approval_node(state: PipelineState) -> PipelineState:
    """Human-in-the-Loop Node for compliance review and amendment sign-off.

    Implements a 3-attempt cap:
    - On each interrupt, the operator edits fields → worker re-runs validate → route.
    - If the run reaches here again after max_human_reviews attempts, auto-escalate
      without interrupting: cross-doc discrepancy → amendment_request finalized,
      rule mismatch → flag_review finalized. No further human loops.
    """
    logs = list(state.get("logs", []))
    shipment_id = state.get("shipment_id", "unknown_shipment")
    decision = state.get("decision", "flag_review")
    reason = state.get("decision_reason", "")
    draft = state.get("amendment_draft")
    review_count = state.get("human_review_count", 0)
    max_reviews = state.get("max_human_reviews", 3)
    force_escalate = state.get("force_escalate", False)

    # --- Auto-escalate path: cap exhausted, no more interrupts ---
    if force_escalate or review_count >= max_reviews:
        final_decision = "amendment_request"
        final_status = "amendment_required"
        REVIEW_CAP_ESCALATIONS_TOTAL.inc()
        HUMAN_REVIEW_ATTEMPTS.observe(review_count)

        logs.append(
            f"Human Approval Node: Max reviews ({max_reviews}) exhausted after {review_count} attempt(s). "
            f"Auto-escalating to '{final_decision}' (status: '{final_status}') — no further human interrupts."
        )

        with start_span(
            "agent.human_approval.auto_escalate",
            {
                "shipment_id": shipment_id,
                "human_review_count": review_count,
                "max_human_reviews": max_reviews,
                "decision": final_decision,
            },
        ):
            pass

        return {
            **state,
            "decision": final_decision,
            "decision_reason": (
                f"Auto-escalated after {review_count} failed human review attempt(s). "
                f"Original reason: {reason}"
            ),
            "human_approval_required": False,
            "force_escalate": True,
            "status": final_status,
            "logs": logs
        }

    # --- Normal interrupt path ---
    logs.append(
        f"Human Approval Node: Review attempt {review_count + 1}/{max_reviews}. "
        f"Decision is '{decision}'. Interrupting workflow for auditor sign-off..."
    )

    # Suspend execution and persist state checkpoint
    approval_input = interrupt({
        "type": "human_approval",
        "shipment_id": shipment_id,
        "decision": decision,
        "decision_reason": reason,
        "amendment_draft": draft,
        "human_review_count": review_count,
        "max_human_reviews": max_reviews,
        "message": (
            f"Review required (attempt {review_count + 1}/{max_reviews}). "
            f"Current lane: '{decision}'. Edit fields to trigger re-validation."
        )
    })

    # Resumed by auditor with approval sign-off payload
    approval_data = approval_input if isinstance(approval_input, dict) else {}
    final_status = "approved" if approval_data.get("approved") else "amended"

    logs.append(
        f"Human Approval Node: Auditor sign-off received. Final status set to '{final_status}'."
    )

    return {
        **state,
        "human_approval_data": approval_data,
        "human_approval_required": False,
        "status": final_status,
        "logs": logs
    }

def complete_run_node(state: PipelineState) -> PipelineState:
    """Finalization node marking the pipeline run as completed."""
    logs = list(state.get("logs", []))
    decision = state.get("decision", "auto_approve")
    current_status = state.get("status")

    if decision == "auto_approve":
        final_status = "approved"
    else:
        final_status = current_status or "approved"

    logs.append(f"Completion Node: Run completed. Decision: '{decision}', Status: '{final_status}'.")

    return {
        **state,
        "status": final_status,
        "logs": logs
    }
