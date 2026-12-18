"""LLM client facade — re-exports the active provider's public surface.

All AI in JobPilot goes through this module; callers never touch a vendor
SDK directly. Two providers are supported, selected by `LLM_PROVIDER`:

    claude  → services/llm_providers/claude.py  (boto3 Bedrock invoke_model)
    gemini  → services/llm_providers/gemini.py  (google-genai)

Exactly one is active per process — see `services.llm_providers`. The name
`claude_client` (and the `CLAUDE_*` constants) is kept because ~50 modules
import it; the constants resolve to whichever provider is active, so under
Gemini `CLAUDE_PRO` is a Gemini model ID. Renaming would be churn for no
functional gain.

Tier override via env:
    Claude — BEDROCK_FLASH_MODEL_ID, BEDROCK_PRO_MODEL_ID, BEDROCK_PREVIEW_MODEL_ID
    Gemini — GEMINI_FLASH_MODEL_ID,  GEMINI_PRO_MODEL_ID,  GEMINI_PREVIEW_MODEL_ID
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from time import monotonic

from services.llm_providers import get_provider
from services.llm_providers.base import LLMRetriesExhaustedError

_provider = get_provider()

# Public model constants — these names are imported all over the codebase.
# They resolve to whichever provider is active at module-load time.
# FLASH = Haiku (fast extraction), PRO = Sonnet (tailoring/JD/scoring),
# PREVIEW = repair tier.
CLAUDE_FLASH = _provider.FLASH
CLAUDE_PRO = _provider.PRO
CLAUDE_PREVIEW = _provider.PREVIEW

_budget = ContextVar("json_call_budget", default=None)


@contextmanager
def model_deadline(deadline):
    """Bound provider waits in this job only. Leave validation on the caller.

    A late provider response cannot mutate a draft, write a cache entry or
    settle quota. Each optional stage uses its existing error fallback.
    """
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tailor-model")
    token = _budget.set((deadline, pool))
    try:
        yield
    finally:
        _budget.reset(token)
        pool.shutdown(wait=False, cancel_futures=True)


def claude_json(
    prompt=None,
    max_tokens: int = 8192,
    temperature: float = 0.3,
    model: str = None,
    max_retries: int = 2,
    schema: dict = None,
    parts: list = None,
    system: str = None,
    cache: str = None,
) -> dict:
    """Primary entry point used by all service modules.

    Routes to the active provider's `json()` implementation. The optional
    `system` puts trusted instructions out of the untrusted-data user
    message (defense in depth against prompt injection).

    `cache="<name>"` serves an identical earlier request from
    `services.llm_response_cache`. Pass it ONLY when the prompt holds no user
    data (a JD, not a resume): the answer is shared by everyone who sends the
    same prompt. Ignored with `parts` (file uploads).
    """
    model = model or _provider.PRO

    def generate() -> dict:
        return _provider.json(
            prompt=prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            model=model,
            max_retries=max_retries,
            schema=schema,
            parts=parts,
            system=system,
        )

    def call() -> dict:
        budget = _budget.get()
        if budget is None:
            return generate()
        deadline, pool = budget
        if deadline <= monotonic():
            raise TimeoutError("Tailoring model deadline reached")
        from services import llm_usage
        caller = llm_usage.current_caller()
        future = pool.submit(copy_context().run, llm_usage.call_as, caller, generate)
        try:
            return future.result(timeout=max(0, deadline - monotonic()))
        except TimeoutError as exc:
            future.cancel()
            raise TimeoutError(f"Tailoring timed out during {caller}") from exc

    if not cache or parts:
        return call()
    from services import llm_response_cache
    return llm_response_cache.cached_json(
        cache, model,
        {"system": system, "prompt": prompt, "schema": schema,
         "max_tokens": max_tokens, "temperature": temperature},
        call,
    )


def get_claude_client():
    """Returns the active provider's raw client — the boto3 Bedrock runtime
    client under Claude, the `genai.Client` under Gemini. Most callers should
    use `claude_json` + provider abstractions rather than touching the client
    directly."""
    return _provider.lazy_client()


def get_active_provider():
    """Escape hatch for the small number of callsites that need provider-
    specific behavior (multimodal PDF parts, tool-calling orchestrator)."""
    return _provider


# Convenience re-exports — some callsites import these from claude_client too.
clean_json_response = getattr(_provider, "clean_json_response", None)

__all__ = [
    "claude_json",
    "model_deadline",
    "get_claude_client",
    "get_active_provider",
    "CLAUDE_FLASH",
    "CLAUDE_PRO",
    "CLAUDE_PREVIEW",
    "LLMRetriesExhaustedError",
    "clean_json_response",
]
