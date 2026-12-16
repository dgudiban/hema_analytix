"""AI-assisted transcription of biomarker rows from raw PDF text.

The rule-based parser (parse_service) assumes the value sits right after the
biomarker name on one line. Real lab tables (e.g. the Sterling Accuris layout
in test2.pdf) print columns as Test | Result | Unit | Reference | Method,
which PyMuPDF flattens column-by-column and scrambles — hand-written regexes
cannot reassemble that reliably.

This module asks an LLM (Groq free tier, same backend as chat) to *transcribe*
each numeric row back into structured form. The LLM only copies printed facts
(test name, numeric value, unit, reference range, lab flag) — it never decides
status, never calculates, never diagnoses. Mapping a transcribed name to our
biomarker spec and low/high classification stay in deterministic code
(parse_service.match_biomarker / normalize_service / analysis_service),
exactly as before.

Anti-hallucination guards:
- every transcribed value must appear verbatim in the source chunk text,
- transcribed names are mapped to the spec by deterministic exact matching,
  never by the LLM — unmapped names are dropped,
- a chunk that fails even after long-backoff retries is parsed with
  parse_service.parse_text for that chunk only, so a rate-limited chunk never
  silently drops its rows; the whole-text rule fallback applies only when AI
  yields nothing at all.
- module-level last_run records each run's chunk outcome
  (chunks/ai_chunks/failed_chunks/fail_reasons) and is surfaced in the
  analyze API response as extraction_detail, so partial runs on the deployed
  Space can be diagnosed without server logs.
"""
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.services import llm_client, parse_service

logger = logging.getLogger(__name__)

# ~1.5k tokens per chunk: small enough that the model stays precise and a
# row-dense chunk's JSON fits comfortably in the output cap.
CHUNK_CHARS = 4500
MAX_ROWS_PER_CHUNK = 120
# Pacing is PER MODEL, not between chunks: Groq's free-tier TPM budget
# (~8k) applies per model, and ~3.7k input+output tokens per chunk / 30s
# ~= 7.4k TPM fits inside it. Two workers pinned to different models can
# therefore run in parallel while each bucket keeps its 30s cadence —
# roughly halving wall time for a long report instead of serializing every
# chunk through one bucket.
MODEL_PACING_SECONDS = 30
# Transcription needs no 120B-scale reasoning, so 20b is the primary bucket
# (its own 200k/day quota pool); 120b is the fallback. Chunks alternate
# their primary so both buckets share the work.
_MODEL_PREFERENCE = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
_model_locks: dict[str, threading.Lock] = {}
_model_last_call: dict[str, float] = {}
_model_state_lock = threading.Lock()


def _wait_for_model_pacing(model: str) -> None:
    """Block until MODEL_PACING_SECONDS have passed since this model's last call.

    Each model gets its own lock, so the two buckets proceed in parallel
    while neither is ever called faster than its TPM budget allows.
    """
    with _model_state_lock:
        lock = _model_locks.setdefault(model, threading.Lock())
    with lock:
        now = time.monotonic()
        wait = MODEL_PACING_SECONDS - (now - _model_last_call.get(model, 0.0))
        if wait > 0:
            time.sleep(wait)
        _model_last_call[model] = time.monotonic()
# Dense chunks (CBC + metabolic panels) can exceed 1k tokens of JSON; a
# truncated reply parses as bad_json and loses the whole chunk, so the cap
# leaves real headroom while the smaller chunks keep TPM burn flat.
EXTRACTION_MAX_TOKENS = 1600
# Rate-limited chunks are retried with backoff: Groq's TPM window slides over
# 60s, so 20s + 40s of backoff fully clears a hot window. Kept short on
# purpose: a disconnected client does not stop the server, so long backoffs
# across repeated analyze attempts pile up into a self-inflicted retry storm
# and push the request past the ~4-5 min ingress timeout — a fast, honest
# partial (with fail_reasons in extraction_detail) beats a dead connection.
_CHUNK_RETRY_DELAYS = (20, 40)
# Extra waits when the failure is a rate limit: the per-minute token window
# needs longer to reset when both model buckets are hot.
_RATE_LIMIT_EXTRA_DELAYS = (70, 110)

# Diagnostic of the most recent extract() call, surfaced in the analyze API
# response as extraction_detail so a partial run on the deployed Space can be
# diagnosed (how many chunks failed and why) without access to server logs.
last_run: dict = {}

_SYSTEM = (
    "You are a precise medical lab data transcriber. You copy printed facts "
    "from blood report text into JSON. You never invent, round, compute, "
    "interpret, or diagnose."
)

_PROMPT_TEMPLATE = """Transcribe every biomarker result row from the lab report text below into JSON.

Rules (follow strictly):
- Output ONLY a JSON object: {{"rows": [{{"test": "...", "value": <number>, "unit": "...", "ref_low": <number or null>, "ref_high": <number or null>, "flag": "..." or null}}]}}
- One entry per numeric result row. Skip headers, footers, method names, doctor names, patient info, interpretation paragraphs, and any row without a numeric result.
- "test": the test name as printed. If it clearly matches one of these canonical names, use the canonical name exactly: {names}
- "value": the result number exactly as printed (do not round, do not convert units). The value is the measured result, never a number copied from the reference range — e.g. if the row shows ref "187 - 833" and result "< 148", the value is 148, not 187.
- "unit": the unit as printed (e.g. "g/dL", "mg/dL", "/cmm", "million/cmm", "%", "pg", "fL", "mmol/L", "U/L", "ng/mL", "pg/mL", "micromol/L", "IU/mL", "S/Co"). If no unit is printed, use null.
- "ref_low"/"ref_high": the printed reference range bounds as numbers. For ranges like "13.0 - 16.5" use ref_low 13.0, ref_high 16.5. For "<200" use ref_low null, ref_high 200. For ">60" use ref_low 60, ref_high null. For descriptive ranges (e.g. "Desirable: <200", "Up to 5.0", "Non Reactive: <1.0") use the numeric bound that applies. If a range is printed as multiple bands, report the band labeled Optimal, Normal, Desirable, Sufficient, or Sufficiency — the healthiest target — and ignore deficiency/insufficiency/borderline/high bands. Examples: for "Optimal: <100 / Near optimal: 100-129 / Borderline: 130-159" use ref_low null, ref_high 100; for "Deficiency: <10 / Insufficiency: 10-30 / Sufficiency: 30-100" use ref_low 30, ref_high 100; for "Normal: <150 / Borderline: 150-199 / High: 200-499" use ref_low null, ref_high 150. If no numeric range is printed, use null for both.
- "flag": the lab's own printed flag for the row (e.g. "H", "L", "Low", "High", "Borderline", "Normal") or null if none is printed. Never derive a flag yourself.
- The text may list columns in any order (e.g. Test, Unit, Reference, Method, Result). Read each row as a whole and associate the result number with its test correctly.
- The text may also be flattened so one result row is spread over consecutive lines: test name on one line, then the flag, unit, reference range, and value each on their own line. Gather all lines belonging to one test before transcribing — a bare range line like "187 - 833" belongs to the nearest test name above it, and a value line like "< 148" belongs to that same test. Never attach a bare range or value line to a different test.
- Never invent a row that is not in the text. Never output a test you are unsure about.

Report text:
{text}
"""


def _chunk_text(text: str) -> list[str]:
    """Split on line boundaries so a chunk never cuts a row in half."""
    lines = text.splitlines()
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        current.append(line)
        size += len(line) + 1
        if size >= CHUNK_CHARS:
            chunks.append("\n".join(current))
            current, size = [], 0
    if current:
        chunks.append("\n".join(current))
    return chunks


def _extract_json(raw: str) -> dict | None:
    """Pull the first JSON object/array out of possibly fenced model output."""
    cleaned = re.sub(r"```(?:json)?", "", raw or "").strip()
    start = min(
        (i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0),
        default=-1,
    )
    if start < 0:
        return None
    try:
        return json.loads(cleaned[start:])
    except json.JSONDecodeError:
        # Try trimming trailing junk after the last closing brace/bracket.
        end = max(cleaned.rfind("}"), cleaned.rfind("]"))
        if end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                return None
        return None


# Glyphs fax-scan OCR swaps inside printed numbers ("328" -> "32B",
# "138" -> "l38", "10.9" -> "1O.9"). Applied only to tokens that already
# look numeric, so ordinary words can never manufacture a value.
_DIGIT_CONFUSABLES = str.maketrans(
    {"O": "0", "o": "0", "l": "1", "I": "1", "|": "1", "S": "5",
     "B": "8", "Z": "2", "G": "6", "q": "9"}
)


def _normalized_numeric_tokens(text: str) -> str:
    """Compact string of the text's numeric-looking tokens, OCR-normalized.

    A token qualifies when it contains at least one real digit and, after
    confusable mapping, consists only of digits and decimal points.
    Thousands separators are stripped ("10,570" -> "10570") and a decimal
    comma becomes a point ("10,9" -> "10.9").
    """
    out: list[str] = []
    for tok in re.findall(r"[A-Za-z0-9.,|]+", text):
        if not any(c.isdigit() for c in tok):
            continue
        norm = tok.translate(_DIGIT_CONFUSABLES)
        if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", norm):
            norm = norm.replace(",", "")
        elif re.fullmatch(r"\d+,\d{1,2}", norm):
            norm = norm.replace(",", ".")
        if re.fullmatch(r"\d+(\.\d+)?", norm):
            out.append(norm)
    return "".join(out)


def _value_in_text(value: float, text: str) -> bool:
    """Anti-hallucination guard: the transcribed number must be printed.

    Accepts the value verbatim, its digits alone (for "< 148" style prints),
    thousands-separated prints, and prints whose digits OCR garbled into
    confusable glyphs — the number must still be on the page, modulo glyph
    confusion, so an invented value still fails.
    """
    compact = re.sub(r"\s+", "", text)
    candidates = {repr(value), f"{value:g}"}
    digits = re.sub(r"[^\d.]", "", f"{value:g}")
    if digits:
        candidates.add(digits)
    for cand in candidates:
        if cand in text or cand in compact:
            return True
    if digits and digits in compact.replace(",", ""):
        return True
    normalized = _normalized_numeric_tokens(text)
    return any(cand in normalized for cand in candidates if cand)


def _to_float(raw) -> float | None:
    try:
        # Values may print with a comparison operator ("< 148"); keep digits.
        v = float(re.sub(r"[<>\u2264\u2265~=\s]", "", str(raw).replace(",", "")))
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None  # reject NaN/inf


# Units the model spells out that we normalize to the spec's printed form.
_UNIT_ALIASES = {
    "micro g/dl": "\u00b5g/dL",
    "microg/dl": "\u00b5g/dL",
    "ug/dl": "\u00b5g/dL",
    "uiu/ml": "\u00b5IU/mL",
    "micromol/l": "\u00b5mol/L",
}


def _validate_row(row: dict, chunk: str, spec: list[dict]) -> dict | None:
    value = _to_float(row.get("value"))
    if value is None:
        return None
    if not _value_in_text(value, chunk):
        logger.warning("AI row dropped (value not in source text): %r", row)
        return None
    bm = parse_service.match_biomarker(str(row.get("test") or ""), spec)
    if bm is None:
        return None  # name not in our spec — same as the rule parser
    unit = str(row.get("unit") or "").strip()[:24] or bm["typical_units"]
    unit = _UNIT_ALIASES.get(unit.lower(), unit)
    ref_low = _to_float(row.get("ref_low"))
    ref_high = _to_float(row.get("ref_high"))
    flag_raw = str(row.get("flag") or "").strip().strip("()").strip()
    flag = None
    if flag_raw:
        low = flag_raw.lower()
        if low in ("h", "high", "+"):
            flag = "High"
        elif low in ("l", "low", "-"):
            flag = "Low"
        elif "border" in low:
            flag = "Borderline"
        elif "normal" in low:
            flag = "Normal"
        else:
            flag = flag_raw[:24]
    return {
        "biomarker_id": bm["biomarker_id"],
        "standard_name": bm["standard_name"],
        "original_name": str(row.get("test") or "").strip()[:80],
        "value": value,
        "unit": unit,
        "ref_low": ref_low,
        "ref_high": ref_high,
        "flag": flag,
    }


def _is_rate_limit(reason: str | None) -> bool:
    """True for free-tier rate-limit failures (transient, worth waiting out)."""
    return bool(reason) and "429" in reason


def _retry_after_hint() -> float | None:
    """Seconds the provider asked us to wait, from its 429 message.

    Groq's body says e.g. "Please try again in 12.34s" or "in 1m2.3s".
    Honoring the hint beats fixed backoff: too short wastes quota on
    doomed retries, too long stalls the upload.
    """
    err = getattr(llm_client, "last_error", None) or ""
    m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", err)
    if not m:
        return None
    return int(m.group(1) or 0) * 60 + float(m.group(2))


def _complete_with_retry(
    prompt: str, retry: bool, model_order: list[str] | None = None
) -> tuple[str | None, str | None]:
    """Call the LLM, retrying silent failures (incl. TPM rate limits).

    The client surfaces every backend failure as (None, None), so retries are
    bounded and back off long enough for the per-minute token window to reset.
    Rate-limit failures get two extra, longer waits: both model buckets can
    be hot at once after back-to-back uploads, and 20s/40s may not outlast
    the window. With retry=False a single attempt is made (used once an
    earlier chunk has already proven the backend unreachable — the remaining
    chunks then fail fast instead of each burning minutes of backoff).

    The first attempt is paced per primary model (see _wait_for_model_pacing);
    retries already sleep 20s/40s, so they are not gated again.
    """
    order = model_order or _MODEL_PREFERENCE
    _wait_for_model_pacing(order[0])
    delays = [0, *_CHUNK_RETRY_DELAYS] if retry else [0]
    attempt = 0
    while attempt < len(delays):
        wait = delays[attempt]
        attempt += 1
        if wait:
            hint = _retry_after_hint()
            if hint is not None:
                wait = min(max(wait, hint + 2), 150)
            logger.warning(
                "AI extraction: chunk attempt %d failed; retrying in %ds",
                attempt - 1,
                wait,
            )
            time.sleep(wait)
        text, model = llm_client.complete(
            prompt,
            _SYSTEM,
            max_tokens=EXTRACTION_MAX_TOKENS,
            model_order=order,
        )
        if text:
            return text, model
        if (
            retry
            and attempt == len(delays)
            and len(delays) == 1 + len(_CHUNK_RETRY_DELAYS)
            and _is_rate_limit(getattr(llm_client, "last_error", None))
        ):
            delays.extend(_RATE_LIMIT_EXTRA_DELAYS)
    return None, None


def _transcribe_chunk(
    chunk: str, spec: list[dict], retry: bool = True,
    model_order: list[str] | None = None,
) -> tuple[list[dict], bool, str | None]:
    """Transcribe one chunk. Returns (rows, failed, fail_reason).

    failed=True means the chunk could not be transcribed even after retries;
    the caller falls back to the rule parser for that chunk so its rows are
    never silently dropped. fail_reason is a short tag like "groq:http_429"
    (or "bad_json" when the model reply could not be parsed).
    """
    names = ", ".join(bm["standard_name"] for bm in spec)
    prompt = _PROMPT_TEMPLATE.format(names=names, text=chunk[: CHUNK_CHARS + 500])
    text, model = _complete_with_retry(prompt, retry, model_order)
    if not text:
        reason = getattr(llm_client, "last_error", None) or "unknown"
        logger.warning("AI extraction: chunk failed after retries (%s)", reason)
        return [], True, reason
    data = _extract_json(text)
    if not data:
        # One fresh sample: an unparseable reply is usually a one-off glitch,
        # and a single extra call is cheaper than losing the whole chunk.
        logger.warning("AI extraction: unparseable JSON from %s; resampling once", model)
        text, model = _complete_with_retry(prompt, False, model_order)
        data = _extract_json(text) if text else None
    if not data:
        logger.warning("AI extraction: chunk still unparseable after resample")
        return [], True, "bad_json"
    rows = data.get("rows") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return [], True, "bad_json"
    out: list[dict] = []
    for row in rows[:MAX_ROWS_PER_CHUNK]:
        if not isinstance(row, dict):
            continue
        valid = _validate_row(row, chunk, spec)
        if valid is not None:
            out.append(valid)
    return out, False, None


def ai_enabled() -> bool:
    return os.environ.get("AI_EXTRACTION", "on").lower() not in (
        "0",
        "off",
        "no",
        "false",
    )


def extract(text: str, spec: list[dict]) -> tuple[list[dict], str]:
    """Extract biomarker rows, preferring AI transcription.

    Returns (rows, source) where source is "ai" or "rules". Every chunk is
    transcribed by the LLM; a chunk that still fails after retries is parsed
    with the deterministic rule parser instead, so a rate-limited chunk can
    never silently drop its rows. The whole-text rule fallback is used only
    when AI is disabled, unavailable for every chunk, or yields nothing at all.

    Module-level last_run records the outcome of the latest call
    ({"chunks", "ai_chunks", "failed_chunks", "fail_reasons"}) for the
    analyze API response.
    """
    global last_run
    if ai_enabled() and text and text.strip():
        try:
            chunks = _chunk_text(text)
            # Two workers, each pinned to a different model bucket: chunk i
            # prefers model i%2, so the 20b and 120b TPM budgets are spent in
            # parallel while each bucket keeps its own 30s cadence (enforced
            # by _wait_for_model_pacing). A chunk that fails after retries
            # sets backend_dead so later chunks fail fast to the rule parser
            # instead of each burning minutes of backoff — except bad_json
            # (a per-chunk content problem) and rate limits (transient: the
            # window resets, so later chunks keep their full retries instead
            # of one hot minute poisoning the whole report).
            backend_dead = threading.Event()

            def work(i: int, chunk: str) -> tuple[list[dict], bool, str | None]:
                order = (
                    _MODEL_PREFERENCE
                    if i % 2 == 0
                    else list(reversed(_MODEL_PREFERENCE))
                )
                try:
                    rows, failed, reason = _transcribe_chunk(
                        chunk, spec, retry=not backend_dead.is_set(),
                        model_order=order,
                    )
                except Exception:
                    logger.exception("AI extraction: chunk %d raised", i)
                    rows, failed, reason = [], True, "exception"
                if failed:
                    if reason != "bad_json" and not _is_rate_limit(reason):
                        backend_dead.set()
                    return (
                        parse_service.parse_text(chunk, spec),
                        True,
                        reason or "unknown",
                    )
                return rows, False, None

            results: list[tuple[list[dict], bool, str | None]] = []
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(lambda t: work(*t), enumerate(chunks))
                )
            merged: dict[str, dict] = {}
            ai_rows = 0
            ai_chunks = 0
            failed_chunks = 0
            fail_reasons: list[str] = []
            for rows, failed, reason in results:
                if failed:
                    failed_chunks += 1
                    fail_reasons.append(reason or "unknown")
                else:
                    ai_chunks += 1
                for row in rows:
                    if row["biomarker_id"] not in merged:
                        merged[row["biomarker_id"]] = row
                        if not failed:
                            ai_rows += 1
            # Deterministic supplement: the LLM occasionally skips a row it
            # is unsure about (the prompt tells it to), and a skipped row
            # used to vanish. Run the rule parser over the whole text and
            # add judgeable rows (printed range or lab flag) for biomarkers
            # the AI path missed. AI rows always win; this only fills gaps,
            # at zero API cost.
            supplemented = 0
            if merged:
                for row in parse_service.parse_text(text, spec):
                    if row["biomarker_id"] in merged:
                        continue
                    if (
                        row.get("ref_low") is None
                        and row.get("ref_high") is None
                        and not row.get("flag")
                    ):
                        continue
                    merged[row["biomarker_id"]] = row
                    supplemented += 1
            last_run = {
                "chunks": len(chunks),
                "ai_chunks": ai_chunks,
                "failed_chunks": failed_chunks,
                "fail_reasons": fail_reasons,
                "supplemented_rows": supplemented,
            }
            if merged:
                if failed_chunks:
                    logger.warning(
                        "AI extraction: %d/%d chunk(s) failed after retries "
                        "(%s); rule parser covered those chunks",
                        failed_chunks,
                        len(chunks),
                        ", ".join(fail_reasons),
                    )
                ordered = [
                    merged[bm["biomarker_id"]]
                    for bm in spec
                    if bm["biomarker_id"] in merged
                ]
                logger.info("AI extraction: %d biomarker(s)", len(ordered))
                return ordered, "ai" if ai_rows else "rules"
            logger.warning("AI extraction returned no rows; using rule parser")
            last_run["note"] = "ai_returned_no_rows"
        except Exception:
            logger.exception("AI extraction failed; using rule parser")
            last_run = {
                "chunks": 0,
                "ai_chunks": 0,
                "failed_chunks": 0,
                "fail_reasons": [],
                "supplemented_rows": 0,
                "note": "exception",
            }
    else:
        last_run = {
            "chunks": 0,
            "ai_chunks": 0,
            "failed_chunks": 0,
            "fail_reasons": [],
            "supplemented_rows": 0,
            "note": "ai_disabled_or_empty",
        }
    return parse_service.parse_text(text, spec), "rules"
