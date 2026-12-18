"""Gemini provider — Google AI Studio OR Vertex AI via the `google-genai` SDK.

Restored from the pre-migration implementation (portfolio commit 4479492^)
and adapted to the current `LLMProvider` contract. Interchangeable with
`ClaudeProvider`: selected by `LLM_PROVIDER=gemini`.

Backend (`GEMINI_BACKEND`): `studio` (default) authenticates with
GEMINI_API_KEY. `vertex` bills a Google Cloud project and authenticates with
a service account: VERTEX_CREDENTIALS_JSON holds the key file's JSON (raw or
base64, so it fits on one line of stack.env and the read-only containers need
no file mount), VERTEX_PROJECT defaults to the key's project_id, and
VERTEX_LOCATION defaults to `us` (current Gemini models are served from
`global` and the `us`/`eu` multi-regions, not from `us-central1`; `us` measured
about 2x faster than `global` for 10% more, 2026-11-10). Without VERTEX_CREDENTIALS_JSON, Application Default
Credentials are used (GOOGLE_APPLICATION_CREDENTIALS or `gcloud auth
application-default login`). Request shapes are identical on both backends.

Isolation: this module imports `google.genai` lazily (inside methods), so a
process running Claude never loads the Gemini SDK, and vice versa. Nothing
here touches AWS Bedrock.

Request shape (single-shot JSON):
    client.models.generate_content(
        model=...,
        contents=[types.Content(role="user", parts=[...])],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=...,          # OpenAPI-style, UPPERCASE types
            system_instruction=...,       # trusted instructions
            temperature=..., max_output_tokens=...,
        ),
    )

Default models (override via env): 3.8 Flash for EVERY tier. Gemini 2.5 was
retired on 2026-10-20 and there is no GA model named "Pro" after it; the
owner chose one model for cost (2026-11-10). GEMINI_PRO_MODEL_ID=gemini-4-argon
moves tailoring, JD analysis and scoring to Google's frontier model.

Privacy: contact details are masked before every call and restored in the
reply (see pii_mask); GEMINI_PII_MASKING=false turns that off. Quota: when a
model is out of quota the call moves down GEMINI_FALLBACK_MODELS, because free
limits are per model.
"""
import base64
import binascii
import json
import logging
import os
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .base import LLMProvider, LLMRetriesExhaustedError
from ._json_repair import try_parse_json, clean_json_response
from .pii_mask import MaskedParts, PiiMasker

logger = logging.getLogger(__name__)


_MAX_ORCHESTRATOR_ROUNDS = 6
_ORCHESTRATOR_DEADLINE_SECONDS = 25.0


def _model_id(env_key: str, default: str) -> str:
    """Read a model ID from env or fall back to default. Mirrors the same
    helper in claude.py so both providers are tuned the same way."""
    return os.getenv(env_key, default).strip() or default


class GeminiProvider(LLMProvider):
    """Gemini implementation of the shared LLM provider contract.

    Tier strategy mirrors Claude's:
      FLASH   → 3.8 Flash — cheap, fast. Parser, verifiers, classifiers.
      PRO     → 3.8 Flash — tailoring, JD analysis, scoring, intelligence.
      PREVIEW → 3.8 Flash — JSON repair tier; small outputs, cheap is fine.

    Each is independently overridable:
      GEMINI_FLASH_MODEL_ID / GEMINI_PRO_MODEL_ID / GEMINI_PREVIEW_MODEL_ID
    """

    FLASH = _model_id("GEMINI_FLASH_MODEL_ID", "gemini-3.8-flash")
    PRO = _model_id("GEMINI_PRO_MODEL_ID", "gemini-3.8-flash")
    PREVIEW = _model_id("GEMINI_PREVIEW_MODEL_ID", "gemini-3.8-flash")

    # Per-model output ceilings. Gemini allows far more than Claude (65535 vs
    # Sonnet's 16384), so callers that ask for 24000 — e.g. the ATS keyword
    # pass in content_augmenter — are served in full here rather than being
    # clamped. Do NOT copy Claude's ceilings. 4 Argon answers at most 32768
    # tokens per non-streaming segment, and every call here is non-streaming.
    _MAX_OUTPUT_TOKENS = {
        "gemini-2.5-flash": 65535,
        "gemini-2.5-pro": 65535,
        "gemini-2.5-flash-lite": 64000,
        "gemini-3": 65535,
        "gemini-4": 32768,
    }
    _DEFAULT_MAX_OUTPUT_TOKENS = 8192

    def __init__(self):
        self._client = None

    @staticmethod
    def _masker() -> Optional[PiiMasker]:
        if os.getenv("GEMINI_PII_MASKING", "true").strip().lower() == "false":
            return None
        return PiiMasker()

    @staticmethod
    def _uses_thinking_level(model: str) -> bool:
        """Gemini 3 and later are steered by `thinking_level`, and 4 Argon
        answers 400 to any `thinking_budget`. Gemini 2.x only knows the
        budget. An ID with no readable major version is treated as new."""
        m = re.match(r"gemini-(\d+)", model or "")
        return not m or int(m.group(1)) >= 3

    @classmethod
    def _thinking_config(cls, model: str):
        """Thinking tokens count against max_output_tokens, so unbounded
        thinking can spend the whole allowance and cut a JSON reply in half.

        Gemini 3+: `thinking_level` (GEMINI_THINKING_LEVEL, default LOW).
        Thinking cannot be switched off there, and MINIMAL is rejected by both
        3.8 Flash and 4 Argon, so LOW is the cheapest valid setting.
        Gemini 2.x: off for flash models; GEMINI_THINKING_BUDGET overrides.
        """
        from google.genai import types

        if cls._uses_thinking_level(model):
            level = os.getenv("GEMINI_THINKING_LEVEL", "").strip().upper() or "LOW"
            return types.ThinkingConfig(thinking_level=level)

        raw = os.getenv("GEMINI_THINKING_BUDGET", "").strip()
        if not raw and "flash" not in model:
            return None
        budget = int(raw) if raw else 0
        return types.ThinkingConfig(thinking_budget=budget)

    # ------------------------------------------------------------------
    # Client lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    def backend() -> str:
        """`vertex` or `studio`. GOOGLE_GENAI_USE_VERTEXAI, the SDK's own
        switch, is honoured too so a stock Google setup works unchanged."""
        from utils.config import _get_config_value
        raw = (_get_config_value("GEMINI_BACKEND", "") or "").strip().lower()
        if not raw:
            sdk = (_get_config_value("GOOGLE_GENAI_USE_VERTEXAI", "") or "").strip().lower()
            raw = "vertex" if sdk in ("1", "true", "yes") else "studio"
        if raw not in ("vertex", "studio"):
            raise RuntimeError(f"GEMINI_BACKEND must be 'vertex' or 'studio', not {raw!r}")
        return raw

    @staticmethod
    def _service_account_info(raw: str) -> dict:
        """The key file's JSON, given either as-is or base64-encoded."""
        raw = raw.strip()
        if not raw.startswith("{"):
            try:
                raw = base64.b64decode(raw, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError) as e:
                raise RuntimeError(
                    "VERTEX_CREDENTIALS_JSON is neither JSON nor base64 JSON"
                ) from e
        try:
            info = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError("VERTEX_CREDENTIALS_JSON is not valid JSON") from e
        if info.get("type") != "service_account":
            raise RuntimeError(
                "VERTEX_CREDENTIALS_JSON must be a service-account key "
                f"(type=service_account), got type={info.get('type')!r}"
            )
        return info

    def _vertex_client(self):
        from utils.config import _get_config_value
        project = (_get_config_value("VERTEX_PROJECT", "") or "").strip()
        location = (_get_config_value("VERTEX_LOCATION", "") or "").strip() or "us"
        raw = _get_config_value("VERTEX_CREDENTIALS_JSON", "") or ""

        credentials = None
        if raw.strip():
            from google.oauth2 import service_account
            info = self._service_account_info(raw)
            credentials = service_account.Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
            project = project or info.get("project_id", "")
        if not project:
            raise RuntimeError(
                "GEMINI_BACKEND=vertex needs a project: set VERTEX_PROJECT, or "
                "VERTEX_CREDENTIALS_JSON to a service-account key that names one."
            )

        from google import genai
        try:
            return genai.Client(
                vertexai=True, project=project, location=location, credentials=credentials,
            )
        except Exception as e:  # google.auth.exceptions.DefaultCredentialsError
            raise RuntimeError(
                "GEMINI_BACKEND=vertex but no Google credentials were found. Set "
                "VERTEX_CREDENTIALS_JSON to the service-account key (base64), or "
                f"GOOGLE_APPLICATION_CREDENTIALS to its path. ({type(e).__name__})"
            ) from e

    def lazy_client(self):
        """Lazy-load the Gemini client so non-AI requests don't pay the
        cold-start cost of importing the SDK."""
        if self._client is not None:
            return self._client

        if self.backend() == "vertex":
            self._client = self._vertex_client()
            return self._client

        from utils.config import _get_config_value
        api_key = _get_config_value("GEMINI_API_KEY", "")
        if not api_key:
            # Fail loudly: silently degrading would look like an AI outage.
            raise RuntimeError(
                "GEMINI_API_KEY is not configured but LLM_PROVIDER=gemini. "
                "Set it, or set GEMINI_BACKEND=vertex with a service account."
            )

        from google import genai
        self._client = genai.Client(api_key=api_key)
        return self._client

    # ------------------------------------------------------------------
    # Schema conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _to_openapi_schema(spec) -> dict:
        """Convert the project's Python schema DSL to Gemini's OpenAPI shape.

        Gemini's `response_schema` wants UPPERCASE type names; Claude's
        tool-use wants lowercase JSON Schema (see
        `_json_repair.python_schema_to_json_schema`). Both converters must
        coexist — they are not interchangeable.

        Note `bool` is not part of the DSL and falls through to STRING, which
        matches the Claude converter's behavior exactly. Callers therefore
        compare stringly (`str(v).lower() == "true"`); keep it that way so a
        provider swap can't change how a field parses.
        """
        if spec is str:
            return {"type": "STRING"}
        if spec is int:
            return {"type": "INTEGER"}
        if spec is float:
            return {"type": "NUMBER"}
        if isinstance(spec, list) and len(spec) == 1:
            return {"type": "ARRAY", "items": GeminiProvider._to_openapi_schema(spec[0])}
        if isinstance(spec, dict) and "_dict_of" in spec:
            return {
                "type": "OBJECT",
                "additionalProperties": GeminiProvider._to_openapi_schema(spec["_dict_of"]),
            }
        if isinstance(spec, dict):
            props = {k: GeminiProvider._to_openapi_schema(v) for k, v in spec.items()}
            return {"type": "OBJECT", "properties": props}
        return {"type": "STRING"}

    # Kept as a passthrough so `claude_client.clean_json_response` resolves to
    # a real callable under this provider too (the facade re-exports it via
    # getattr on the active provider).
    clean_json_response = staticmethod(clean_json_response)

    # ------------------------------------------------------------------
    # Low-level call with retry
    # ------------------------------------------------------------------

    def _clamp_max_tokens(self, requested: int, model: str) -> int:
        """Clamp to the model's output ceiling.

        Exceeding it is rejected outright by the API, and a silently truncated
        response loses whole résumé sections that the repair pass cannot
        reconstruct.
        """
        ceiling = self._MAX_OUTPUT_TOKENS.get(model) or next(
            (v for k, v in self._MAX_OUTPUT_TOKENS.items() if model.startswith(k)),
            self._DEFAULT_MAX_OUTPUT_TOKENS,
        )
        if requested > ceiling:
            logger.info("Clamping max_tokens %d → %d for model %s", requested, ceiling, model)
            return ceiling
        return requested

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """Only retry transient failures.

        The original implementation retried a bare `except Exception`, so a
        malformed request or a bad API key burned all three attempts (plus
        backoff) before surfacing the same error. Retry 429/5xx and transport
        errors; fail fast on 4xx, which will never succeed on retry.
        """
        # Missing or rejected Google credentials (Vertex) surface at call time
        # as google-auth errors with no status code; they never fix themselves.
        if type(exc).__name__ in ("DefaultCredentialsError", "RefreshError"):
            return False

        status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        if isinstance(status, int):
            return status == 429 or status >= 500

        msg = str(exc).lower()
        if any(t in msg for t in ("429", "resource_exhausted", "quota", "rate limit",
                                  "unavailable", "deadline", "timeout", "internal error")):
            return True
        if any(t in msg for t in ("api key not valid", "api_key_invalid", "permission",
                                  "invalid_argument", "not found", "400", "401", "403", "404")):
            return False
        # Unknown (often a transport hiccup) — one more try is cheap.
        return True

    @staticmethod
    def _retry_after_seconds(exc: Exception, attempt: int) -> float:
        """Honor a server-provided retry delay when present, else exponential
        backoff with jitter (avoids synchronized retries across concurrent
        Lambdas hammering the same per-minute quota)."""
        for attr in ("retry_delay", "retry_after"):
            val = getattr(exc, attr, None)
            secs = getattr(val, "seconds", val)
            if isinstance(secs, (int, float)) and secs > 0:
                return min(float(secs), 30.0)
        return (2 ** attempt) + random.uniform(0, 0.5)

    @staticmethod
    def _is_quota(exc: Exception) -> bool:
        msg = str(exc).lower()
        return getattr(exc, "code", None) == 429 or "resource_exhausted" in msg or "quota" in msg

    def _generate(self, *, model: str, contents, config, max_retries: int):
        """Try `model`, then each fallback when one is out of quota."""
        fallbacks = [m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()]
        chain = [model] + [m for m in fallbacks if m != model]
        for candidate in chain[:-1]:
            try:
                return self._generate_one(
                    model=candidate, contents=contents, config=config, max_retries=0,
                    fallback=candidate != model,
                )
            except LLMRetriesExhaustedError as e:
                if not self._is_quota(e):
                    raise
                logger.warning("Gemini model %s out of quota, trying the next one", candidate)
        return self._generate_one(
            model=chain[-1], contents=contents, config=config, max_retries=max_retries,
            fallback=chain[-1] != model,
        )

    def _generate_one(self, *, model: str, contents, config, max_retries: int, fallback=False):
        """Single entry point for every Gemini API call, with retry policy."""
        client = self.lazy_client()

        from services import llm_usage

        last_error = None
        attempts = 0
        started = time.time()
        for attempt in range(max_retries + 1):
            attempts = attempt + 1
            try:
                response = client.models.generate_content(
                    model=model, contents=contents, config=config,
                )
                llm_usage.record(
                    model=model, usage=getattr(response, "usage_metadata", None),
                    seconds=time.time() - started, retries=attempt, fallback=fallback,
                )
                return response
            except Exception as e:
                last_error = e
                if attempt == max_retries or not self._is_retryable(e):
                    break
                wait = self._retry_after_seconds(e, attempt)
                logger.warning(
                    "Gemini API error (attempt %d/%d) model=%s, retrying in %.1fs: %s",
                    attempt + 1, max_retries + 1, model, wait, e,
                )
                time.sleep(wait)

        llm_usage.record(model=model, seconds=time.time() - started, ok=False,
                         retries=max(0, attempts - 1), fallback=fallback)
        raise LLMRetriesExhaustedError(
            f"AI service unavailable after {attempts} attempt(s): {last_error}"
        )

    # ------------------------------------------------------------------
    # JSON mode
    # ------------------------------------------------------------------

    def json(
        self,
        prompt: Optional[str] = None,
        max_tokens: int = 8192,
        temperature: float = 0.3,
        model: Optional[str] = None,
        max_retries: int = 2,
        schema: Optional[dict] = None,
        parts: Optional[list] = None,
        system: Optional[str] = None,
    ) -> dict:
        from google.genai import types

        model = model or self.PRO
        max_tokens = self._clamp_max_tokens(max_tokens, model)

        masker = getattr(parts, "masker", None) or self._masker()
        if masker:
            prompt, system = masker.mask(prompt), masker.mask(system)

        # `parts` (from build_pdf_parts) is already in Gemini's native shape.
        user_parts = parts if parts else [types.Part.from_text(text=prompt or "")]

        config_kwargs: Dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": temperature,
            "max_output_tokens": max_tokens,
        }
        thinking = self._thinking_config(model)
        if thinking is not None:
            config_kwargs["thinking_config"] = thinking
        if schema is not None:
            config_kwargs["response_schema"] = self._to_openapi_schema(schema)
        # Trusted instructions stay out of the untrusted user message. The
        # pre-migration provider lacked this on the JSON path; every caller
        # now relies on it (guarded_system), so it is not optional.
        if system:
            config_kwargs["system_instruction"] = system

        response = self._generate(
            model=model,
            contents=[types.Content(role="user", parts=user_parts)],
            config=types.GenerateContentConfig(**config_kwargs),
            max_retries=max_retries,
        )

        raw = (response.text or "").strip()
        if not raw:
            raise ValueError("AI returned an empty response. Please try again.")

        try:
            result = json.loads(raw)
        except json.JSONDecodeError as e:
            logger.warning("Gemini JSON decode failed, attempting repair (%d chars)", len(raw))
            result = try_parse_json(raw)
            if result is None:
                raise ValueError(f"AI returned invalid format: {e}")

        if masker:
            result = masker.unmask(result)

        # Python-side coercion fills defaults and fixes types — the same pass
        # Claude's path runs, so downstream code sees an identical shape.
        if schema is not None:
            try:
                from schemas.resume_schemas import validate_and_coerce
                result = validate_and_coerce(result, schema)
            except ValueError as e:
                logger.warning("Python-side coercion failed: %s", e)
                raise

        return result

    # ------------------------------------------------------------------
    # Plain text generation
    # ------------------------------------------------------------------

    def text(
        self,
        prompt: str,
        max_tokens: int = 1024,
        temperature: float = 0.5,
        model: Optional[str] = None,
        max_retries: int = 2,
        system: Optional[str] = None,
        history: Optional[list] = None,
    ) -> str:
        """Conversational text generation.

        `history` shape: [{"role": "user"|"assistant"|"model", "content": str}].
        Gemini uses "model" for assistant turns; "assistant" is mapped to it
        (Claude's provider maps the other direction, so callers can pass
        either spelling to either provider).
        """
        from google.genai import types

        model = model or self.FLASH
        max_tokens = self._clamp_max_tokens(max_tokens, model)
        masker = self._masker()
        if masker:
            prompt, system = masker.mask(prompt), masker.mask(system)

        contents: List[Any] = []
        for turn in (history or []):
            role = turn.get("role", "user")
            if role == "assistant":
                role = "model"
            elif role not in ("user", "model"):
                role = "user"
            content = (turn.get("content") or "")[:8000]
            if not content:
                continue
            if masker:
                content = masker.mask(content)
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=content)]))

        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=prompt)]))

        config_kwargs: Dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max_tokens,
        }
        thinking = self._thinking_config(model)
        if thinking is not None:
            config_kwargs["thinking_config"] = thinking
        if system:
            config_kwargs["system_instruction"] = system

        response = self._generate(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(**config_kwargs),
            max_retries=max_retries,
        )
        reply = (response.text or "").strip()
        return masker.unmask(reply) if masker else reply

    # ------------------------------------------------------------------
    # Multimodal PDF
    # ------------------------------------------------------------------

    def build_pdf_parts(
        self,
        prompt_text: str,
        pdf_bytes: bytes,
        mime_type: str = "application/pdf",
    ) -> list:
        """Build Gemini content parts for an inline document + prompt.

        The returned list is opaque to the caller — `resume_parser` passes it
        straight back via `json(parts=...)`, which is what lets the same
        caller drive Claude's `document` blocks and Gemini's inline bytes.

        Unlike Claude (PDF-only), Gemini accepts DOCX and other MIME types
        inline, so no pre-extraction is required here.
        """
        from google.genai import types

        masker = self._masker()
        text_only = not pdf_bytes or mime_type == "text/plain"
        document_text = ""
        if masker and not text_only:
            document_text = self._extract_text(pdf_bytes, mime_type)
        # Masking needs text. A scan has none, so its bytes go as they are: the
        # alternative is refusing to parse it.
        if masker and document_text:
            text_only = True
            prompt_text = f"{prompt_text}\n\nDOCUMENT TEXT:\n{document_text}"

        if masker:
            prompt_text = masker.mask(prompt_text)
        built = MaskedParts()
        if masker:
            built.masker = masker
        if not text_only:
            built.append(types.Part.from_bytes(data=pdf_bytes, mime_type=mime_type))
        built.append(types.Part.from_text(text=prompt_text))
        return built

    @staticmethod
    def _extract_text(data: bytes, mime_type: str) -> str:
        """Best-effort text of a résumé file; "" when it has none (a scan)."""
        import io

        try:
            if "pdf" in mime_type:
                from pypdf import PdfReader
                pages = PdfReader(io.BytesIO(data)).pages
                text = "\n".join((p.extract_text() or "") for p in pages)
            else:
                import docx
                text = "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
        except Exception as e:
            logger.warning("Text extraction failed (%s)", type(e).__name__)
            return ""
        return text if len(text.strip()) >= 100 else ""

    # ------------------------------------------------------------------
    # Tool calling (ReAct loop)
    # ------------------------------------------------------------------

    def tool_call(
        self,
        system_text: str,
        user_message: str,
        tools: List[Dict[str, Any]],
        execute_tool,
        max_rounds: int = _MAX_ORCHESTRATOR_ROUNDS,
        deadline_seconds: float = _ORCHESTRATOR_DEADLINE_SECONDS,
        temperature: float = 0.35,
        max_tokens: int = 2800,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Multi-round function-calling loop.

        Callers pass tool specs as {"name", "description", "parameters"},
        which is already Gemini's `function_declarations` shape (Claude's
        provider translates `parameters` → `input_schema` instead).
        """
        from google.genai import types

        pipeline_log: List[Dict[str, Any]] = []
        start_ts = time.time()
        masker = self._masker() or PiiMasker()
        user_message = masker.mask(user_message)
        system_text = masker.mask(system_text)

        tool_config = types.Tool(function_declarations=tools)
        contents: List[Any] = [
            types.Content(role="user", parts=[
                types.Part.from_text(text=f"USER_MESSAGE:\n{user_message}"),
            ]),
        ]

        # Prefer FLASH; escalate to PRO once if a round fails. This is a
        # within-provider tier fallback — it never crosses to Bedrock.
        model = self.FLASH
        text_parts: List[str] = []

        for round_num in range(max_rounds):
            if (time.time() - start_ts) > deadline_seconds:
                return (
                    "I started processing your request but hit a time limit. "
                    "Try a narrower follow-up.",
                    pipeline_log,
                )

            def round_config(for_model: str):
                # Thinking shares max_tokens with the reply; at 2,800 tokens a
                # default (MEDIUM) budget can leave nothing for the answer.
                kwargs: Dict[str, Any] = {
                    "temperature": temperature,
                    "max_output_tokens": self._clamp_max_tokens(max_tokens, for_model),
                    "system_instruction": system_text,
                    "tools": [tool_config],
                }
                thinking = self._thinking_config(for_model)
                if thinking is not None:
                    kwargs["thinking_config"] = thinking
                return types.GenerateContentConfig(**kwargs)

            try:
                response = self._generate(
                    model=model, contents=contents, config=round_config(model), max_retries=1,
                )
            except Exception as e:
                logger.exception("Orchestrator round %d failed: %s", round_num, e)
                if model == self.FLASH and self.PRO != self.FLASH:
                    model = self.PRO
                    try:
                        response = self._generate(
                            model=model, contents=contents, config=round_config(model),
                            max_retries=1,
                        )
                    except Exception as e2:
                        logger.exception("Orchestrator fallback failed: %s", e2)
                        return ("I could not generate a response — try again.", pipeline_log)
                else:
                    return ("I could not generate a response — try again.", pipeline_log)

            candidate = response.candidates[0] if response.candidates else None
            if not candidate or not candidate.content or not candidate.content.parts:
                return ("I could not generate a response — try again.", pipeline_log)

            text_parts = []
            function_call_parts = []
            for part in candidate.content.parts:
                if getattr(part, "function_call", None):
                    function_call_parts.append(part)
                elif getattr(part, "text", None):
                    text_parts.append(part.text)

            if not function_call_parts:
                return (
                    masker.unmask("\n".join(text_parts)) if text_parts else "I could not generate a response.",
                    pipeline_log,
                )

            # Append the model turn verbatim so function-call IDs line up.
            contents.append(candidate.content)

            function_response_parts = []
            for part in function_call_parts:
                if (time.time() - start_ts) > deadline_seconds:
                    return (
                        "I completed part of your request but hit a time limit while running tools.",
                        pipeline_log,
                    )

                fc = part.function_call
                tool_name = fc.name
                tool_args = masker.unmask(dict(fc.args)) if fc.args else {}

                logger.info(
                    "Orchestrator round %d: calling tool %s(%s)",
                    round_num, tool_name, list(tool_args.keys()),
                )
                try:
                    result, agent_tag = execute_tool(tool_name, tool_args)
                except Exception as e:
                    # Matches Claude's behavior: report the failure back to the
                    # model as a tool result instead of aborting the whole turn.
                    logger.exception("Tool %s execution failed: %s", tool_name, e)
                    result, agent_tag = {"error": str(e)}, "error"

                pipeline_log.append({
                    "agent": agent_tag,
                    "label": tool_name,
                    "summary": f"Called {tool_name} with {list(tool_args.keys())}",
                    "round": round_num,
                })

                result_str = masker.mask(json.dumps(result, default=str)[:8000])
                function_response_parts.append(
                    types.Part.from_function_response(
                        name=tool_name,
                        response={"result": result_str},
                    )
                )

            contents.append(types.Content(role="user", parts=function_response_parts))

        return (
            masker.unmask("\n".join(text_parts)) if text_parts else "Reached maximum tool-calling rounds.",
            pipeline_log,
        )
