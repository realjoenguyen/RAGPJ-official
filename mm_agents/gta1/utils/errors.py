"""Shared error types for GTA1 agent and worker infrastructure."""


class InstanceFailedError(Exception):
    """Raised when a task/setup fails on this instance so the worker should stop and not reuse it."""


class PolicyCandidateBatchExhaustedError(RuntimeError):
    """Raised when policy retries never produce a valid candidate batch."""

    def __init__(
        self,
        message: str,
        *,
        error_messages=None,
        retry_candidate_actions=None,
        raw_text: str = "",
    ):
        self.error_messages = list(error_messages or [])
        self.retry_candidate_actions = list(retry_candidate_actions or [])
        self.raw_text = raw_text or ""
        super().__init__(message)


class VLLMUnavailableError(RuntimeError):
    """Raised when a vLLM backend stays unavailable past its retry timeout."""

    def __init__(
        self,
        message: str,
        *,
        role: str = "vllm",
        elapsed_s: float | None = None,
        original_error: str | None = None,
    ):
        self.role = role
        self.elapsed_s = elapsed_s
        self.original_error = original_error
        super().__init__(message)
