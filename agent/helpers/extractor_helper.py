import json
import logging
import time
from typing import Tuple, Dict, Any, List, Optional

from google import genai
from google.genai import types
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception,
    before_sleep_log,
)

from prompts.extractor_prompts import EXTRACTOR_SYSTEM_PROMPT
from schemas.extractor_schemas import TradeDocumentExtraction
from utils.observability import (
    LLM_CALL_DURATION,
    LLM_TOKENS_TOTAL,
    set_span_attributes,
    start_span,
)

logger = logging.getLogger("agent_worker.extractor_helper")

FIELDS_TO_EXTRACT = [
    "consignee_name", "hs_code", "port_of_loading", "port_of_discharge",
    "incoterms", "description_of_goods", "gross_weight", "invoice_number"
]


def _is_retryable(exc: BaseException) -> bool:
    """Retry on transient 503 (overloaded) and per-minute 429 errors from Gemini.
    Fails fast on exhausted daily quota errors so evals/workers don't stall.
    """
    msg = str(exc).lower()
    if any(daily in msg for daily in ("generaterequestsperday", "per day", "perday", "daily limit")):
        logger.warning("Daily Gemini quota exhausted; skipping tenacity retries.")
        return False
    return any(code in msg for code in ("503", "429", "unavailable", "resource_exhausted", "rate"))


@retry(
    retry=retry_if_exception(_is_retryable),
    wait=wait_exponential(multiplier=2, min=4, max=60),
    stop=stop_after_attempt(4),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _call_gemini(
    client: genai.Client,
    model_name: str,
    file_bytes: bytes,
    mime_type: str,
    prompt_text: str,
    temperature: float,
    usage_out: Optional[Dict[str, int]] = None,
) -> str:
    """Makes the Gemini API call with automatic retry on transient errors."""
    response = client.models.generate_content(
        model=model_name,
        contents=[
            types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
            prompt_text,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=TradeDocumentExtraction,
            temperature=temperature,
        ),
    )
    usage = getattr(response, "usage_metadata", None)
    if usage is not None:
        in_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        if usage_out is not None:
            usage_out["input_tokens"] = usage_out.get("input_tokens", 0) + in_tokens
            usage_out["output_tokens"] = usage_out.get("output_tokens", 0) + out_tokens
    return response.text.strip()


def extract_single_file(
    file_bytes: bytes,
    filename: str,
    client: genai.Client,
    model_name: str,
    retry_count: int = 0,
    focus_fields: Optional[List[str]] = None,
    usage_collector: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, Any], str]:
    """Gemini Vision extraction with tenacity retry on 503/429 errors."""
    call_start = time.perf_counter()
    usage_out: Dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
    try:
        mime_type = "application/pdf"
        lower = filename.lower()
        if lower.endswith(".png"):
            mime_type = "image/png"
        elif lower.endswith((".jpg", ".jpeg")):
            mime_type = "image/jpeg"

        prompt_text = EXTRACTOR_SYSTEM_PROMPT
        if retry_count > 0 and focus_fields:
            prompt_text += (
                f"\n\n[RETRY ATTEMPT {retry_count}] "
                f"Previous extraction scored low confidence on: {', '.join(focus_fields)}. "
                "Examine headers, footers, stamps, and tabular sections carefully for these fields."
            )

        temperature = 0.1 if retry_count == 0 else 0.2
        logger.info("Extractor: Sending '%s' to Gemini (attempt %d)...", filename, retry_count + 1)

        with start_span(
            "llm.extract_document",
            {
                "llm.provider": "gemini",
                "llm.model": model_name,
                "document.filename": filename,
                "document.mime_type": mime_type,
                "document.size_bytes": len(file_bytes),
                "extraction.retry_count": retry_count,
            },
        ) as span:
            content = _call_gemini(
                client, model_name, file_bytes, mime_type, prompt_text, temperature, usage_out=usage_out
            )
            duration = time.perf_counter() - call_start
            LLM_CALL_DURATION.labels(provider="gemini", model=model_name, stage="extract").observe(duration)
            if usage_out["input_tokens"]:
                LLM_TOKENS_TOTAL.labels(provider="gemini", model=model_name, token_type="input").inc(usage_out["input_tokens"])
            if usage_out["output_tokens"]:
                LLM_TOKENS_TOTAL.labels(provider="gemini", model=model_name, token_type="output").inc(usage_out["output_tokens"])
            set_span_attributes(span, {
                "llm.latency_ms": round(duration * 1000, 1),
                "llm.input_tokens": usage_out["input_tokens"],
                "llm.output_tokens": usage_out["output_tokens"],
            })
            if usage_collector is not None:
                usage_collector["input_tokens"] = usage_collector.get("input_tokens", 0) + usage_out["input_tokens"]
                usage_collector["output_tokens"] = usage_collector.get("output_tokens", 0) + usage_out["output_tokens"]
                usage_collector["latency_seconds"] = round(
                    usage_collector.get("latency_seconds", 0.0) + duration, 3
                )

        if content.startswith("```"):
            content = content.replace("```json", "", 1).replace("```", "").strip()

        file_data = json.loads(content)
        return (
            filename,
            file_data,
            f"Extractor Agent: Extraction succeeded for {filename} (Attempt {retry_count + 1}).",
        )

    except Exception as e:
        duration = time.perf_counter() - call_start
        LLM_CALL_DURATION.labels(provider="gemini", model=model_name, stage="extract_error").observe(duration)
        logger.error(
            "Extraction failed for '%s' (attempt %d): %s",
            filename, retry_count + 1, e, exc_info=True,
        )
        fallback = {
            f: {"value": None, "confidence": 0.0, "source_snippet": None}
            for f in FIELDS_TO_EXTRACT
        }
        fallback["extraction_warnings"] = [f"Extraction failed: {str(e)}"]
        return (
            filename,
            fallback,
            f"Extractor Agent: Extraction FAILED for {filename} — {type(e).__name__}: {str(e)}",
        )


def compute_confidence_scores(
    extracted_data: Dict[str, Any],
) -> Tuple[float, List[str]]:
    """Calculates average confidence and identifies low-confidence fields across all documents."""
    total_score = 0.0
    field_count = 0
    low_confidence_fields = set()

    for doc_name, doc_fields in extracted_data.items():
        for field in FIELDS_TO_EXTRACT:
            f_data = doc_fields.get(field) or {}
            conf = float(f_data.get("confidence", 0.0))
            val = f_data.get("value")

            total_score += conf
            field_count += 1

            if conf < 0.70 or val is None:
                low_confidence_fields.add(field)

    avg_conf = (total_score / field_count) if field_count > 0 else 0.0
    return round(avg_conf, 3), sorted(list(low_confidence_fields))
