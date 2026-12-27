import asyncio
import json
import logging
import signal
import time
from typing import Dict, Any, Optional

import redis.asyncio as aioredis
from langgraph.types import Command
from langgraph.errors import GraphInterrupt

from config.settings import settings
from db.checkpointer import checkpointer_manager
from graph.graph import create_pipeline
from helpers.extractor_helper import compute_confidence_scores
from services.s3_service import s3_service
from services.db_service import db_service
from services.event_publisher import EventPublisher, event_publisher
from utils.observability import (
    HUMAN_REVIEW_ATTEMPTS,
    WORKER_DLQ_TOTAL,
    WORKER_TASK_DURATION,
    WORKER_TASKS_PROCESSED_TOTAL,
    extract_trace_context,
    set_span_attributes,
    setup_worker_telemetry,
    start_span,
)

logger = logging.getLogger("agent_worker.daemon")

class TradeDocWorkerDaemon:
    """Asynchronous worker consuming shipment validation tasks from Redis Streams.
    - Manages LangGraph execution with durable PostgreSQL/Memory checkpoints.
    - Resumes interrupted workflows (HitL human correction and approval).
    - Enforces 3-retry backoff policy and Dead Letter Queue (DLQ) routing.
    """

    def __init__(self):
        self.redis_url = settings.redis_url
        self.stream_name = settings.redis_queue_name
        self.group_name = settings.redis_consumer_group
        self.consumer_name = settings.redis_consumer_name
        self.dlq_stream_name = f"{self.stream_name}_dlq"
        self._running = False
        self._redis: Optional[aioredis.Redis] = None
        self.publisher = event_publisher

    async def _init_consumer_group(self, redis: aioredis.Redis) -> None:
        """Initializes the Redis Streams consumer group if it does not already exist."""
        try:
            await redis.xgroup_create(
                name=self.stream_name,
                groupname=self.group_name,
                id="0",
                mkstream=True
            )
            logger.info("Created consumer group '%s' on stream '%s'.", self.group_name, self.stream_name)
        except Exception as e:
            if "BUSYGROUP" in str(e):
                logger.debug("Consumer group '%s' already exists.", self.group_name)
            else:
                logger.warning("Could not create consumer group (%s). Will attempt to read stream directly.", e)

    async def start(self) -> None:
        """Starts the worker daemon event loop."""
        self._running = True
        logger.info(
            "Starting Trade Document Agent Worker [Queue: %s | Group: %s | Consumer: %s]...",
            self.stream_name, self.group_name, self.consumer_name
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop)
            except NotImplementedError:
                pass

        try:
            self._redis = aioredis.from_url(
                self.redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=3.0
            )
            self.publisher = EventPublisher(redis_client=self._redis)
            await self._init_consumer_group(self._redis)
        except Exception as e:
            logger.error("Failed to connect to Redis at %s: %s", self.redis_url, e)
            logger.info("Worker daemon will idle in polling mode until Redis is online.")

        # Initialize telemetry, checkpointer and run DB migrations ONCE at startup (eliminates ~2min per-task lag)
        setup_worker_telemetry()
        await checkpointer_manager.initialize()

        while self._running:
            try:
                if self._redis is None:
                    await asyncio.sleep(2.0)
                    try:
                        self._redis = aioredis.from_url(
                            self.redis_url,
                            encoding="utf-8",
                            decode_responses=True,
                            socket_connect_timeout=3.0
                        )
                        await self._init_consumer_group(self._redis)
                    except Exception:
                        continue

                entries = await self._redis.xreadgroup(
                    groupname=self.group_name,
                    consumername=self.consumer_name,
                    streams={self.stream_name: ">"},
                    count=1,
                    block=2000
                )

                if not entries:
                    await asyncio.sleep(0.1)
                    continue

                for stream_key, messages in entries:
                    for message_id, raw_data in messages:
                        await self._handle_message(message_id, raw_data)

            except asyncio.CancelledError:
                logger.info("Worker event loop cancelled.")
                break
            except Exception as e:
                logger.error("Unexpected error in worker consumer loop: %s", e)
                await asyncio.sleep(1.0)

        await checkpointer_manager.close()
        logger.info("Worker daemon stopped gracefully.")

    def stop(self) -> None:
        """Signals worker daemon to stop consuming."""
        logger.info("Shutdown signal received. Stopping worker daemon...")
        self._running = False

    async def _handle_message(self, message_id: str, raw_data: Dict[str, Any]) -> None:
        """Parses and executes a single task event."""
        logger.info("Received queue event [ID: %s]", message_id)

        try:
            payload_str = raw_data.get("payload") or raw_data.get("data")
            if payload_str:
                event = json.loads(payload_str)
            else:
                event = raw_data

            shipment_id = event.get("shipment_id")
            event_type = event.get("event_type", "INITIAL_PROCESS")
            retry_count = int(event.get("retry_count", 0))

            logger.info("Processing shipment '%s' (Event: %s, Retry: %d)", shipment_id, event_type, retry_count)
            await self._execute_pipeline(message_id, event)

        except Exception as e:
            logger.exception("Error processing message %s: %s", message_id, e)
            await self._handle_failure(message_id, raw_data, e)

    async def _execute_pipeline(self, message_id: str, event: Dict[str, Any]) -> None:
        """Executes or resumes the LangGraph compliance workflow."""
        shipment_id = event.get("shipment_id")
        run_id = event.get("run_id")
        event_type = event.get("event_type", "INITIAL_PROCESS")
        files = event.get("files", [])
        parent_ctx = extract_trace_context(event.get("traceparent"))
        task_start = time.perf_counter()

        config = {"configurable": {"thread_id": shipment_id}}

        with start_span(
            "worker.execute_pipeline",
            {
                "shipment_id": shipment_id,
                "run_id": run_id,
                "queue.event_type": event_type,
                "queue.message_id": message_id,
                "document.count": len(files),
                "human_review_count": int(event.get("human_review_count", 0)),
            },
            context=parent_ctx,
        ) as root_span:
            try:
                await self._run_pipeline_inner(message_id, event, shipment_id, run_id, event_type, files, config, root_span)
            finally:
                WORKER_TASK_DURATION.labels(event_type=event_type).observe(time.perf_counter() - task_start)

    async def _run_pipeline_inner(
        self,
        message_id: str,
        event: Dict[str, Any],
        shipment_id: Optional[str],
        run_id: Optional[int],
        event_type: str,
        files: list,
        config: Dict[str, Any],
        root_span: Any,
    ) -> None:
        async with checkpointer_manager.get_checkpointer() as checkpointer:
            graph = create_pipeline(checkpointer=checkpointer)

            # Case A: Initial Document Ingestion & Compliance Run
            if event_type in ("INITIAL_PROCESS", "RETRY"):
                logger.info("Streaming document files from S3 for shipment '%s'...", shipment_id)
                await self.publisher.publish(
                    shipment_id=shipment_id,
                    step="download",
                    status="processing",
                    message=f"Streaming {len(files)} trade document(s) from object storage...",
                    run_id=run_id
                )
                s3_start = time.perf_counter()
                file_bytes_map = s3_service.download_shipment_files(files)
                set_span_attributes(root_span, {"s3.download_ms": round((time.perf_counter() - s3_start) * 1000, 1)})

                await db_service.update_run_status(shipment_id, "processing")
                await self.publisher.publish(
                    shipment_id=shipment_id,
                    step="extract",
                    status="extracting",
                    message="Starting multi-document extraction via Gemini Vision...",
                    run_id=run_id,
                    data={"filenames": [f.get("filename") for f in files if f.get("filename")]}
                )

                initial_state = {
                    "shipment_id": shipment_id,
                    "run_id": run_id,
                    "filenames": [f.get("filename") for f in files if f.get("filename")],
                    "files": files,
                    "file_bytes_map": file_bytes_map,
                    "status": "extracting",
                    "extraction_retry_count": 0,
                    "source": event.get("source", "manual_upload"),
                    "email_sender": event.get("email_sender"),
                    "email_metadata": event.get("email_metadata"),
                    "logs": [f"Worker: Task {shipment_id} started on {self.consumer_name}"]
                }

                try:
                    final_state = await graph.ainvoke(initial_state, config=config)
                    _snap = await graph.aget_state(config)
                    if (isinstance(final_state, dict) and final_state.get("__interrupt__")) or (_snap and _snap.next):
                        raise GraphInterrupt(final_state.get("__interrupt__") if isinstance(final_state, dict) else ())

                    logger.info("Pipeline completed successfully for shipment '%s'. Decision: '%s'",
                                shipment_id, final_state.get("decision"))
                    WORKER_TASKS_PROCESSED_TOTAL.labels(event_type=event_type, outcome="completed").inc()
                    set_span_attributes(root_span, {
                        "outcome": "completed",
                        "validation.decision": final_state.get("decision"),
                        "validation.status": final_state.get("status"),
                        "extraction.avg_confidence": final_state.get("avg_confidence"),
                    })

                    await db_service.update_run_outcomes(
                        shipment_id=shipment_id,
                        extracted_data=final_state.get("extracted_data", {}),
                        validation_results=final_state.get("validation_results", {}),
                        decision=final_state.get("decision", "auto_approve"),
                        decision_reason=final_state.get("decision_reason", ""),
                        amendment_draft=final_state.get("amendment_draft"),
                        status=final_state.get("status", "approved"),
                        cross_doc_results=final_state.get("cross_doc_results")
                    )

                    await self.publisher.publish(
                        shipment_id=shipment_id,
                        step="completed",
                        status=final_state.get("status", "approved"),
                        message=f"Compliance check completed. Decision: '{final_state.get('decision')}'.",
                        run_id=run_id,
                        data={
                            "decision": final_state.get("decision"),
                            "decision_reason": final_state.get("decision_reason"),
                            "amendment_draft": final_state.get("amendment_draft"),
                            "avg_confidence": final_state.get("avg_confidence")
                        }
                    )

                except GraphInterrupt as gi:
                    logger.info("Pipeline interrupted for HitL intervention on shipment '%s'. Details: %s",
                                shipment_id, gi.args[0] if gi.args else "")

                    state_snapshot = await graph.aget_state(config)
                    next_nodes = state_snapshot.next if state_snapshot else ()
                    values = state_snapshot.values if state_snapshot else {}

                    pause_status = "pending_correction" if "human_correction" in next_nodes else "pending_review"
                    WORKER_TASKS_PROCESSED_TOTAL.labels(event_type=event_type, outcome=pause_status).inc()
                    set_span_attributes(root_span, {
                        "outcome": pause_status,
                        "hitl.paused_node": "human_correction" if "human_correction" in next_nodes else "human_approval",
                        "validation.decision": values.get("decision"),
                        "extraction.avg_confidence": values.get("avg_confidence"),
                    })
                    if values:
                        await db_service.update_run_outcomes(
                            shipment_id=shipment_id,
                            extracted_data=values.get("extracted_data", {}),
                            validation_results=values.get("validation_results", {}),
                            decision=values.get("decision", "flag_review"),
                            decision_reason=values.get("decision_reason", ""),
                            amendment_draft=values.get("amendment_draft"),
                            status=pause_status,
                            cross_doc_results=values.get("cross_doc_results")
                        )

                    if "human_correction" in next_nodes:
                        await db_service.update_run_status(shipment_id, "pending_correction")
                        await self.publisher.publish(
                            shipment_id=shipment_id,
                            step="human_correction",
                            status="pending_correction",
                            message="Extraction confidence below threshold (0.70). Paused for human operator correction.",
                            run_id=run_id,
                            data={
                                "low_confidence_fields": values.get("low_confidence_fields", []),
                                "avg_confidence": values.get("avg_confidence", 0.0),
                                "extracted_data": values.get("extracted_data", {})
                            }
                        )
                    else:
                        await db_service.update_run_status(shipment_id, "pending_review")
                        await self.publisher.publish(
                            shipment_id=shipment_id,
                            step="human_approval",
                            status="pending_review",
                            message=f"Discrepancies flagged. Paused for auditor review. Decision: '{values.get('decision')}'.",
                            run_id=run_id,
                            data={
                                "decision": values.get("decision"),
                                "decision_reason": values.get("decision_reason"),
                                "amendment_draft": values.get("amendment_draft"),
                                "cross_doc_results": values.get("cross_doc_results")
                            }
                        )

            # Case B: Human Operator Re-runs Validation with Edited Data
            elif event_type == "HUMAN_EDIT_REPROCESS":
                # Pull edited_data from the event (gateway passes it directly)
                human_edits = event.get("edited_data") or {}
                human_review_count = int(event.get("human_review_count", 0)) + 1
                max_human_reviews = int(event.get("max_human_reviews", 3))
                force_escalate = human_review_count >= max_human_reviews

                logger.info(
                    "Human edit re-run for shipment '%s' (attempt %d/%d). force_escalate=%s",
                    shipment_id, human_review_count, max_human_reviews, force_escalate
                )

                # Fetch existing extracted_data from DB and merge human edits on top
                run_record = await db_service.get_run(shipment_id)
                existing_extracted = {}
                if run_record:
                    raw_ex = run_record.get("extracted_data") or {}
                    if isinstance(raw_ex, str):
                        try:
                            raw_ex = json.loads(raw_ex)
                        except Exception:
                            raw_ex = {}
                    existing_extracted = raw_ex

                # Deep-merge: human_edits keys overwrite existing per-doc data
                # Any field supplied by human operator is assigned 100% confidence (1.0)
                merged_extracted = {**existing_extracted}
                if human_edits:
                    for doc_key, doc_val in human_edits.items():
                        if isinstance(doc_val, dict) and isinstance(merged_extracted.get(doc_key), dict):
                            for f_key, f_val in doc_val.items():
                                if isinstance(f_val, dict):
                                    f_val_copy = dict(f_val)
                                    f_val_copy["confidence"] = 1.0
                                    f_val_copy["source_snippet"] = "Human Auditor Override"
                                    merged_extracted[doc_key][f_key] = f_val_copy
                                else:
                                    merged_extracted[doc_key][f_key] = {
                                        "value": f_val,
                                        "confidence": 1.0,
                                        "source_snippet": "Human Auditor Override"
                                    }
                        elif isinstance(doc_val, dict):
                            merged_extracted[doc_key] = {}
                            for f_key, f_val in doc_val.items():
                                if isinstance(f_val, dict):
                                    f_val_copy = dict(f_val)
                                    f_val_copy["confidence"] = 1.0
                                    f_val_copy["source_snippet"] = "Human Auditor Override"
                                    merged_extracted[doc_key][f_key] = f_val_copy
                                else:
                                    merged_extracted[doc_key][f_key] = {
                                        "value": f_val,
                                        "confidence": 1.0,
                                        "source_snippet": "Human Auditor Override"
                                    }
                        else:
                            merged_extracted[doc_key] = {
                                "value": doc_val,
                                "confidence": 1.0,
                                "source_snippet": "Human Auditor Override"
                            }

                # Recalculate confidence scores with human overrides at 100%
                new_avg_conf, new_low_fields = compute_confidence_scores(merged_extracted)

                await self.publisher.publish(
                    shipment_id=shipment_id,
                    step="human_resumed",
                    status="processing",
                    message=f"Human edits received (attempt {human_review_count}/{max_human_reviews}). Re-running validation with 100% confidence overrides...",
                    run_id=run_id,
                    data={
                        "edited_fields": list(human_edits.keys()),
                        "human_review_count": human_review_count,
                        "max_human_reviews": max_human_reviews,
                        "force_escalate": force_escalate,
                        "avg_confidence": new_avg_conf,
                        "low_confidence_fields": new_low_fields
                    }
                )

                # Use a unique thread_id per review attempt so we get a fresh checkpoint
                review_config = {"configurable": {"thread_id": f"{shipment_id}_review_{human_review_count}"}}

                rerun_state = {
                    "shipment_id": shipment_id,
                    "run_id": run_id,
                    "filenames": [f.get("filename") for f in files if f.get("filename")],
                    "files": files,
                    "file_bytes_map": {},          # no re-download; extractor is skipped
                    "extracted_data": merged_extracted,
                    "avg_confidence": new_avg_conf,
                    "low_confidence_fields": new_low_fields,
                    "skip_extraction": True,       # bypass extractor node
                    "human_review_count": human_review_count,
                    "max_human_reviews": max_human_reviews,
                    "force_escalate": force_escalate,
                    "extraction_retry_count": 3,   # treat as exhausted so extract branch never fires
                    "source": event.get("source", "manual_upload"),
                    "logs": [
                        f"Worker: HUMAN_EDIT_REPROCESS attempt {human_review_count}/{max_human_reviews} "
                        f"for shipment {shipment_id} (Overrides at 100% confidence, avg conf: {new_avg_conf:.2f})."
                    ]
                }

                try:
                    final_state = await graph.ainvoke(rerun_state, config=review_config)
                    _snap = await graph.aget_state(review_config)
                    if (isinstance(final_state, dict) and final_state.get("__interrupt__")) or (_snap and _snap.next):
                        raise GraphInterrupt(final_state.get("__interrupt__") if isinstance(final_state, dict) else ())

                    logger.info(
                        "Re-validation completed for shipment '%s'. Decision: '%s'",
                        shipment_id, final_state.get("decision")
                    )

                    final_decision = final_state.get("decision", "auto_approve")
                    final_status = final_state.get("status", "approved")
                    WORKER_TASKS_PROCESSED_TOTAL.labels(event_type=event_type, outcome="completed").inc()
                    HUMAN_REVIEW_ATTEMPTS.observe(human_review_count)
                    set_span_attributes(root_span, {
                        "outcome": "completed",
                        "validation.decision": final_decision,
                        "validation.status": final_status,
                        "human_review_count": human_review_count,
                    })

                    await db_service.update_run_outcomes(
                        shipment_id=shipment_id,
                        extracted_data=final_state.get("extracted_data", {}),
                        validation_results=final_state.get("validation_results", {}),
                        decision=final_decision,
                        decision_reason=final_state.get("decision_reason", ""),
                        amendment_draft=final_state.get("amendment_draft"),
                        status=final_status,
                        cross_doc_results=final_state.get("cross_doc_results"),
                        human_review_count=human_review_count
                    )

                    await self.publisher.publish(
                        shipment_id=shipment_id,
                        step="completed",
                        status=final_status,
                        message=f"Re-validation completed. Decision: '{final_decision}'. Status: '{final_status}'.",
                        run_id=run_id,
                        data={
                            "decision": final_decision,
                            "decision_reason": final_state.get("decision_reason"),
                            "status": final_status,
                            "human_review_count": human_review_count,
                            "max_human_reviews": max_human_reviews
                        }
                    )

                except GraphInterrupt as gi:
                    # Validation still needs human review — count incremented above already
                    interrupt_data = gi.args[0] if gi.args else {}
                    logger.info(
                        "Re-validation paused for HitL (attempt %d/%d) for '%s': %s",
                        human_review_count, max_human_reviews, shipment_id, interrupt_data
                    )
                    WORKER_TASKS_PROCESSED_TOTAL.labels(event_type=event_type, outcome="pending_review").inc()
                    HUMAN_REVIEW_ATTEMPTS.observe(human_review_count)
                    set_span_attributes(root_span, {
                        "outcome": "pending_review",
                        "hitl.paused_node": "human_approval",
                        "human_review_count": human_review_count,
                    })

                    # Persist the new state before sleeping
                    state_snapshot = await graph.aget_state(review_config)
                    values = state_snapshot.values if state_snapshot else {}
                    if values:
                        await db_service.update_run_outcomes(
                            shipment_id=shipment_id,
                            extracted_data=values.get("extracted_data", merged_extracted),
                            validation_results=values.get("validation_results", {}),
                            decision=values.get("decision", "flag_review"),
                            decision_reason=values.get("decision_reason", ""),
                            amendment_draft=values.get("amendment_draft"),
                            status="pending_review",
                            cross_doc_results=values.get("cross_doc_results"),
                            human_review_count=human_review_count
                        )

                    await db_service.update_run_status(shipment_id, "pending_review")
                    await self.publisher.publish(
                        shipment_id=shipment_id,
                        step="human_approval",
                        status="pending_review",
                        message=(
                            f"Re-validation flagged issues again (attempt {human_review_count}/{max_human_reviews}). "
                            "Paused for auditor review."
                        ),
                        run_id=run_id,
                        data={
                            "decision": values.get("decision"),
                            "decision_reason": values.get("decision_reason"),
                            "human_review_count": human_review_count,
                            "max_human_reviews": max_human_reviews,
                            "reviews_remaining": max(0, max_human_reviews - human_review_count)
                        }
                    )

        if self._redis:
            await self._redis.xack(self.stream_name, self.group_name, message_id)
            logger.info("Message %s acknowledged in Redis queue.", message_id)

    async def _handle_failure(self, message_id: str, raw_data: Dict[str, Any], error: Exception) -> None:
        """Handles task failure: retries up to 3 times before pushing to Dead Letter Queue (DLQ)."""
        if not self._redis:
            return

        try:
            payload_str = raw_data.get("payload") or raw_data.get("data")
            event = json.loads(payload_str) if payload_str else dict(raw_data)
        except Exception:
            event = dict(raw_data)

        shipment_id = event.get("shipment_id", "unknown")
        retry_count = int(event.get("retry_count", 0)) + 1
        max_retries = int(event.get("max_retries", 3))

        if retry_count <= max_retries:
            backoff_delay = 2 ** retry_count
            logger.warning(
                "Task '%s' failed (Attempt %d/%d). Retrying in %ds... Error: %s",
                shipment_id, retry_count, max_retries, backoff_delay, error
            )

            await self.publisher.publish(
                shipment_id=shipment_id,
                step="task_retry",
                status="retrying",
                message=f"Pipeline task error: {error}. Backing off for {backoff_delay}s (Attempt {retry_count}/{max_retries}).",
                data={"retry_count": retry_count, "max_retries": max_retries, "error": str(error)}
            )

            event["retry_count"] = retry_count
            event["event_type"] = "RETRY"
            event["last_error"] = str(error)

            await asyncio.sleep(backoff_delay)
            await self._redis.xadd(self.stream_name, {"payload": json.dumps(event)})
            await self._redis.xack(self.stream_name, self.group_name, message_id)

        else:
            logger.error(
                "🚨 Task '%s' failed %d retries. Pushing to Dead Letter Queue '%s'...",
                shipment_id, max_retries, self.dlq_stream_name
            )

            await self.publisher.publish(
                shipment_id=shipment_id,
                step="dlq_exhausted",
                status="failed",
                message=f"Pipeline task failed after {max_retries} attempts. Moved to Dead Letter Queue.",
                data={"final_error": str(error)}
            )

            event["final_error"] = str(error)
            event["status"] = "dlq_exhausted"

            await self._redis.xadd(self.dlq_stream_name, {"payload": json.dumps(event)})
            WORKER_DLQ_TOTAL.inc()
            WORKER_TASKS_PROCESSED_TOTAL.labels(event_type=event.get("event_type", "UNKNOWN"), outcome="dlq").inc()
            await db_service.update_run_status(shipment_id, "failed")
            await self._redis.xack(self.stream_name, self.group_name, message_id)

