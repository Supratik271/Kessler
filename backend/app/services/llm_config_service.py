import ipaddress
import math
import os
import re
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from pydantic import SecretStr

from app import config
from app.models.llm import AISettings, LLMProviderKind, ThinkingMode

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/]+=*")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")


class AIConfigurationError(ValueError):
    pass


def redact_secrets(text: str, secret: Optional[str] = None) -> str:
    if not text:
        return ""
    out = _BEARER_RE.sub(r"\1[REDACTED]", text)
    out = _SK_RE.sub("[REDACTED]", out)
    if secret and len(secret) >= 4:
        out = out.replace(secret, "[REDACTED]")
    return out


def _is_loopback(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    if h in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback
    except ValueError:
        return False


def _is_blocked_non_loopback_ip(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if ip.is_loopback:
        return False
    return bool(ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved)


def validate_endpoint_url(base_url: str, provider: LLMProviderKind, allow_remote: bool) -> str:
    raw = (base_url or "").strip()
    if not raw:
        raise AIConfigurationError("AI_BASE_URL cannot be empty.")
    try:
        parsed = urlparse(raw)
        if parsed.port == 0 or any(c.isspace() for c in raw):
            raise ValueError
    except ValueError:
        raise AIConfigurationError("AI_BASE_URL must include a valid hostname and port.") from None
    if parsed.scheme not in ("http", "https"):
        raise AIConfigurationError(f"AI_BASE_URL must use http or https, got {parsed.scheme!r}.")
    if not parsed.netloc or not parsed.hostname:
        raise AIConfigurationError("AI_BASE_URL must include a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise AIConfigurationError("AI_BASE_URL must not contain embedded credentials.")
    if parsed.query or parsed.fragment:
        raise AIConfigurationError("AI_BASE_URL must not contain query parameters or fragments.")

    host = parsed.hostname
    loopback = _is_loopback(host)
    if _is_blocked_non_loopback_ip(host):
        raise AIConfigurationError(f"AI_BASE_URL host {host!r} is a blocked private/link-local address.")

    if not loopback:
        if not allow_remote:
            raise AIConfigurationError(
                f"Remote endpoint {host!r} requires AI_ALLOW_REMOTE_INFERENCE=1."
            )
        if parsed.scheme != "https":
            raise AIConfigurationError(
                f"Remote endpoint {host!r} must use https://."
            )
    elif provider == LLMProviderKind.OPENAI_COMPATIBLE and parsed.scheme not in ("http", "https"):
        raise AIConfigurationError("Invalid scheme for local OpenAI-compatible endpoint.")

    return raw.rstrip("/")


def _to_bool(val: Any, name: str) -> bool:
    if isinstance(val, bool):
        return val
    raw = str(val).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise AIConfigurationError(f"Invalid boolean for {name}")


def _to_int(val: Any, name: str, minimum: int, maximum: int) -> int:
    try:
        out = int(val)
    except (TypeError, ValueError) as exc:
        raise AIConfigurationError(f"Invalid integer for {name}") from exc
    if out < minimum or out > maximum:
        raise AIConfigurationError(f"{name} must be in [{minimum}, {maximum}], got {out}.")
    return out


def _to_float(val: Any, name: str, minimum: float, maximum: float, exclusive_min: bool = False) -> float:
    try:
        out = float(val)
    except (TypeError, ValueError) as exc:
        raise AIConfigurationError(f"Invalid float for {name}") from exc
    if not math.isfinite(out):
        raise AIConfigurationError(f"{name} must be finite.")
    if (exclusive_min and out <= minimum) or (not exclusive_min and out < minimum) or out > maximum:
        op = ">" if exclusive_min else ">="
        raise AIConfigurationError(f"{name} must be {op} {minimum} and <= {maximum}, got {out}.")
    return out


def build_and_validate_ai_settings(overrides: Optional[Dict[str, Any]] = None) -> AISettings:
    ov = overrides or {}

    def _get(key: str, default_val: Any) -> Any:
        if key in ov:
            return ov[key]
        env_key = key.upper() if key.upper().startswith("AI_") else f"AI_{key.upper()}"
        if env_key in os.environ:
            return os.environ[env_key]
        return default_val

    enabled = _to_bool(_get("AI_ENABLED", config.AI_ENABLED), "AI_ENABLED")
    prov_raw = str(_get("AI_PROVIDER", config.AI_PROVIDER)).strip().lower()
    try:
        provider = LLMProviderKind(prov_raw)
    except ValueError as exc:
        raise AIConfigurationError(
            f"Unsupported AI_PROVIDER; expected one of {[p.value for p in LLMProviderKind]}."
        ) from exc

    model_id = str(_get("AI_MODEL_ID", config.AI_MODEL_ID)).strip()
    allow_remote = _to_bool(_get("AI_ALLOW_REMOTE_INFERENCE", config.AI_ALLOW_REMOTE_INFERENCE), "AI_ALLOW_REMOTE_INFERENCE")
    allow_compat = _to_bool(_get("AI_ALLOW_COMPATIBILITY_MODE", config.AI_ALLOW_COMPATIBILITY_MODE), "AI_ALLOW_COMPATIBILITY_MODE")
    trust_env_proxy = _to_bool(_get("AI_TRUST_ENV_PROXY", config.AI_TRUST_ENV_PROXY), "AI_TRUST_ENV_PROXY")

    default_url = "http://127.0.0.1:11434" if provider == LLMProviderKind.OLLAMA else ""
    raw_url = str(_get("AI_BASE_URL", config.AI_BASE_URL if "AI_BASE_URL" in os.environ or provider == LLMProviderKind.OLLAMA else default_url)).strip()
    if provider == LLMProviderKind.OPENAI_COMPATIBLE and not raw_url:
        raise AIConfigurationError("AI_BASE_URL must be explicitly configured for openai_compatible provider.")
    base_url = validate_endpoint_url(raw_url, provider, allow_remote)

    raw_key = str(_get("AI_API_KEY", os.getenv("AI_API_KEY", config.AI_API_KEY))).strip()
    api_key_configured = bool(raw_key)

    parsed_host = urlparse(base_url).hostname or ""
    if enabled:
        if not model_id:
            raise AIConfigurationError("AI_MODEL_ID must be configured when AI_ENABLED=1.")
        if provider == LLMProviderKind.OPENAI_COMPATIBLE and not _is_loopback(parsed_host) and not api_key_configured:
            raise AIConfigurationError("AI_API_KEY is required for remote openai_compatible endpoints.")

    conn_t = _to_float(_get("AI_CONNECT_TIMEOUT_SECONDS", config.AI_CONNECT_TIMEOUT_SECONDS), "AI_CONNECT_TIMEOUT_SECONDS", 0.0, 60.0, exclusive_min=True)
    read_t = _to_float(_get("AI_READ_TIMEOUT_SECONDS", config.AI_READ_TIMEOUT_SECONDS), "AI_READ_TIMEOUT_SECONDS", 0.0, 300.0, exclusive_min=True)
    total_t = _to_float(_get("AI_TOTAL_DEADLINE_SECONDS", config.AI_TOTAL_DEADLINE_SECONDS), "AI_TOTAL_DEADLINE_SECONDS", 0.0, 600.0, exclusive_min=True)
    queue_t = _to_float(_get("AI_QUEUE_TIMEOUT_SECONDS", config.AI_QUEUE_TIMEOUT_SECONDS), "AI_QUEUE_TIMEOUT_SECONDS", 0.0, 60.0, exclusive_min=True)

    if conn_t > total_t or read_t > total_t or queue_t > total_t:
        raise AIConfigurationError(
            "AI_CONNECT_TIMEOUT_SECONDS, AI_READ_TIMEOUT_SECONDS, and AI_QUEUE_TIMEOUT_SECONDS must not exceed AI_TOTAL_DEADLINE_SECONDS."
        )

    max_in_chars = _to_int(_get("AI_MAX_INPUT_CHARS", config.AI_MAX_INPUT_CHARS), "AI_MAX_INPUT_CHARS", 64, 200000)
    max_resp_bytes = _to_int(_get("AI_MAX_RESPONSE_BYTES", config.AI_MAX_RESPONSE_BYTES), "AI_MAX_RESPONSE_BYTES", 1024, 4194304)
    ctx_budget = _to_int(_get("AI_CONTEXT_BUDGET_TOKENS", config.AI_CONTEXT_BUDGET_TOKENS), "AI_CONTEXT_BUDGET_TOKENS", 256, 262144)
    max_out = _to_int(_get("AI_MAX_OUTPUT_TOKENS", config.AI_MAX_OUTPUT_TOKENS), "AI_MAX_OUTPUT_TOKENS", 64, 32768)
    if max_out >= ctx_budget:
        raise AIConfigurationError("AI_MAX_OUTPUT_TOKENS must be strictly less than AI_CONTEXT_BUDGET_TOKENS.")

    temp = _to_float(_get("AI_TEMPERATURE", config.AI_TEMPERATURE), "AI_TEMPERATURE", 0.0, 2.0)
    max_conc = _to_int(_get("AI_MAX_CONCURRENT_REQUESTS", config.AI_MAX_CONCURRENT_REQUESTS), "AI_MAX_CONCURRENT_REQUESTS", 1, 32)
    max_q = _to_int(_get("AI_MAX_QUEUED_REQUESTS", config.AI_MAX_QUEUED_REQUESTS), "AI_MAX_QUEUED_REQUESTS", 0, 128)
    max_retries = _to_int(_get("AI_MAX_RETRIES", config.AI_MAX_RETRIES), "AI_MAX_RETRIES", 0, 3)
    backoff = _to_float(_get("AI_RETRY_BACKOFF_SECONDS", config.AI_RETRY_BACKOFF_SECONDS), "AI_RETRY_BACKOFF_SECONDS", 0.0, 10.0)
    max_repair = _to_int(_get("AI_MAX_REPAIR_ATTEMPTS", config.AI_MAX_REPAIR_ATTEMPTS), "AI_MAX_REPAIR_ATTEMPTS", 0, 1)
    think_raw = str(_get("AI_THINKING_MODE", config.AI_THINKING_MODE)).strip().lower()
    try:
        thinking_mode = ThinkingMode(think_raw)
    except ValueError as exc:
        raise AIConfigurationError(
            f"Unsupported AI_THINKING_MODE; expected one of {[t.value for t in ThinkingMode]}."
        ) from exc
    if provider == LLMProviderKind.OPENAI_COMPATIBLE and thinking_mode == ThinkingMode.ON:
        raise AIConfigurationError("AI_THINKING_MODE=on is not supported for openai_compatible providers.")
    keep_alive = str(_get("AI_OLLAMA_KEEP_ALIVE", config.AI_OLLAMA_KEEP_ALIVE)).strip() or "5m"
    tok_dir = str(_get("AI_TOKENIZER_DIR", config.AI_TOKENIZER_DIR)).strip()

    return AISettings(
        enabled=enabled,
        provider=provider,
        model_id=model_id,
        base_url=base_url,
        api_key=SecretStr(raw_key),
        api_key_configured=api_key_configured,
        allow_remote_inference=allow_remote,
        allow_compatibility_mode=allow_compat,
        trust_env_proxy=trust_env_proxy,
        connect_timeout_seconds=conn_t,
        read_timeout_seconds=read_t,
        total_deadline_seconds=total_t,
        max_input_chars=max_in_chars,
        max_response_bytes=max_resp_bytes,
        context_budget_tokens=ctx_budget,
        max_output_tokens=max_out,
        temperature=temp,
        max_concurrent_requests=max_conc,
        max_queued_requests=max_q,
        queue_timeout_seconds=queue_t,
        max_retries=max_retries,
        retry_backoff_seconds=backoff,
        max_repair_attempts=max_repair,
        thinking_mode=thinking_mode,
        ollama_keep_alive=keep_alive,
        tokenizer_dir=tok_dir,
    )
