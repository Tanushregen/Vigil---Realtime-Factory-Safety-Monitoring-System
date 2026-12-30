"""Calls Claude through the official Anthropic SDK, with images.

Three jobs, each with its own model (see config.py):
    scan      every few seconds, all rules for one camera   (fast and cheap)
    verify    a second look at a borderline alert            (more accurate)
    compile   plain-English rule -> structured rule          (most capable)

A global semaphore limits how many calls run at once across ALL cameras, so a
big site cannot burst through the API quota. The SDK retries rate limits, server
errors and timeouts; a failed call raises LLMError so the caller can treat it
as "unknown" - never as "no violation".
"""
import logging
import threading

import anthropic

from app.detector import config

logger = logging.getLogger(__name__)

_slots = threading.BoundedSemaphore(config.LLM_MAX_PARALLEL)
_compile_slots = threading.BoundedSemaphore(2)       # rule compiling never queues behind scans

_FALLBACK_BETA = "server-side-fallback-2026-07-01"

_client: anthropic.Anthropic | None = None
_client_lock = threading.Lock()


class LLMError(RuntimeError):
    pass


_usage = threading.local()


def reset_usage() -> None:
    _usage.value = {"prompt_tokens": 0, "completion_tokens": 0}


def last_usage() -> dict:
    """Tokens used by the calls this thread made since reset_usage()."""
    return dict(getattr(_usage, "value", None) or {"prompt_tokens": 0, "completion_tokens": 0})


def _add_usage(usage) -> None:
    if getattr(_usage, "value", None) is None:
        reset_usage()
    _usage.value["prompt_tokens"] += (
        (usage.input_tokens or 0)
        + (usage.cache_creation_input_tokens or 0)
        + (usage.cache_read_input_tokens or 0))
    _usage.value["completion_tokens"] += usage.output_tokens or 0


def is_configured() -> bool:
    return bool(config.ANTHROPIC_API_KEY)


def image_block(b64_jpeg: str) -> dict:
    return {"type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": b64_jpeg}}


def _get_client() -> anthropic.Anthropic:
    global _client
    with _client_lock:
        if _client is None:
            _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY,
                                          timeout=anthropic.Timeout(
                                              config.LLM_TIMEOUT,
                                              connect=config.LLM_CONNECT_TIMEOUT),
                                          max_retries=config.LLM_RETRIES)
        return _client


def _create(model: str, effort: str, system: str, content: list[dict]):
    request = dict(
        model=model,
        max_tokens=config.LLM_MAX_TOKENS,
        system=system,
        output_config={"effort": effort},
        messages=[{"role": "user", "content": content}],
    )
    client = _get_client()
    # Thinking is billed as output tokens. Haiku can skip it at low effort.
    if model.startswith("claude-haiku-5") and effort == "low":
        request["thinking"] = {"type": "disabled"}
    # Opus and Sonnet 5.x can decline a request; let the API retry it on another
    # model. Haiku has no server-side fallback.
    if model.startswith(("claude-opus-5", "claude-sonnet-5")):
        return client.beta.messages.create(betas=[_FALLBACK_BETA], fallbacks="default", **request)
    return client.messages.create(**request)


def chat(system: str, content: list[dict], *, model: str | None = None,
         effort: str | None = None, slots=None) -> str:
    """Send one request, return the model's text. `content` is a list of
    Anthropic content blocks. Defaults are those of the live scan."""
    if not is_configured():
        raise LLMError("ANTHROPIC_API_KEY is not set")

    model = model or config.SCAN_MODEL
    try:
        with slots or _slots:
            response = _create(model, effort or config.SCAN_EFFORT, system, content)
    except anthropic.AuthenticationError as e:
        raise LLMError("401 the Anthropic API key was rejected") from e
    except anthropic.APIStatusError as e:
        raise LLMError(f"{e.status_code} {e.message[:300]}") from e
    except anthropic.APIConnectionError as e:
        raise LLMError(f"network error: {e}") from e

    _add_usage(response.usage)
    if response.stop_reason in ("refusal", "max_tokens"):
        raise LLMError(f"{model} stopped early: {response.stop_reason}")

    text = "".join(block.text for block in response.content if block.type == "text")
    if not text:
        raise LLMError("empty response")
    return text


def chat_verify(system: str, content: list[dict]) -> str:
    return chat(system, content, model=config.VERIFY_MODEL, effort=config.VERIFY_EFFORT)


def chat_compiler(system: str, content: list[dict]) -> str:
    return chat(system, content, model=config.COMPILER_MODEL, effort=config.COMPILER_EFFORT,
                slots=_compile_slots)
