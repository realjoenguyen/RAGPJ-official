"""
LLM Client component for GTA1 Agent.
Handles all LLM API calls: policy, judge, and grounding models.
Supports both OpenAI and vLLM backends.
"""

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import openai
import requests
from openai import OpenAI
from PIL import Image

from mm_agents.gta1.prompt_grounding import (
    GROUNDING_SYSTEM_PROMPT,
    KV_GROUND_GROUNDING_SYSTEM_PROMPT,
    MAI_UI_GROUNDING_SYSTEM_PROMPT,
    UI_VENUS_GROUNDING_PROMPT,
)
from mm_agents.gta1.sampling_params import (
    apply_enable_thinking,
    DEFAULT_POLICY_TEMPERATURE,
    DEFAULT_POLICY_TOP_P,
)
from mm_agents.gta1.components.vllm_context_restart import (
    parse_context_length_error,
    restart_vllm_for_context_length,
)
from mm_agents.gta1.utils.image_utils import (
    DEFAULT_MAX_PIXELS,
    encode_numpy_image_to_base64,
    get_resize_factor,
)
from mm_agents.gta1.utils.errors import VLLMUnavailableError
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    deduplicate_prompt_screenshots,
)
from mm_agents.gta1.utils.remote_media import (
    RemoteMedia,
    create_with_remote_media,
    remote_media_for,
)
from mm_agents.utils.qwen_vl_utils import smart_resize

logger = logging.getLogger("desktopenv.agent")

GTA1_API_KEY = os.environ.get("GTA1_API_KEY", None)
GTA1_MODEL_NAME = os.environ.get("GTA1_MODEL_NAME", None)
GTA1_SERVICE_URL = os.environ.get("GTA1_SERVICE_URL", "http://localhost:8001/v1")


def resolve_model_from_vllm(base_url: str) -> Optional[str]:
    """Query a vLLM server's ``/v1/models`` endpoint and return the first served model name.

    Returns *None* when the server is unreachable or has no models.
    Results are cached per *base_url* so the network call happens at most once.
    """
    cached = _vllm_model_cache.get(base_url)
    if cached is not None:
        return cached
    try:
        import requests

        url = base_url.rstrip("/").removesuffix("/chat/completions") + "/models"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        models = resp.json().get("data", [])
        if models:
            name = models[0]["id"]
            _vllm_model_cache[base_url] = name
            logger.info("Auto-detected model from %s: %s", base_url, name)
            return name
    except Exception as exc:
        logger.debug("Could not auto-detect model from %s: %s", base_url, exc)
    return None


_vllm_model_cache: Dict[str, str] = {}
VLLM_UNAVAILABLE_TIMEOUT = int(os.environ.get("VLLM_UNAVAILABLE_TIMEOUT", "600"))
VLLM_UNAVAILABLE_RETRY_INTERVAL = int(
    os.environ.get("VLLM_UNAVAILABLE_RETRY_INTERVAL", "10")
)
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", None)
DEFAULT_MIN_PIXELS = 1000
MAX_TOKENS_GROUNDING = 768
MAI_UI_SCALE = 999
UI_VENUS_SCALE = 1000
KV_GROUND_SCALE = 1000
# Policies such as Qwen3.8 phrase grounding targets as commands ("Click on the X",
# "Scroll down on the Y"). UI-Venus then answers [-1,-1] or a wrong element on a
# screen where the target is plainly visible, so the leading verb is dropped.
# "Click to add Title" placeholders and "Scroll bar" keep their wording.
_GROUNDING_ACTION_PREFIX = re.compile(
    r"^\s*(?:(?:(?:double|right|left|middle|triple)[- ]?)?click(?:\s+(?:on|at))?\s+(?!to\b)"
    r"|scroll(?:\s+(?:up|down|left|right))?\s+(?:on|in|over|within|inside)\s+"
    r"|hover(?:\s+(?:the\s+)?(?:mouse|cursor))?\s+(?:over|on)\s+)",
    re.IGNORECASE,
)


def strip_grounding_action_prefix(prompt: str) -> str:
    """Drop a leading click/scroll/hover verb from a grounding description."""
    stripped = _GROUNDING_ACTION_PREFIX.sub("", prompt, count=1)
    return stripped if stripped.strip() else prompt

proxies = None


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def call_with_unavailable_retry(fn: Callable[[], Any], role: str, log=None) -> Any:
    """Call fn, retrying any error but context length the way the policy call does.

    A rate limit (429) or a dropped endpoint must not turn into a silent fallback
    result, so after VLLM_UNAVAILABLE_TIMEOUT this raises VLLMUnavailableError
    and the task ends as ERROR.
    """
    retry_start = time.time()
    while True:
        try:
            return fn()
        except Exception as exc:
            err_str = str(exc)
            if "maximum context length" in err_str or "context_length_exceeded" in err_str:
                raise
            elapsed = time.time() - retry_start
            remaining = VLLM_UNAVAILABLE_TIMEOUT - elapsed
            if remaining <= 0:
                if log:
                    log.error(
                        "vLLM %s call failed after %.0fs of retries: %s", role, elapsed, exc
                    )
                raise VLLMUnavailableError(
                    f"vLLM {role} call failed after {elapsed:.0f}s of retries: {exc}",
                    role=role,
                    elapsed_s=elapsed,
                    original_error=err_str,
                ) from exc
            wait = min(VLLM_UNAVAILABLE_RETRY_INTERVAL, remaining)
            if log:
                log.warning(
                    "vLLM %s unavailable (%s). Retrying in %.0fs (%.0fs/%.0fs elapsed)...",
                    role,
                    exc,
                    wait,
                    elapsed,
                    VLLM_UNAVAILABLE_TIMEOUT,
                )
            time.sleep(wait)


class LLMClient:
    """Unified LLM API client for policy, judge, and grounding model calls."""

    def __init__(
        self,
        vllm_policy_client: Optional[OpenAI] = None,
        vllm_policy_base_url: Optional[str] = None,
        use_vllm_policy: bool = False,
        temperature: float = DEFAULT_POLICY_TEMPERATURE,
        top_p: float = DEFAULT_POLICY_TOP_P,
        top_k: Optional[int] = None,
        repetition_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        enable_thinking: Optional[bool] = None,
        max_image_pixels_grounding: Optional[int] = None,
        zoom_in: bool = False,
        log_prompts_fn: Optional[Callable] = None,
        logger_instance: Optional[logging.Logger] = None,
    ):
        self.vllm_policy_client = vllm_policy_client
        self.vllm_policy_base_url = vllm_policy_base_url
        self.use_vllm_policy = use_vllm_policy
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.repetition_penalty = repetition_penalty
        self.presence_penalty = presence_penalty
        self.enable_thinking = enable_thinking
        self.max_image_pixels_grounding = (
            max_image_pixels_grounding
            if max_image_pixels_grounding is not None
            else DEFAULT_MAX_PIXELS
        )
        self.zoom_in = zoom_in
        self.log_prompts_fn = log_prompts_fn
        self.logger = logger_instance or logger
        self._vllm_wait_lock = threading.Lock()
        self._token_accounting_lock = threading.Lock()
        self._vllm_unavailable_wait_s = {
            "policy": 0.0,
            "grounding": 0.0,
        }
        self._vllm_context_restart_attempts = 0
        osworld_policy_ttft_profile = _env_flag("OSWORLD_POLICY_TTFT_PROFILE", True)
        self.profile_policy_ttft = _env_flag(
            "GTA1_POLICY_TTFT_PROFILE", osworld_policy_ttft_profile
        )
        self._policy_profile_lock = threading.Lock()
        self._policy_request_profiles: List[Dict[str, Any]] = []

    def reset_policy_request_profiles(self) -> None:
        """Clear per-policy-call TTFT profiles for the next agent step."""
        with self._policy_profile_lock:
            self._policy_request_profiles = []

    def snapshot_policy_request_profiles(self) -> List[Dict[str, Any]]:
        """Return JSON-safe TTFT profiles captured for recent policy calls."""
        with self._policy_profile_lock:
            return [dict(profile) for profile in self._policy_request_profiles]

    def _record_policy_request_profile(self, profile: Dict[str, Any]) -> None:
        if not profile:
            return
        with self._policy_profile_lock:
            self._policy_request_profiles.append(dict(profile))

    def snapshot_vllm_unavailable_waits(self) -> Dict[str, float]:
        """Return cumulative vLLM-unavailable retry sleep by role."""
        with self._vllm_wait_lock:
            return dict(self._vllm_unavailable_wait_s)

    def _record_vllm_unavailable_wait(self, role: str, seconds: float) -> None:
        try:
            wait_s = float(seconds)
        except (TypeError, ValueError):
            return
        if wait_s <= 0.0:
            return
        with self._vllm_wait_lock:
            self._vllm_unavailable_wait_s[role] = (
                self._vllm_unavailable_wait_s.get(role, 0.0) + wait_s
            )

    def _track_llm_usage(
        self,
        response_or_usage: Any,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
    ) -> None:
        usage = getattr(response_or_usage, "usage", response_or_usage)
        if usage is None:
            return
        total_tokens = getattr(usage, "total_tokens", None)
        if total_tokens is None and isinstance(usage, dict):
            total_tokens = usage.get("total_tokens", 0)
        if total_tokens is None:
            return
        with self._token_accounting_lock:
            if current_step_tokens_ref is not None:
                current_step_tokens_ref["value"] += total_tokens
            if policy_tokens_ref is not None:
                policy_tokens_ref["value"] += total_tokens

    def _log_vllm_round_trip(self, messages: List[Dict], send_duration: float) -> None:
        if not self.logger:
            return
        try:
            payload_size = len(json.dumps(messages).encode("utf-8")) / (1024 * 1024)
            self.logger.info(
                "vLLM request completed in %.3fs round-trip (~%.2fMB payload)",
                send_duration,
                payload_size,
            )
        except Exception:
            self.logger.info(
                "vLLM request completed in %.3fs round-trip",
                send_duration,
            )

    def _log_policy_usage(self, response: Any) -> None:
        if not self.logger or not hasattr(response, "usage") or response.usage is None:
            return
        usage = response.usage
        self.logger.info(
            "Policy tokens: prompt=%s, completion=%s",
            getattr(usage, "prompt_tokens", None),
            getattr(usage, "completion_tokens", None),
        )

    def _build_vllm_create_kwargs(self, payload: Dict, model: str) -> Dict[str, Any]:
        extra_body = dict(payload.get("extra_body") or {})
        for key, default in (
            ("repetition_penalty", self.repetition_penalty),
            ("top_k", self.top_k),
            ("presence_penalty", self.presence_penalty),
        ):
            value = payload.get(key, default)
            if value is not None:
                extra_body.setdefault(key, value)
        apply_enable_thinking(
            extra_body, payload.get("enable_thinking", self.enable_thinking)
        )
        create_kwargs: Dict[str, Any] = {
            "model": model,
            "messages": payload["messages"],
            "max_tokens": payload.get(
                "max_completion_tokens",
                payload.get("max_tokens", 4096),
            ),
            "temperature": payload.get("temperature", self.temperature),
            "top_p": payload.get("top_p", self.top_p),
        }
        if extra_body:
            create_kwargs["extra_body"] = extra_body
        return create_kwargs

    def _create_with_remote_media(
        self, client: OpenAI, media: Optional[RemoteMedia], **kwargs: Any
    ) -> Any:
        """chat.completions.create, with screenshots as uploaded file:// URLs when set."""
        if media is None:
            return client.chat.completions.create(**kwargs)
        return create_with_remote_media(client, media, **kwargs)

    def _record_last_response_meta(
        self,
        response: Any,
        last_response_meta_ref: Optional[Dict],
    ) -> None:
        if last_response_meta_ref is None:
            return
        choice = response.choices[0] if response.choices else None
        last_response_meta_ref["finish_reason"] = (
            getattr(choice, "finish_reason", None) if choice else None
        )
        usage = getattr(response, "usage", None)
        last_response_meta_ref["completion_tokens"] = (
            getattr(usage, "completion_tokens", None) if usage is not None else None
        )
        last_response_meta_ref["prompt_tokens"] = (
            getattr(usage, "prompt_tokens", None) if usage is not None else None
        )
        last_response_meta_ref["total_tokens"] = (
            getattr(usage, "total_tokens", None) if usage is not None else None
        )

    def _response_from_stream_parts(
        self,
        content: str,
        usage: Any,
        finish_reason: Optional[str],
    ) -> Any:
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=content),
                    finish_reason=finish_reason,
                )
            ],
            usage=usage,
        )

    def _single_vllm_streaming_request(
        self,
        payload: Dict,
        model: str,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        last_response_meta_ref: Optional[Dict],
    ) -> Optional[str]:
        create_kwargs = self._build_vllm_create_kwargs(payload, model)
        create_kwargs["stream"] = True
        create_kwargs["stream_options"] = {"include_usage": True}

        send_start = time.time()
        stream = self._create_with_remote_media(
            self.vllm_policy_client, remote_media_for("POLICY_REMOTE_MEDIA"), **create_kwargs
        )
        first_chunk_s: Optional[float] = None
        ttft_s: Optional[float] = None
        content_parts: List[str] = []
        usage = None
        finish_reason = None

        for chunk in stream:
            now = time.time()
            if first_chunk_s is None:
                first_chunk_s = now - send_start
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                usage = chunk_usage
            for choice in getattr(chunk, "choices", []) or []:
                choice_finish = getattr(choice, "finish_reason", None)
                if choice_finish is not None:
                    finish_reason = choice_finish
                delta = getattr(choice, "delta", None)
                piece = getattr(delta, "content", None) if delta is not None else None
                if piece is None:
                    message = getattr(choice, "message", None)
                    piece = (
                        getattr(message, "content", None)
                        if message is not None
                        else None
                    )
                if piece:
                    if ttft_s is None:
                        ttft_s = now - send_start
                    content_parts.append(piece)

        total_s = time.time() - send_start
        content = "".join(content_parts)
        response = self._response_from_stream_parts(content, usage, finish_reason)
        self._log_vllm_round_trip(payload["messages"], total_s)
        self._log_policy_usage(response)
        self._track_llm_usage(response, current_step_tokens_ref, policy_tokens_ref)

        decode_after_ttft_s = total_s - ttft_s if ttft_s is not None else None
        profile = {
            "mode": "stream",
            "ttft_s": ttft_s,
            "first_chunk_s": first_chunk_s,
            "total_s": total_s,
            "decode_after_ttft_s": decode_after_ttft_s,
            "prompt_tokens": getattr(usage, "prompt_tokens", None)
            if usage is not None
            else None,
            "completion_tokens": getattr(usage, "completion_tokens", None)
            if usage is not None
            else None,
            "total_tokens": getattr(usage, "total_tokens", None)
            if usage is not None
            else None,
            "finish_reason": finish_reason,
            "content_chars": len(content),
        }
        self._record_policy_request_profile(profile)
        return self._extract_vllm_content(response, last_response_meta_ref)

    def _extract_vllm_content(
        self,
        response: Any,
        last_response_meta_ref: Optional[Dict],
    ) -> Optional[str]:
        if not response.choices or len(response.choices) == 0:
            response_error = getattr(response, "error", None)
            err_msg = getattr(
                response_error, "message", str(response_error or "unknown")
            )
            if self.logger:
                self.logger.warning(
                    "Policy vLLM returned empty choices (HTTP 200). vLLM error: %s. "
                    "Try: (1) --mm-processor-kwargs on vLLM server, (2) --max_image_pixels on client.",
                    err_msg,
                )
            return None
        self._record_last_response_meta(response, last_response_meta_ref)
        content = response.choices[0].message.content
        if content:
            return content
        if self.logger:
            choice = response.choices[0] if response.choices else None
            self.logger.warning(
                "Policy vLLM returned empty content. finish_reason=%s, usage=%s",
                getattr(choice, "finish_reason", None) if choice else None,
                getattr(response, "usage", None),
            )
        return None

    def _single_vllm_request(
        self,
        payload: Dict,
        model: str,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        last_response_meta_ref: Optional[Dict],
    ) -> Optional[str]:
        if self.profile_policy_ttft:
            try:
                return self._single_vllm_streaming_request(
                    payload,
                    model,
                    current_step_tokens_ref,
                    policy_tokens_ref,
                    last_response_meta_ref,
                )
            except Exception as exc:
                if parse_context_length_error(str(exc)) is not None:
                    raise
                self._record_policy_request_profile(
                    {
                        "mode": "stream_error_fallback",
                        "error": str(exc)[:500],
                    }
                )
                if self.logger:
                    self.logger.warning(
                        "Policy TTFT streaming profile failed; falling back to non-stream vLLM request: %s",
                        exc,
                    )
        send_start = time.time()
        response = self._create_with_remote_media(
            self.vllm_policy_client,
            remote_media_for("POLICY_REMOTE_MEDIA"),
            **self._build_vllm_create_kwargs(payload, model),
        )
        self._log_vllm_round_trip(payload["messages"], time.time() - send_start)
        self._log_policy_usage(response)
        self._track_llm_usage(response, current_step_tokens_ref, policy_tokens_ref)
        return self._extract_vllm_content(response, last_response_meta_ref)

    def _maybe_restart_vllm_for_context_length(self, exc: Exception) -> bool:
        context_error = parse_context_length_error(str(exc))
        if context_error is None:
            return False
        if not self.vllm_policy_base_url:
            if self.logger:
                self.logger.error(
                    "Context length exceeded, but policy vLLM base URL is unknown: %s",
                    exc,
                )
            return False

        max_attempts = int(
            os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_MAX_ATTEMPTS", "2")
        )
        if self._vllm_context_restart_attempts >= max_attempts:
            if self.logger:
                self.logger.error(
                    "Context length exceeded after %d vLLM context restart attempt(s): %s",
                    self._vllm_context_restart_attempts,
                    exc,
                )
            return False

        self._vllm_context_restart_attempts += 1
        try:
            return restart_vllm_for_context_length(
                self.vllm_policy_base_url,
                context_error,
                logger=self.logger,
            )
        except Exception as restart_exc:
            if self.logger:
                self.logger.error(
                    "Context-length vLLM restart failed: %s",
                    restart_exc,
                )
            return False

    def _execute_vllm_requests(
        self,
        payload: Dict,
        model: str,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        last_response_meta_ref: Optional[Dict],
    ) -> List[str]:
        n = payload.get("n", 1)
        responses: List[str] = []
        last_exc = None

        def request_fn() -> Optional[str]:
            return self._single_vllm_request(
                payload,
                model,
                current_step_tokens_ref,
                policy_tokens_ref,
                last_response_meta_ref,
            )

        if n >= 3:
            if self.logger:
                self.logger.info("Executing %d requests in parallel", n)
            with ThreadPoolExecutor(max_workers=n) as executor:
                futures = [executor.submit(request_fn) for _ in range(n)]
                for future in as_completed(futures):
                    try:
                        content = future.result()
                        if content:
                            responses.append(content)
                    except Exception as exc:
                        last_exc = exc
                        if self.logger:
                            self.logger.warning(
                                "Failed to get response in parallel batch: %s",
                                exc,
                            )
        else:
            for _ in range(n):
                try:
                    content = request_fn()
                    if content:
                        responses.append(content)
                except Exception as exc:
                    last_exc = exc
                    if self.logger:
                        self.logger.warning(
                            "Failed to get response in sequential batch: %s",
                            exc,
                        )
        if responses:
            return responses
        if last_exc is not None:
            raise last_exc
        return [""]

    def _call_vllm(
        self,
        payload: Dict,
        model: str,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        last_response_meta_ref: Optional[Dict],
    ) -> List[str]:
        retry_start = time.time()
        while True:
            try:
                return self._execute_vllm_requests(
                    payload,
                    model,
                    current_step_tokens_ref,
                    policy_tokens_ref,
                    last_response_meta_ref,
                )
            except Exception as exc:
                err_str = str(exc)
                if self._maybe_restart_vllm_for_context_length(exc):
                    continue
                if parse_context_length_error(err_str) is not None:
                    if self.logger:
                        self.logger.error(
                            "Context length exceeded (non-retryable): %s",
                            exc,
                        )
                    raise
                elapsed = time.time() - retry_start
                remaining = VLLM_UNAVAILABLE_TIMEOUT - elapsed
                if remaining <= 0:
                    if self.logger:
                        self.logger.error(
                            "vLLM policy call failed after %.0fs of retries: %s",
                            elapsed,
                            exc,
                        )
                    raise VLLMUnavailableError(
                        "vLLM policy call failed after "
                        f"{elapsed:.0f}s of retries: {exc}",
                        role="policy",
                        elapsed_s=elapsed,
                        original_error=str(exc),
                    ) from exc
                wait = min(VLLM_UNAVAILABLE_RETRY_INTERVAL, remaining)
                if self.logger:
                    self.logger.warning(
                        "vLLM unavailable (%s). Retrying in %.0fs (%.0fs/%.0fs elapsed)...",
                        exc,
                        wait,
                        elapsed,
                        VLLM_UNAVAILABLE_TIMEOUT,
                    )
                sleep_start = time.time()
                time.sleep(wait)
                self._record_vllm_unavailable_wait(
                    "policy",
                    time.time() - sleep_start,
                )

    def _call_openai(
        self,
        payload: Dict,
        model: str,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
    ) -> List[str]:
        if not (model.startswith("gpt") or "o3" in model):
            raise SystemExit(
                f"Unsupported model: {model}. Use OpenAI API (gpt/o3) or enable vLLM policy."
            )
        response = requests.post(
            OPENAI_API_URL,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {OPENAI_API_KEY}",
            },
            proxies=proxies,
            json=payload,
        )
        if response.status_code != 200:
            time.sleep(5)
            return [""]
        response_json = response.json()
        if "usage" in response_json:
            self._track_llm_usage(
                response_json["usage"],
                current_step_tokens_ref,
                policy_tokens_ref,
            )
        return [
            response_json["choices"][idx]["message"]["content"]
            for idx in range(len(response_json["choices"]))
        ]

    def call_llm(
        self,
        payload: Dict,
        model: str,
        current_step_tokens_ref: Optional[Dict] = None,
        policy_tokens_ref: Optional[Dict] = None,
        last_response_meta_ref: Optional[Dict] = None,
    ) -> List[str]:
        """Call the configured LLM backend and return response content strings."""
        if isinstance(payload, dict) and isinstance(payload.get("messages"), list):
            messages, duplicate_screenshots = deduplicate_prompt_screenshots(
                payload["messages"]
            )
            if duplicate_screenshots:
                payload = dict(payload)
                payload["messages"] = messages
                if self.logger:
                    self.logger.info(
                        "LLM payload replaced %d duplicate screenshot(s) "
                        "with text references",
                        duplicate_screenshots,
                    )
        if self.use_vllm_policy and self.vllm_policy_client:
            return self._call_vllm(
                payload,
                model,
                current_step_tokens_ref,
                policy_tokens_ref,
                last_response_meta_ref,
            )
        return self._call_openai(
            payload,
            model,
            current_step_tokens_ref,
            policy_tokens_ref,
        )

    @staticmethod
    def _grounding_resize_factor() -> int:
        """Resize factor matching the grounding checkpoint's patch x merge size."""
        model_name = GTA1_MODEL_NAME or resolve_model_from_vllm(GTA1_SERVICE_URL)
        return get_resize_factor(model_name)

    @staticmethod
    def _detect_grounding_type() -> str:
        """Return grounding model type: 'kv_ground', 'ui_venus', 'mai_ui', or 'default'."""
        model_name = GTA1_MODEL_NAME or resolve_model_from_vllm(GTA1_SERVICE_URL)
        if model_name is None:
            return "default"
        name = model_name.lower()
        if "kv-ground" in name:
            return "kv_ground"
        if "ui-venus" in name:
            return "ui_venus"
        if "mai-ui" in name:
            return "mai_ui"
        return "default"

    def _create_grounding_client(self) -> OpenAI:
        api_key = "dummy-key" if GTA1_API_KEY in {"EMPTY", "", None} else GTA1_API_KEY
        return OpenAI(base_url=GTA1_SERVICE_URL, api_key=api_key)

    def _track_grounding_tokens(
        self,
        response: Any,
        current_step_tokens_ref: Optional[Dict],
        grounding_tokens_ref: Optional[Dict],
    ) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        total_tokens = usage.total_tokens
        # Candidate and text-span endpoint requests complete on parallel
        # threads. Keep both counters consistent and avoid lost read-modify-write
        # updates when two responses finish together.
        with self._token_accounting_lock:
            if current_step_tokens_ref is not None:
                current_step_tokens_ref["value"] += total_tokens
            if grounding_tokens_ref is not None:
                grounding_tokens_ref["value"] += total_tokens

    def _build_grounding_messages(
        self,
        image_np: np.ndarray,
        prompt_text: str,
        grounding_type: str,
    ) -> Tuple[List[Dict[str, Any]], int, int, int]:
        height, width, channels = image_np.shape
        resized_height, resized_width = smart_resize(
            height,
            width,
            factor=self._grounding_resize_factor(),
            min_pixels=DEFAULT_MIN_PIXELS,
            max_pixels=self.max_image_pixels_grounding,
        )
        assert channels == 3
        image_base64 = encode_numpy_image_to_base64(image_np)
        image_content = {
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{image_base64}"},
        }
        if grounding_type == "kv_ground":
            messages = [
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": KV_GROUND_GROUNDING_SYSTEM_PROMPT}
                    ],
                },
                {
                    "role": "user",
                    "content": [image_content, {"type": "text", "text": prompt_text}],
                },
            ]
            max_tokens = 512
        elif grounding_type == "ui_venus":
            messages = [
                {
                    "role": "user",
                    "content": [
                        image_content,
                        {
                            "type": "text",
                            "text": UI_VENUS_GROUNDING_PROMPT.replace(
                                "{}", prompt_text, 1
                            ),
                        },
                    ],
                }
            ]
            max_tokens = 256
        elif grounding_type == "mai_ui":
            messages = [
                {"role": "system", "content": MAI_UI_GROUNDING_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": prompt_text}, image_content],
                },
            ]
            max_tokens = MAX_TOKENS_GROUNDING
        else:
            messages = [
                {"role": "system", "content": GROUNDING_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Image resolution: height {resized_height}, width {resized_width}.\n"
                                f"{prompt_text}"
                            ),
                        },
                        image_content,
                    ],
                },
            ]
            max_tokens = 100
        messages, duplicate_screenshots = deduplicate_prompt_screenshots(messages)
        if duplicate_screenshots and self.logger:
            self.logger.info(
                "Grounding prompt replaced %d duplicate screenshot(s) "
                "with text references",
                duplicate_screenshots,
            )
        if self.log_prompts_fn is not None:
            self.log_prompts_fn("grounding", messages)
        return messages, max_tokens, resized_height, resized_width

    def _call_grounding_model(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: int,
    ) -> Any:
        model_name = GTA1_MODEL_NAME or resolve_model_from_vllm(GTA1_SERVICE_URL)
        if model_name is None:
            raise ValueError(
                "Cannot determine grounding model name. Either set GTA1_MODEL_NAME "
                "or ensure the grounding vLLM server is running at " + GTA1_SERVICE_URL
            )
        vllm_client = self._create_grounding_client()
        retry_start = time.time()
        while True:
            try:
                return self._create_with_remote_media(
                    vllm_client,
                    remote_media_for("GTA1_REMOTE_MEDIA"),
                    model=model_name,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=0,
                    n=1,
                )
            except Exception as exc:
                elapsed = time.time() - retry_start
                remaining = VLLM_UNAVAILABLE_TIMEOUT - elapsed
                if remaining <= 0:
                    if self.logger:
                        self.logger.error(
                            "Grounding vLLM call failed after %.0fs of retries: %s",
                            elapsed,
                            exc,
                        )
                    raise VLLMUnavailableError(
                        "Grounding vLLM call failed after "
                        f"{elapsed:.0f}s of retries: {exc}",
                        role="grounding",
                        elapsed_s=elapsed,
                        original_error=str(exc),
                    ) from exc
                wait = min(VLLM_UNAVAILABLE_RETRY_INTERVAL, remaining)
                if self.logger:
                    self.logger.warning(
                        "Grounding vLLM unavailable (%s). Retrying in %.0fs (%.0fs/%.0fs elapsed)...",
                        exc,
                        wait,
                        elapsed,
                        VLLM_UNAVAILABLE_TIMEOUT,
                    )
                sleep_start = time.time()
                time.sleep(wait)
                self._record_vllm_unavailable_wait(
                    "grounding",
                    time.time() - sleep_start,
                )
                vllm_client = self._create_grounding_client()

    def _parse_ui_venus_coordinates(
        self,
        result: str,
        prompt_text: str,
    ) -> Tuple[float, float]:
        stripped = result.strip()
        bbox_match = re.fullmatch(
            r"\[\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*\]",
            stripped,
        )
        if bbox_match:
            x1, y1, x2, y2 = (int(bbox_match.group(idx)) for idx in range(1, 5))
            return ((x1 + x2) / 2) / UI_VENUS_SCALE, ((y1 + y2) / 2) / UI_VENUS_SCALE
        point_match = re.search(r"\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]", stripped)
        if not point_match:
            raise ValueError(f"Could not parse UI-Venus grounding response: {result}")
        px, py = int(point_match.group(1)), int(point_match.group(2))
        if px == -1 and py == -1:
            raise ValueError(
                f"Element not found: '{prompt_text}' is not visible on the current screen"
            )
        return px / UI_VENUS_SCALE, py / UI_VENUS_SCALE

    def _parse_kv_ground_coordinates(
        self,
        result: str,
        prompt_text: str,
    ) -> Tuple[float, float]:
        try:
            start = result.index("<tool_call>") + len("<tool_call>")
            end = result.index("</tool_call>")
            json_str = result[start:end].strip()
            json_obj = json.loads(json_str)
            arguments = json_obj["arguments"]
            if arguments.get("action") == "refusal":
                raise ValueError(
                    f"Element not found: '{prompt_text}' is not visible on the current screen"
                )
            coordinate = arguments["coordinate"]
            x, y = coordinate[0], coordinate[1]
            if x < 0 or y < 0:
                raise ValueError(
                    f"Element not found: '{prompt_text}' is not visible on the current screen"
                )
            return x / KV_GROUND_SCALE, y / KV_GROUND_SCALE
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            if "not visible" in str(exc):
                raise
            raise ValueError(
                f"Could not parse KV-Ground grounding response: {result}"
            ) from exc

    def _parse_mai_ui_coordinates(self, result: str) -> Tuple[float, float]:
        answer_match = re.search(r"<answer>(.*?)</answer>", result, re.DOTALL)
        if answer_match:
            answer_json, _ = json.JSONDecoder().raw_decode(
                answer_match.group(1).strip()
            )
            coord = answer_json["coordinate"]
            return float(coord[0]) / MAI_UI_SCALE, float(coord[1]) / MAI_UI_SCALE
        matches = re.findall(r"\[(\d+),\s*(\d+)\]", result)
        if not matches:
            raise ValueError(f"Could not parse MAI-UI grounding response: {result}")
        return int(matches[0][0]) / MAI_UI_SCALE, int(matches[0][1]) / MAI_UI_SCALE

    def _parse_default_grounding_coordinates(
        self,
        result: str,
        resized_width: int,
        resized_height: int,
    ) -> Tuple[float, float]:
        matches = re.findall(r"\((-?\d*\.?\d+),\s*(-?\d*\.?\d+)\)", result)
        if not matches:
            raise ValueError(f"Could not parse grounding response: {result}")
        px, py = int(matches[0][0]), int(matches[0][1])
        return px / resized_width, py / resized_height

    def _parse_grounding_result(
        self,
        result: Optional[str],
        prompt_text: str,
        resized_width: int,
        resized_height: int,
        grounding_type: str,
    ) -> Tuple[float, float]:
        if result is None:
            raise ValueError("Empty response from grounding model")
        if grounding_type == "kv_ground":
            return self._parse_kv_ground_coordinates(result, prompt_text)
        if grounding_type == "ui_venus":
            return self._parse_ui_venus_coordinates(result, prompt_text)
        if grounding_type == "mai_ui":
            return self._parse_mai_ui_coordinates(result)
        return self._parse_default_grounding_coordinates(
            result,
            resized_width,
            resized_height,
        )

    def _single_grounding_call(
        self,
        image_np: np.ndarray,
        prompt_text: str,
        grounding_type: str,
        current_step_tokens_ref: Optional[Dict],
        grounding_tokens_ref: Optional[Dict],
    ) -> Tuple[float, float]:
        messages, max_tokens, resized_height, resized_width = (
            self._build_grounding_messages(image_np, prompt_text, grounding_type)
        )
        response = self._call_grounding_model(messages, max_tokens)
        self._track_grounding_tokens(
            response,
            current_step_tokens_ref,
            grounding_tokens_ref,
        )
        result = response.choices[0].message.content
        return self._parse_grounding_result(
            result,
            prompt_text,
            resized_width,
            resized_height,
            grounding_type,
        )

    def _normalize_grounding_image(self, image: Any) -> np.ndarray:
        if isinstance(image, bytes):
            return np.array(Image.open(BytesIO(image)).convert("RGB"))
        return image

    def _apply_zoom_in_grounding(
        self,
        image_np: np.ndarray,
        prompt_text: str,
        x: float,
        y: float,
        grounding_type: str,
        current_step_tokens_ref: Optional[Dict],
        grounding_tokens_ref: Optional[Dict],
        crop_ratio: float = 0.5,
    ) -> Tuple[float, float]:
        height, width = image_np.shape[:2]
        # Crop 50% width x 50% height centered on Pass-1 prediction
        # (matches KV-Ground / MAI-UI / GUI-Owl-1.5 zoom-in strategy)
        crop_w = int(width * crop_ratio)
        crop_h = int(height * crop_ratio)
        center_x, center_y = int(x * width), int(y * height)
        x1 = max(0, min(center_x - crop_w // 2, width - crop_w))
        y1 = max(0, min(center_y - crop_h // 2, height - crop_h))
        x2 = min(width, x1 + crop_w)
        y2 = min(height, y1 + crop_h)
        cropped = image_np[y1:y2, x1:x2]
        # Resize crop back to original dimensions so model sees 2x zoom
        from PIL import Image as PILImage

        crop_pil = PILImage.fromarray(cropped).resize((width, height), PILImage.LANCZOS)
        crop_resized = np.array(crop_pil)
        rx, ry = self._single_grounding_call(
            crop_resized,
            prompt_text,
            grounding_type,
            current_step_tokens_ref,
            grounding_tokens_ref,
        )
        # Map back to original image coordinates
        return (
            (x1 + rx * (x2 - x1)) / width,
            (y1 + ry * (y2 - y1)) / height,
        )

    def create_grounding_request_fn(
        self,
        current_step_tokens_ref: Optional[Dict] = None,
        grounding_tokens_ref: Optional[Dict] = None,
    ) -> Callable:
        """Create and return a grounding request function."""
        grounding_type = self._detect_grounding_type()

        def request_vllm(image, prompt):
            image_np = self._normalize_grounding_image(image)
            prompt = strip_grounding_action_prefix(prompt)
            x, y = self._single_grounding_call(
                image_np,
                prompt,
                grounding_type,
                current_step_tokens_ref,
                grounding_tokens_ref,
            )
            if self.zoom_in:
                x, y = self._apply_zoom_in_grounding(
                    image_np,
                    prompt,
                    x,
                    y,
                    grounding_type,
                    current_step_tokens_ref,
                    grounding_tokens_ref,
                )
            return x, y

        return request_vllm
