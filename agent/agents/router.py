import asyncio
import json
import time
from graph.state import PipelineState
from config.llm import get_llm
from config.settings import settings
from schemas.router_schemas import RouterResponse
from prompts.router_prompts import ROUTER_SYSTEM_PROMPT
from helpers.router_agent import decide_lane
from services.event_publisher import event_publisher
from utils.observability import (
    LLM_CALL_DURATION,
    LLM_TOKENS_TOTAL,
    PIPELINE_DECISIONS_TOTAL,
    REVIEW_CAP_ESCALATIONS_TOTAL,
    ROUTER_FALLBACK_TOTAL,
    set_span_attributes,
    start_span,
)

async def router_agent(state: PipelineState) -> PipelineState:
    """Decoupled Router Agent:
    - Runs deterministic compliance lane selection (auto_approve, flag_review, amendment_request).
    - Formulates concise reasoning and draft amendment text with fast deterministic fallback.
    - Decoupled from human approval: leaves execution suspension to the dedicated human approval node.
    - Broadcasts decision events to Redis Pub/Sub for real-time UI tracking.
    """
    logs = list(state.get("logs", []))
    shipment_id = state.get("shipment_id", "unknown")
    run_id = state.get("run_id")

    logs.append("Router Agent: Evaluating compliance validation results...")

    validation_results = state.get("validation_results", {})
    cross_doc_results = state.get("cross_doc_results", {})

    # 1. Deterministic Lane Decision
    decision = decide_lane(validation_results, cross_doc_results)
    logs.append(f"Router Agent: Decided lane '{decision}' based on deterministic rules.")

    # 2. If auto_approved, no amendment drafting is needed
    if decision == "auto_approve":
        reasoning = "All trade documents comply with customer rules and cross-document consistency checks."
        logs.append("Router Agent: Auto-approval granted. No amendment draft needed.")
        PIPELINE_DECISIONS_TOTAL.labels(decision=decision).inc()

        await event_publisher.publish(
            shipment_id=shipment_id,
            step="route_complete",
            status="approved",
            message="Router granted auto-approval. Proceeding to completion.",
            run_id=run_id,
            data={"decision": decision, "reasoning": reasoning}
        )

        return {
            **state,
            "decision": decision,
            "decision_reason": reasoning,
            "amendment_draft": None,
            "human_approval_required": False,
            "status": "approved",
            "logs": logs
        }

    # 3. Formulate instant deterministic reasoning & draft fallback
    discrepancies = cross_doc_results.get("discrepancies", [])
    discrepancy_desc = "; ".join([
        f"{d.get('field', 'field')} mismatch: {', '.join(map(str, d.get('values', [])))}"
        for d in discrepancies
    ])

    rule_issues = []
    for doc, fields_res in validation_results.items():
        if isinstance(fields_res, dict):
            for f, r in fields_res.items():
                if isinstance(r, dict) and r.get("result") == "mismatch":
                    rule_issues.append(f"{f} ({r.get('reason', 'rule violation')})")

    rule_desc = "; ".join(rule_issues)

    # 3b. Check if human review attempts are exhausted
    review_count = state.get("human_review_count", 0)
    max_reviews = state.get("max_human_reviews", 3)
    is_exhausted = state.get("force_escalate", False) or (review_count >= max_reviews)

    if is_exhausted:
        decision = "amendment_request"
        status = "amendment_required"
        reasoning = (
            f"Review attempts exhausted ({review_count}/{max_reviews}). "
            f"Compliance issues unresolved: {discrepancy_desc or rule_desc or 'Validation rule violations'}. "
            "Escalated to amendment request."
        )
        amendment_draft = (
            f"Dear Shipper,\n\n"
            f"After {review_count} review attempts, the following compliance issues remain unresolved: "
            f"{discrepancy_desc or rule_desc or 'conflicting field values'}.\n"
            f"Please issue an amended document packet.\n\n"
            f"Thank you,\nTrade Compliance Team"
        )

        logs.append(
            f"Router Agent: Human review attempts exhausted ({review_count}/{max_reviews}). "
            f"Overriding decision to 'amendment_request' with status 'amendment_required'."
        )
        REVIEW_CAP_ESCALATIONS_TOTAL.inc()
        PIPELINE_DECISIONS_TOTAL.labels(decision=decision).inc()

        await event_publisher.publish(
            shipment_id=shipment_id,
            step="route_complete",
            status="amendment_required",
            message=f"Review attempts exhausted ({review_count}/{max_reviews}). Status set to 'amendment_required'.",
            run_id=run_id,
            data={
                "decision": decision,
                "decision_reason": reasoning,
                "amendment_draft": amendment_draft,
                "human_review_count": review_count,
                "max_human_reviews": max_reviews
            }
        )

        return {
            **state,
            "decision": decision,
            "decision_reason": reasoning,
            "amendment_draft": amendment_draft,
            "human_approval_required": False,
            "force_escalate": True,
            "status": "amendment_required",
            "logs": logs
        }

    if decision == "amendment_request":
        reasoning = f"Cross-document discrepancy detected: {discrepancy_desc or 'Document values do not match across files.'}"
        amendment_draft = f"Dear Shipper,\n\nPlease issue an amended document packet correcting the following discrepancy: {discrepancy_desc or 'conflicting field values'}.\n\nThank you,\nTrade Compliance Team"
    else:
        reasoning = f"Policy violation detected: {rule_desc or 'Field values conflict with customer compliance rules.'}"
        amendment_draft = f"Dear Shipper,\n\nThe following items do not comply with shipping policy: {rule_desc or 'unauthorized values'}.\n\nThank you,\nTrade Compliance Team"

    # Optional fast LLM enhancement (bounded by 2.5-second timeout to prevent API hangs)
    with start_span(
        "agent.route",
        {
            "shipment_id": shipment_id,
            "run_id": run_id,
            "routing.decision": decision,
            "routing.human_review_count": review_count,
            "routing.force_escalate": False,
        },
    ) as span:
        llm_start = time.perf_counter()
        try:
            llm = get_llm()
            prompt = f"""
            Pre-selected decision: {decision}
            Validation Results: {json.dumps(validation_results, indent=2)}
            Cross-Doc Results: {json.dumps(cross_doc_results, indent=2)}
            Write concise reasoning and amendment draft. Output JSON: {{"reasoning": "...", "amendment_draft": "..."}}
            """
            async def _call_llm():
                res = await asyncio.to_thread(llm.invoke, [{"role": "user", "content": prompt}])
                usage_meta = getattr(res, "usage_metadata", None) or {}
                if isinstance(usage_meta, dict):
                    in_tok = int(usage_meta.get("input_tokens") or 0)
                    out_tok = int(usage_meta.get("output_tokens") or 0)
                    if in_tok:
                        LLM_TOKENS_TOTAL.labels(
                            provider=settings.default_llm_provider, model=settings.gemini_model, token_type="input"
                        ).inc(in_tok)
                    if out_tok:
                        LLM_TOKENS_TOTAL.labels(
                            provider=settings.default_llm_provider, model=settings.gemini_model, token_type="output"
                        ).inc(out_tok)
                    set_span_attributes(span, {"llm.input_tokens": in_tok, "llm.output_tokens": out_tok})
                content = res.content.strip()
                if content.startswith("```"):
                    content = content.replace("```json", "", 1).replace("```", "").strip()
                return json.loads(content)

            parsed_llm = await asyncio.wait_for(_call_llm(), timeout=2.5)
            reasoning = parsed_llm.get("reasoning", reasoning)
            amendment_draft = parsed_llm.get("amendment_draft", amendment_draft)
            logs.append("Router Agent: LLM formulated enhanced reasoning.")
            LLM_CALL_DURATION.labels(
                provider=settings.default_llm_provider, model=settings.gemini_model, stage="route"
            ).observe(time.perf_counter() - llm_start)
        except Exception as e_llm:
            err_name = type(e_llm).__name__
            ROUTER_FALLBACK_TOTAL.labels(reason=err_name).inc()
            set_span_attributes(span, {"routing.fallback_reason": err_name})
            logs.append(f"Router Agent: Using deterministic draft ({err_name}).")

    PIPELINE_DECISIONS_TOTAL.labels(decision=decision).inc()
    logs.append(f"Router Agent: Finished lane '{decision}'. Routing to separate Human Approval Node.")

    await event_publisher.publish(
        shipment_id=shipment_id,
        step="route_complete",
        status="pending_approval",
        message=f"Router selected lane '{decision}'. Routing to Human Approval node.",
        run_id=run_id,
        data={
            "decision": decision,
            "decision_reason": reasoning,
            "amendment_draft": amendment_draft
        }
    )

    return {
        **state,
        "decision": decision,
        "decision_reason": reasoning,
        "amendment_draft": amendment_draft,
        "human_approval_required": True,
        "status": "pending_approval",
        "logs": logs
    }
