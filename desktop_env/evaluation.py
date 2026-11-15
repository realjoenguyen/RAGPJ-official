from __future__ import annotations

import inspect
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, cast

logger = logging.getLogger("desktopenv.env")

Metric = Callable[..., float]
Getter = Callable[[Any, Dict[str, Any]], Any]
MetricOrList = Union[Metric, List[Metric]]
GetterOrList = Union[Getter, List[Optional[Getter]]]


def _normalize_metric_return(
    ret: Union[float, Tuple[float, Optional[str]]],
) -> Tuple[float, Optional[str]]:
    """If metric returns (score, details), return as-is; else (score, None)."""
    if isinstance(ret, tuple) and len(ret) == 2:
        return (float(ret[0]), ret[1] if ret[1] else None)
    return (float(ret), None)


def _metric_name(metric_fn: Callable[..., Any]) -> str:
    """Best-effort readable metric name for logs/details."""
    name = getattr(metric_fn, "__name__", None)
    if isinstance(name, str) and name:
        return name
    return str(metric_fn)


def _short_repr(value: Any, max_len: int = 1600) -> str:
    """Truncate very large reprs to keep evaluation_details readable."""
    text = repr(value)
    if len(text) <= max_len:
        return text
    remaining = len(text) - max_len
    return f"{text[:max_len]}... <truncated {remaining} chars>"


def _format_metric_failure_details(
    metric_fn: Callable[..., Any],
    score: float,
    detail: Optional[str],
    result_state: Any,
    expected_state: Any,
    has_expected: bool,
) -> str:
    """
    Build a less-misleading failure explanation.

    Important: expected/result values below are metric inputs; they are not
    necessarily an equality rule unless the metric itself enforces one.
    """
    metric = _metric_name(metric_fn)
    lines: List[str] = [f"Metric '{metric}' returned {score:.1f} (failure)."]
    if detail:
        lines.append(f"Metric detail: {detail}")
    if has_expected:
        lines.append(f"Metric expected input: {_short_repr(expected_state)}")
        lines.append(f"Metric result input: {_short_repr(result_state)}")
        lines.append(
            "Note: expected/result above are metric inputs, not a direct filename/text equality check unless defined by this metric."
        )
        if isinstance(expected_state, str) and isinstance(result_state, str):
            lines.append(
                "For file-based metrics, these are local comparison paths; basename differences alone do not imply failure unless the metric explicitly checks filenames."
            )
    elif result_state is not None:
        lines.append(f"Metric result input: {_short_repr(result_state)}")
    return "\n".join(lines)


def _metric_accepts_expected(metric_fn: Callable[..., Any]) -> bool:
    """True if the metric has a second positional parameter (result, expected/rule)."""
    try:
        sig = inspect.signature(metric_fn)
    except (ValueError, TypeError):
        return True  # be conservative: pass expected
    params = list(sig.parameters.values())
    # Count positional-or-keyword (or positional-only) params before *args/**kwargs
    n = 0
    for p in params:
        if p.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            break
        n += 1
    return n >= 2


def _try_postconfig_flask_recovery(env) -> bool:
    """SSH-restart Flask on the guest and verify it responds.

    Flask occasionally wedges (TCP accepts, HTTP read times out) while the VM
    itself stays alive — pre-eval QMP+QGA+screendump pass, but setup() hits the
    SETUP_CONNECT_MAX_TIME_SEC cap on the readiness probe. Restarting the
    guest HTTP server out-of-band via SSH unwedges it.
    """
    import requests

    from desktop_env.controllers.host_control import restart_guest_http_server

    vm_ip = getattr(env, "vm_ip", None)
    provider = getattr(env, "provider", None)
    ssh_port = getattr(provider, "ssh_port", None) if provider is not None else None
    if not vm_ip or not ssh_port:
        logger.warning(
            "Postconfig Flask recovery skipped: vm_ip=%r ssh_port=%r",
            vm_ip,
            ssh_port,
        )
        return False

    if not restart_guest_http_server(
        vm_ip, int(ssh_port), context="postconfig-setup", wait_s=5.0
    ):
        logger.warning("Postconfig Flask recovery: SSH restart command failed")
        return False

    http_server = (
        getattr(env.setup_controller, "http_server", None)
        or f"http://{vm_ip}:{getattr(env, 'server_port', 5000)}"
    )
    deadline = time.time() + 30.0
    while time.time() < deadline:
        try:
            r = requests.get(f"{http_server}/platform", timeout=(3, 5))
            if r.status_code == 200:
                logger.info("Postconfig Flask recovery: /platform OK after restart")
                return True
        except Exception as e:
            logger.debug("Flask not yet responsive: %s", e)
        time.sleep(2)
    logger.warning("Postconfig Flask recovery: /platform never returned 200")
    return False


def evaluate_env(env) -> float:
    """
    Evaluate whether the task is successfully completed.

    Optional human-readable feedback is stored in env._last_evaluation_details
    and used by runners for evaluation_details.txt.
    """
    env._last_evaluation_details = None

    postconfig = env.evaluator.get("postconfig", [])
    # Do not run setup when postconfig is empty.
    # For singularity, avoid debug-mode cleanup during evaluation because it can
    # kill Chrome/CDP just before evaluators query open tabs.
    if postconfig:
        run_debug_cleanup = env.provider_name != "singularity"
        setup_ok: Optional[bool] = None
        recovery_attempted = False
        while True:
            try:
                setup_ok = env.setup_controller.setup(
                    postconfig,
                    env.enable_proxy,
                    run_debug_reuse_cleanup=run_debug_cleanup,
                )
            except Exception as e:
                err_msg = str(e)
                # Two failure modes both mean "agent didn't produce the expected artifact":
                # - "strict mismatch": wmctrl found window but focus went elsewhere
                # - "Activate window failed ... 500 ... unknown error": exhausted 60x2s
                #   retries because the target window never existed.
                if (
                    "Activate window strict mismatch" in err_msg
                    or "Activate window failed" in err_msg
                ):
                    logger.warning(
                        "Postconfig activate_window could not locate target — scoring 0: %s",
                        err_msg,
                    )
                    env._last_evaluation_details = (
                        f"Postconfig activate_window failed (score=0): {err_msg}"
                    )
                    return 0.0
                raise
            if setup_ok or recovery_attempted:
                break
            # First setup returned False — Flask may be wedged. Try one SSH-based
            # restart + retry before failing the task.
            recovery_attempted = True
            logger.warning(
                "Postconfig setup failed; attempting Flask restart via SSH and retrying once"
            )
            if not _try_postconfig_flask_recovery(env):
                break
        if setup_ok is False:
            env._last_evaluation_details = "Postconfig setup failed before evaluation (VM unreachable or setup controller unavailable)."
            raise RuntimeError(env._last_evaluation_details)
        env.is_environment_used = True

    if env.evaluator["func"] == "infeasible":
        if len(env.action_history) > 0:
            last_action = env.action_history[-1]
            if last_action == "FAIL" or (
                isinstance(last_action, dict)
                and last_action.get("action_type") == "FAIL"
            ):
                return 1
        env._last_evaluation_details = (
            "Task is marked infeasible in the dataset; agent did not emit FAIL action."
        )
        return 0

    resolver = getattr(env, "_resolve_evaluator_functions", None)
    if callable(resolver):
        resolver()

    if len(env.action_history) > 0:
        last_action = env.action_history[-1]
        if last_action == "FAIL" or (
            isinstance(last_action, dict) and last_action.get("action_type") == "FAIL"
        ):
            if env._last_evaluation_details is None:
                env._last_evaluation_details = "Agent emitted FAIL action."
            return 0

    if isinstance(env.metric, list):
        # Multiple metrics to evaluate whether the task is successfully completed
        results = []
        details_list = []
        result_getters = cast(List[Getter], env.result_getter)
        expected_getters = cast(List[Optional[Getter]], env.expected_getter)
        metric_opts_list = cast(List[Dict[str, Any]], env.metric_options)
        assert len(env.metric) == len(result_getters), (
            "The number of metrics and result getters must be the same"
        )
        if "expected" in env.evaluator:
            assert len(env.metric) == len(expected_getters), (
                "The number of metrics and expected getters must be the same"
            )
        for idx, metric_fn in enumerate(env.metric):
            try:
                config = env.evaluator["result"][idx]
                result_state = result_getters[idx](env, config)
            except FileNotFoundError:
                logger.error("File not found!")
                env._last_evaluation_details = "File not found."
                if env.metric_conj == "and":
                    return 0
                result_state = None

            if (
                "expected" in env.evaluator
                and expected_getters
                and env.evaluator["expected"]
            ):
                getter_fn = expected_getters[idx]
                expected_state = (
                    getter_fn(env, env.evaluator["expected"][idx])
                    if getter_fn is not None
                    else None
                )
            else:
                expected_state = None
            opts = metric_opts_list[idx]
            try:
                if _metric_accepts_expected(metric_fn):
                    raw = metric_fn(result_state, expected_state, **opts)
                else:
                    raw = metric_fn(result_state, **opts)
            except (FileNotFoundError, OSError, Exception) as e:
                logger.error(f"Metric {_metric_name(metric_fn)} failed: {e}")
                raw = (0.0, f"Metric error: {e}")

            score, detail = _normalize_metric_return(raw)
            if detail:
                details_list.append(f"[{idx}] {_metric_name(metric_fn)}: {detail}")

            if env.metric_conj == "and" and score == 0.0:
                has_expected = (
                    "expected" in env.evaluator
                    and env.expected_getter
                    and env.evaluator["expected"]
                )
                msg = _format_metric_failure_details(
                    metric_fn=metric_fn,
                    score=score,
                    detail=detail,
                    result_state=result_state,
                    expected_state=expected_state,
                    has_expected=bool(has_expected),
                )
                env._last_evaluation_details = msg
                return 0
            elif env.metric_conj == "or" and score == 1.0:
                return 1
            else:
                results.append(score)

        env._last_evaluation_details = "\n".join(details_list) if details_list else None
        return sum(results) / len(results) if env.metric_conj == "and" else max(results)
    else:
        # Single metric to evaluate whether the task is successfully completed
        result_getter_fn = cast(Getter, env.result_getter)
        try:
            result_state = result_getter_fn(env, env.evaluator["result"])
        except FileNotFoundError:
            logger.error("File not found!")
            env._last_evaluation_details = "File not found."
            return 0

        metric_opts = cast(Dict[str, Any], env.metric_options)
        if (
            "expected" in env.evaluator
            and env.expected_getter
            and env.evaluator["expected"]
        ):
            expected_getter_fn = cast(Getter, env.expected_getter)
            expected_state = expected_getter_fn(env, env.evaluator["expected"])
        else:
            expected_state = None
        metric_fn = cast(Metric, env.metric)
        try:
            if _metric_accepts_expected(metric_fn):
                raw = metric_fn(result_state, expected_state, **metric_opts)
            else:
                raw = metric_fn(result_state, **metric_opts)
        except Exception as e:
            logger.error("Metric %s failed: %s", _metric_name(metric_fn), e)
            raw = (0.0, f"Metric error: {e}")

        score, detail = _normalize_metric_return(raw)
        if score == 0.0:
            has_expected = (
                "expected" in env.evaluator
                and env.expected_getter
                and env.evaluator["expected"]
                and expected_state is not None
            )
            env._last_evaluation_details = _format_metric_failure_details(
                metric_fn=metric_fn,
                score=score,
                detail=detail,
                result_state=result_state,
                expected_state=expected_state,
                has_expected=bool(has_expected),
            )
        else:
            env._last_evaluation_details = detail
        return score
