"""QEMU process ownership checks for parallel GT rollout cleanup."""

from __future__ import annotations

import os
import shlex
from typing import Iterable, Mapping, Set

from desktop_env.qemu_crash_logging import QEMU_KILL_AUDIT_ENV


# Reap scripts fork ps/pgrep/readlink on the VM host; loaded hosts fork slowly
# and the local launcher pays Python startup from NFS, so keep this generous.
REAP_HOST_TIMEOUT_S = 60
REAP_DISCOVERY_RETRIES = 5
REAP_DISCOVERY_INTERVAL_S = 0.2


def _clean_words(values: Iterable[str]) -> list[str]:
    return [str(value).strip() for value in values if str(value).strip()]


def _quote_words(values: Iterable[str]) -> str:
    return " ".join(shlex.quote(value) for value in _clean_words(values))


def _clean_ports(values: Iterable[int | str]) -> list[str]:
    ports: list[str] = []
    for value in values:
        try:
            port = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if port > 0:
            ports.append(str(port))
    return ports


_BROAD_OWNER_BASENAMES = frozenset(
    {
        "",
        ".",
        "..",
        "storage",
        "instance",
        "overlay",
        "vmstate",
        "upper",
        "gt_rollout_overlays",
        "gt_rollout_warm_overlays",
        "gt_rollout_vmstate_copies",
        "qmp_vmstate",
        "tmp",
        "var",
        "run",
    }
)


def _clean_owned_artifacts(values: Iterable[str]) -> set[str]:
    """Keep only exact artifact paths suitable for QEMU identity matching."""
    artifacts: set[str] = set()
    for value in values:
        path = str(value or "").strip()
        if not path or "\x00" in path:
            continue
        normalized = path.rstrip("/") or "/"
        basename = normalized.rsplit("/", 1)[-1]
        if (
            not normalized.startswith("/")
            or "|" in normalized
            or normalized in {"/", "/storage", "/instance", "/overlay", "/vmstate"}
        ):
            continue
        basename_lower = basename.lower()
        parent_components = {
            component.lower() for component in normalized.strip("/").split("/")[:-1]
        }
        broad_parent = any(
            component in _BROAD_OWNER_BASENAMES
            or any(
                marker in component
                for marker in ("storage", "instance", "overlay", "vmstate")
            )
            for component in parent_components
        )
        if basename_lower in _BROAD_OWNER_BASENAMES or (
            "." not in basename and broad_parent
        ):
            continue
        artifacts.add(normalized)
    return artifacts


def _clean_pid_identity_words(
    pid_words: Iterable[str],
    artifact_paths: Set[str],
    pid_identities: Mapping[str, Iterable[str]] | None,
) -> list[str]:
    """Build PID/token pairs used to reject PID reuse during reaping.

    A numeric PID is only a candidate allowlist. Each candidate must also
    prove ownership of an exact artifact token in its current cmdline or fd
    table. Explicit per-PID metadata narrows ownership; missing metadata never
    falls back to the full artifact set, while omitted metadata keeps legacy
    artifact matching for QEMU candidates.
    """
    identity_words: list[str] = []
    identity_map = pid_identities or {}
    for pid in _clean_words(pid_words):
        if pid_identities is None:
            tokens = artifact_paths
        else:
            raw_tokens = identity_map.get(pid)
            if raw_tokens is None:
                tokens = set()
            else:
                if isinstance(raw_tokens, Mapping):
                    raw_tokens = (
                        raw_tokens.get("artifact_tokens")
                        or raw_tokens.get("tokens")
                        or raw_tokens.get("cmdline_tokens")
                        or []
                    )
                if isinstance(raw_tokens, (str, bytes)):
                    raw_tokens = [raw_tokens]
                tokens = _clean_owned_artifacts(raw_tokens) & artifact_paths
        for token in sorted(tokens):
            identity_words.append(f"{pid}|{token}")
    return identity_words


def build_verified_qemu_kill_script(
    pids: Iterable[str],
    owned_paths: Set[str],
    *,
    pid_identities: Mapping[str, Iterable[str]] | None = None,
    scan_all_user_qemu: bool = True,
    defer_qemu: bool = False,
) -> str:
    """Return shell that kills only QEMU pids owning registered overlay files."""
    pid_words = _clean_words(pids)
    if not pid_words:
        pid_array = ""
    else:
        pid_array = _quote_words(pid_words)
    artifact_paths = _clean_owned_artifacts(owned_paths)
    if not artifact_paths:
        return "verified=''; verified_sids=''; true"

    # ``None`` means the caller has no per-PID metadata and permits the
    # legacy exact QEMU/artifact probe. An explicit empty mapping is strict
    # when candidate PIDs exist, but an empty PID set has no process identity
    # to constrain; exact artifact matching remains the safe recovery path
    # for a launcher whose PID publication was interrupted.
    identity_metadata = pid_identities if pid_words else None
    path_array = _quote_words(sorted(artifact_paths))
    identity_array = _quote_words(
        _clean_pid_identity_words(pid_words, artifact_paths, identity_metadata)
    )
    audit_path = os.environ.get(QEMU_KILL_AUDIT_ENV, "").strip()
    audit_definition = "_audit_signal() { return 0; }; "
    if audit_path:
        audit_definition = (
            "_audit_signal() { "
            f"audit_path={shlex.quote(audit_path)}; "
            '[ -n "$audit_path" ] || return 0; '
            'audit_sig="$1"; audit_role="$2"; audit_pid="$3"; audit_caller="$4"; '
            "audit_ts=$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ 2>/dev/null || date -u +%Y-%m-%dT%H:%M:%SZ); "
            'audit_starttime=$(awk "{print \\$22}" "/proc/$audit_pid/stat" 2>/dev/null || true); '
            'audit_sid=$(ps -o sid= -p "$audit_pid" 2>/dev/null | tr -d " " || true); '
            "audit_host=$(hostname 2>/dev/null || printf unknown); "
            'audit_artifact="${owned_paths[*]}"; '
            'audit_escape() { printf "%s" "$1" | tr \'\\r\\n\\"\' \'___\'; }; '
            'audit_caller=$(audit_escape "$audit_caller"); '
            'audit_role=$(audit_escape "$audit_role"); '
            'audit_host=$(audit_escape "$audit_host"); '
            'audit_artifact=$(audit_escape "$audit_artifact"); '
            'audit_qmp=$(audit_escape "${OSWORLD_QMP_PORT:-}"); '
            'audit_line=$(printf "{\\"timestamp\\":\\"%s\\",\\"caller\\":\\"%s\\",\\"role\\":\\"%s\\",\\"pid\\":%s,\\"starttime\\":\\"%s\\",\\"sid\\":\\"%s\\",\\"signal\\":\\"%s\\",\\"host\\":\\"%s\\",\\"qmp\\":\\"%s\\",\\"artifact\\":\\"%s\\"}\\n" '
            '"$audit_ts" "$audit_caller" "$audit_role" "$audit_pid" '
            '"$audit_starttime" "$audit_sid" "$audit_sig" "$audit_host" '
            '"$audit_qmp" "$audit_artifact"); '
            '(timeout 1 sh -c \'printf "%s\\n" "$1" >> "$2"\' _ "$audit_line" "$audit_path" >/dev/null 2>&1 || true) & '
            "}; "
        )
    # Launchers are session leaders (local ``start_new_session`` or remote
    # ``setsid``), so session membership is the bounded ownership scope. This
    # survives launcher exit/reparenting without walking every foreign QEMU's
    # ancestry.
    session_qemu_scan = (
        "reap_unverified_candidates=0; "
        "reap_unverified_quiet=1; "
        'for candidate_pid in "${candidate_pids[@]}"; do '
        'case "$candidate_pid" in ""|*[!0-9]*) continue;; esac; '
        "candidate_qemu_found=0; "
        "candidate_qemu_rejected=0; "
        "session_pending=0; "
        '_candidate_pid_is_qemu_cached "$candidate_pid"; qemu_status=$?; '
        'case "$qemu_status" in '
        '0) _candidate_pid_has_identity "$candidate_pid"; identity_status=$?; '
        'case "$identity_status" in '
        '0) _append_verified "$candidate_pid" || reap_probe_failed=1; candidate_qemu_found=1;; '
        "1) candidate_qemu_rejected=1;; *) reap_probe_failed=1;; esac;; "
        "1) ;; *) reap_probe_failed=1;; "
        "esac; "
        'session_pids=$(pgrep -s "$candidate_pid" 2>/dev/null); session_status=$?; '
        'case "$session_status" in '
        '1) session_pids="";; '
        "0) ;; "
        "*) reap_probe_failed=1; continue;; "
        "esac; "
        "for p in $session_pids; do "
        '[ "$p" = "$$" ] && continue; '
        '_pid_in_candidate_session "$p" "$candidate_pid"; scope_status=$?; '
        '[ "$scope_status" -eq 0 ] || { '
        '_pid_is_live_session_member "$p"; member_status=$?; '
        'case "$member_status" in 0|3) session_pending=1;; 1) ;; *) ;; esac; '
        "continue; "
        "}; "
        '_candidate_pid_is_qemu_cached "$p"; qemu_status=$?; '
        'case "$qemu_status" in '
        "0) ;; "
        '1) _pid_is_live_session_member "$p"; member_status=$?; '
        'case "$member_status" in 0|3) session_pending=1;; 1) ;; *) ;; esac; '
        "continue;; "
        "*) reap_probe_failed=1; continue;; "
        "esac; "
        '_candidate_pid_has_identity "$p"; identity_status=$?; '
        'case "$identity_status" in '
        '0) _append_verified "$p" || reap_probe_failed=1; candidate_qemu_found=1;; '
        "1) candidate_qemu_rejected=1;; *) reap_probe_failed=1;; esac; "
        "done; "
        '[ "$candidate_qemu_rejected" -ne 0 ] && reap_probe_failed=1; '
        '[ "$candidate_qemu_found" -eq 0 ] && { '
        "reap_unverified_candidates=1; "
        '[ "$session_pending" -eq 1 ] && reap_pending=1; '
        '[ "$session_pending" -eq 1 ] && reap_unverified_quiet=0; '
        '[ "$session_pending" -eq 0 ] && [ -d "/proc/$candidate_pid" ] && { '
        '_pid_is_live_session_member "$candidate_pid"; member_status=$?; '
        'case "$member_status" in '
        "0|3) reap_pending=1; reap_unverified_quiet=0;; "
        "1) ;; *) ;; "
        "esac; "
        "}; "
        "}; "
        "done; "
    )
    all_qemu_scan = (
        'qemu_scan=$(pgrep -u "$(id -u)" -f qemu-system 2>/dev/null); '
        "qemu_scan_status=$?; "
        'case "$qemu_scan_status" in '
        '0) ;; 1) qemu_scan="";; *) reap_probe_failed=1; qemu_scan="";; esac; '
        "for p in $qemu_scan; do "
        # A global sweep is only a recovery path for exact argv ownership.
        # Read cmdline before any QEMU probe so foreign QEMUs never incur an
        # fd-table or process-tree probe.
        '_pid_cmdline_matches_registered_artifact "$p"; argv_status=$?; '
        '[ "$argv_status" -eq 0 ] || continue; '
        # pgrep -f matches the complete command line. The Apptainer
        # launcher can therefore appear in this QEMU scan because its argv
        # contains the embedded qemu-system command. Only a process whose
        # current comm is actually QEMU may enter artifact matching.
        '_candidate_pid_is_qemu_cached "$p"; candidate_qemu_status=$?; '
        'case "$candidate_qemu_status" in '
        "0) ;; 1) continue;; *) reap_probe_failed=1; continue;; esac; "
        "candidate_scan_allowed=1; "
        'if [ "$candidate_pid_identities_explicit" -eq 1 ]; then '
        'for candidate_pid in "${candidate_pids[@]}"; do '
        'if [ "$candidate_pid" = "$p" ]; then '
        '_candidate_pid_has_identity "$p"; candidate_identity_status=$?; '
        'case "$candidate_identity_status" in '
        "0) ;; 1) reap_probe_failed=1; candidate_scan_allowed=0;; "
        "*) reap_probe_failed=1; candidate_scan_allowed=0;; esac; "
        "break; "
        "fi; "
        "done; "
        "fi; "
        '[ "$candidate_scan_allowed" -eq 1 ] || continue; '
        '_qemu_owns_registered_overlay "$p"; ownership_status=$?; '
        'case "$ownership_status" in '
        '0) _append_verified "$p" || reap_probe_failed=1;; '
        "1) ;; *) reap_probe_failed=1;; esac; "
        "done; "
        if scan_all_user_qemu
        else ""
    )
    return (
        "declare -gA qemu_probe_cached qemu_probe_status qemu_probe_comm "
        "qemu_probe_cmdline qemu_probe_fd_targets qemu_probe_matches; "
        "_reap_verified_qemu() { "
        "set +e; "
        "qemu_probe_cached=(); qemu_probe_status=(); qemu_probe_comm=(); "
        "qemu_probe_cmdline=(); qemu_probe_fd_targets=(); qemu_probe_matches=(); "
        f"_reap_defer_qemu={'1' if defer_qemu else '0'}; "
        f"owned_paths=( {path_array} ); {audit_definition}"
        f"candidate_pids=( {pid_array} ); "
        f"candidate_pid_identities=( {identity_array} ); "
        f"candidate_pid_identities_explicit={'1' if identity_metadata is not None else '0'}; "
        'reap_probe_failed="${reap_probe_failed:-0}"; '
        '_reaper_sid_output=$(ps -o sid= -p "$$" 2>/dev/null); '
        "_reaper_sid_status=$?; "
        'if [ "$_reaper_sid_status" -ne 0 ]; then reap_probe_failed=1; return 1; fi; '
        '_reaper_sid=$(printf "%s" "$_reaper_sid_output" | tr -d " "); '
        "_reaper_sid_status=$?; "
        'if [ "$_reaper_sid_status" -ne 0 ] || [ -z "$_reaper_sid" ]; then '
        "reap_probe_failed=1; return 1; fi; "
        "verified=''; "
        "verified_sids=''; "
        "verified_pid_sids=''; "
        "_append_verified_sid() { "
        'sid_output=$(ps -o sid= -p "$1" 2>/dev/null); sid_status=$?; '
        'if [ "$sid_status" -ne 0 ]; then '
        '[ -d "/proc/$1" ] || return 0; '
        "reap_probe_failed=1; return 2; fi; "
        'sid=$(printf "%s" "$sid_output" | tr -d " "); sid_status=$?; '
        'if [ "$sid_status" -ne 0 ]; then '
        '[ -d "/proc/$1" ] || return 0; '
        "reap_probe_failed=1; return 2; fi; "
        'case "$sid" in "") [ -d "/proc/$1" ] || return 0; reap_probe_failed=1; return 2;; '
        "*[!0-9]*) reap_probe_failed=1; return 2;; esac; "
        '[ "$sid" = "$_reaper_sid" ] && { reap_probe_failed=1; return 2; }; '
        'case " $verified_sids " in *" $sid "*) ;; '
        '*) verified_sids="$verified_sids $sid";; esac; '
        'case " $verified_pid_sids " in *" $1|$sid "*) ;; '
        '*) verified_pid_sids="$verified_pid_sids $1|$sid";; esac; '
        "return 0; "
        "}; "
        "_append_verified() { "
        'case " $verified " in *" $1 "*) return 0;; esac; '
        '_append_verified_sid "$1"; '
        'sid_status=$?; [ "$sid_status" -eq 0 ] || return 2; '
        'verified="$verified $1"; '
        "return 0; "
        "}; "
        "_cache_qemu_probe() { "
        'p="$1"; '
        'case "$p" in *[!0-9]*|"") return 1;; esac; '
        'if [ "${qemu_probe_cached[$p]:-0}" -eq 1 ]; then '
        'return "${qemu_probe_status[$p]}"; '
        "fi; "
        "qemu_probe_cached[$p]=1; "
        'comm_output=$(ps -o comm= -p "$p" 2>/dev/null); comm_status=$?; '
        'if [ "$comm_status" -ne 0 ]; then '
        '[ -d "/proc/$p" ] || { qemu_probe_status[$p]=1; return 1; }; '
        "qemu_probe_status[$p]=2; return 2; "
        "fi; "
        'comm="${comm_output#"${comm_output%%[![:space:]]*}"}"; '
        'comm="${comm%%[[:space:]]*}"; '
        'if [ -z "$comm" ]; then '
        '[ -d "/proc/$p" ] || { qemu_probe_status[$p]=1; return 1; }; '
        "qemu_probe_status[$p]=2; return 2; "
        "fi; "
        'qemu_probe_comm[$p]="$comm"; '
        '[ -r "/proc/$p/cmdline" ] || { '
        '[ -d "/proc/$p" ] || { qemu_probe_status[$p]=1; return 1; }; '
        "qemu_probe_status[$p]=2; return 2; }; "
        "cmdline_args=(); "
        "mapfile -d '' -t cmdline_args < \"/proc/$p/cmdline\"; cmd_status=$?; "
        'if [ "$cmd_status" -ne 0 ]; then '
        '[ -d "/proc/$p" ] || { qemu_probe_status[$p]=1; return 1; }; '
        "qemu_probe_status[$p]=2; return 2; "
        "fi; "
        "cmdline_cache=''; "
        'for arg in "${cmdline_args[@]}"; do '
        'cmdline_cache="${cmdline_cache}${#arg}:$arg"; '
        "done; "
        'qemu_probe_cmdline[$p]="$cmdline_cache"; '
        'case "$comm" in qemu|qemu-system*) ;; *) '
        'qemu_probe_fd_targets[$p]=""; qemu_probe_status[$p]=0; return 0;; esac; '
        "nl=$'\\n'; "
        'targets=$(readlink "/proc/$p/fd/"* 2>/dev/null); fd_probe_status=$?; '
        'if [ "$fd_probe_status" -ne 0 ]; then '
        'state_output=$(ps -o stat= -p "$p" 2>/dev/null); state_status=$?; '
        'if [ "$state_status" -eq 0 ]; then '
        'state=$(printf "%s" "$state_output" | tr -d " "); state_status=$?; '
        '[ "$state_status" -eq 0 ] || { qemu_probe_status[$p]=2; return 2; }; '
        'case "$state" in Z*) qemu_probe_status[$p]=1; return 1;; esac; '
        "fi; "
        '[ -d "/proc/$p" ] || { qemu_probe_status[$p]=1; return 1; }; '
        "qemu_probe_status[$p]=2; return 2; "
        "fi; "
        'targets="${nl}${targets}${nl}"; '
        'qemu_probe_fd_targets[$p]="$targets"; '
        'for path in "${owned_paths[@]}"; do '
        "artifact_match=1; "
        'for arg in "${cmdline_args[@]}"; do '
        'case "$arg" in '
        '"$path"|"$path,"*|*"=$path"|*"=$path,"*|*"=$path "*|*":$path"|*":$path,"*|*":$path "*|*\\"$path\\"|*\\"$path\\","*|*\\"=$path\\"|*\\"=$path\\","*) '
        "artifact_match=0; break;; "
        "esac; "
        "done; "
        'if [ "$artifact_match" -ne 0 ]; then '
        'case "$targets" in '
        '*"${nl}${path}${nl}"*|*"${nl}${path} (deleted)${nl}"*) artifact_match=0;; '
        "esac; "
        "fi; "
        'probe_match_key="$p|$path"; '
        'qemu_probe_matches[$probe_match_key]="$artifact_match"; '
        "done; "
        "qemu_probe_status[$p]=0; "
        "return 0; "
        "}; "
        "_refresh_qemu_probe() { "
        'p="$1"; '
        'case "$p" in *[!0-9]*|"") return 1;; esac; '
        "qemu_probe_cached[$p]=0; "
        '_cache_qemu_probe "$p"; '
        "}; "
        "_pid_matches_artifact_token_cached() { "
        'p="$1"; path="$2"; '
        '_cache_qemu_probe "$p"; probe_status=$?; '
        'case "$probe_status" in 1) return 1;; 2) return 2;; esac; '
        'probe_match_key="$p|$path"; '
        '[ "${qemu_probe_matches[$probe_match_key]:-1}" -eq 0 ] && return 0; '
        "return 1; "
        "}; "
        "_qemu_matches_artifact_token_cached() { "
        'p="$1"; path="$2"; '
        '_cache_qemu_probe "$p"; probe_status=$?; '
        'case "$probe_status" in 1) return 1;; 2) return 2;; esac; '
        'case "${qemu_probe_comm[$p]:-}" in qemu|qemu-system*) ;; *) return 1;; esac; '
        'probe_match_key="$p|$path"; '
        '[ "${qemu_probe_matches[$probe_match_key]:-1}" -eq 0 ] && return 0; '
        "return 1; "
        "}; "
        "_qemu_owns_registered_overlay_cached() { "
        'p="$1"; '
        'for path in "${owned_paths[@]}"; do '
        '_qemu_matches_artifact_token_cached "$p" "$path"; match_status=$?; '
        'case "$match_status" in 0) return 0;; 1) ;; *) return 2;; esac; '
        "done; "
        "return 1; "
        "}; "
        "_candidate_pid_has_identity_cached() { "
        'p="$1"; '
        'if [ "$candidate_pid_identities_explicit" -eq 1 ]; then '
        "recorded_candidate=0; "
        'for candidate_pid in "${candidate_pids[@]}"; do '
        '[ "$candidate_pid" = "$p" ] && { recorded_candidate=1; break; }; '
        "done; "
        '[ "$recorded_candidate" -eq 0 ] && { '
        '_qemu_owns_registered_overlay_cached "$p"; qemu_status=$?; '
        'case "$qemu_status" in 0) return 0;; 1) return 1;; *) return 2;; esac; '
        "}; "
        "fi; "
        '[ "$candidate_pid_identities_explicit" -eq 1 ] || { '
        '_qemu_owns_registered_overlay_cached "$p"; qemu_status=$?; '
        'case "$qemu_status" in 0) return 0;; 1) return 1;; *) return 2;; esac; '
        "}; "
        'for identity in "${candidate_pid_identities[@]}"; do '
        'case "$identity" in "$p|"*) '
        'token="${identity#*|}"; '
        '_pid_matches_artifact_token_cached "$p" "$token"; identity_status=$?; '
        'case "$identity_status" in 0) return 0;; 1) ;; *) return 2;; esac;; '
        "esac; "
        "done; "
        "return 1; "
        "}; "
        "_candidate_pid_is_qemu_cached() { "
        'p="$1"; '
        '_cache_qemu_probe "$p"; probe_status=$?; '
        'case "$probe_status" in 1) return 1;; 2) return 2;; esac; '
        'case "${qemu_probe_comm[$p]:-}" in qemu|qemu-system*) return 0;; *) return 1;; esac; '
        "}; "
        '_pid_matches_artifact_token() { _pid_matches_artifact_token_cached "$@"; }; '
        '_qemu_matches_artifact_token() { _qemu_matches_artifact_token_cached "$@"; }; '
        '_qemu_owns_registered_overlay() { _qemu_owns_registered_overlay_cached "$@"; }; '
        '_candidate_pid_has_identity() { _candidate_pid_has_identity_cached "$@"; }; '
        '_candidate_pid_is_qemu() { _candidate_pid_is_qemu_cached "$@"; }; '
        "_pid_is_live_session_member() { "
        'p="$1"; [ -d "/proc/$p" ] || return 3; '
        'state_output=$(ps -o stat= -p "$p" 2>/dev/null); state_status=$?; '
        '[ "$state_status" -eq 0 ] || { [ -d "/proc/$p" ] || return 3; reap_probe_failed=1; return 2; }; '
        'state=$(printf "%s" "$state_output" | awk "{print \\$1}"); state_status=$?; '
        '[ "$state_status" -eq 0 ] || { reap_probe_failed=1; return 2; }; '
        'case "$state" in Z*) return 1;; "") [ -d "/proc/$p" ] || return 3; reap_probe_failed=1; return 2;; *) return 0;; esac; '
        "}; "
        "_pid_in_candidate_session() { "
        'p="$1"; candidate="$2"; '
        'sid_output=$(ps -o sid= -p "$p" 2>/dev/null); sid_status=$?; '
        '[ "$sid_status" -eq 0 ] || return 1; '
        'sid=$(printf "%s" "$sid_output" | tr -d " "); '
        'case "$sid" in ""|*[!0-9]*) return 1;; esac; '
        '[ "$sid" = "$candidate" ] && return 0; '
        "return 1; "
        "}; "
        "_pid_cmdline_matches_registered_artifact() { "
        'p="$1"; [ -r "/proc/$p/cmdline" ] || return 1; '
        'cmdline_args=(); mapfile -d "" -t cmdline_args < "/proc/$p/cmdline"; '
        'cmd_status=$?; [ "$cmd_status" -eq 0 ] || return 1; '
        'for path in "${owned_paths[@]}"; do '
        'for arg in "${cmdline_args[@]}"; do '
        'case "$arg" in '
        '"$path"|"$path,"*|*"=$path"|*"=$path,"*|*"=$path "*|*":$path"|*":$path,"*|*":$path "*|*"\\"$path\\""|*"\\"$path\\","*|*"\\"=$path\\""|*"\\"=$path\\","*) '
        "return 0;; "
        "esac; "
        "done; "
        "done; "
        "return 1; "
        "}; "
        f"{session_qemu_scan}{all_qemu_scan}"
        "_verified_pid_is_current() { "
        'p="$1"; [ -d "/proc/$p" ] || return 1; '
        '_refresh_qemu_probe "$p"; probe_status=$?; '
        'case "$probe_status" in 1) return 1;; 2) reap_probe_failed=1; return 2;; esac; '
        'state_output=$(ps -o stat= -p "$p" 2>/dev/null); state_status=$?; '
        '[ "$state_status" -eq 0 ] || { [ -d "/proc/$p" ] || return 1; reap_probe_failed=1; return 2; }; '
        'state=$(printf "%s" "$state_output" | tr -d " "); state_status=$?; '
        '[ "$state_status" -eq 0 ] || { reap_probe_failed=1; return 2; }; '
        'case "$state" in Z*) return 1;; "") [ -d "/proc/$p" ] || return 1; reap_probe_failed=1; return 2;; esac; '
        '_candidate_pid_has_identity "$p"; identity_status=$?; '
        'case "$identity_status" in 0) ;; 1|*) reap_probe_failed=1; return 2;; esac; '
        '_candidate_pid_is_qemu "$p"; qemu_status=$?; '
        'case "$qemu_status" in 0) ;; 1|*) reap_probe_failed=1; return 2;; esac; '
        'current_sid_output=$(ps -o sid= -p "$p" 2>/dev/null); current_sid_status=$?; '
        '[ "$current_sid_status" -eq 0 ] || { [ -d "/proc/$p" ] || return 1; reap_probe_failed=1; return 2; }; '
        'current_sid=$(printf "%s" "$current_sid_output" | tr -d " "); current_sid_status=$?; '
        '[ "$current_sid_status" -eq 0 ] || { reap_probe_failed=1; return 2; }; '
        'case "$current_sid" in ""|*[!0-9]*) reap_probe_failed=1; return 2;; esac; '
        'case " $verified_pid_sids " in *" $p|$current_sid "*) return 0;; *) reap_probe_failed=1; return 2;; esac; '
        "}; "
        "_kill_verified_qemu() { "
        "verification_failed=0; "
        'for p in $verified; do _verified_pid_is_current "$p"; current_status=$?; case "$current_status" in 0|1) ;; *) verification_failed=1;; esac; done; '
        '[ "$verification_failed" -eq 0 ] || { reap_probe_failed=1; return 1; }; '
        'for p in $verified; do _verified_pid_is_current "$p"; current_status=$?; [ "$current_status" -eq 0 ] || continue; '
        '_audit_signal TERM qemu "$p" _kill_verified_qemu; '
        'kill -TERM "$p" 2>/dev/null; signal_status=$?; '
        '[ "$signal_status" -eq 0 ] || { [ -d "/proc/$p" ] || continue; reap_probe_failed=1; }; done; '
        "sleep 0.5; "
        'for p in $verified; do _verified_pid_is_current "$p"; current_status=$?; case "$current_status" in 0) _audit_signal KILL qemu "$p" _kill_verified_qemu; kill -KILL "$p" 2>/dev/null; signal_status=$?; [ "$signal_status" -eq 0 ] || { [ -d "/proc/$p" ] || continue; reap_probe_failed=1; };; 1) ;; *) ;; esac; done; '
        '[ "$reap_probe_failed" -eq 0 ] || return 1; '
        "return 0; "
        "}; "
        'if [ "$_reap_defer_qemu" -eq 1 ]; then [ "$reap_probe_failed" -eq 0 ] || return 1; return 0; fi; '
        '[ "$reap_probe_failed" -eq 0 ] || return 1; '
        "_kill_verified_qemu; "
        '[ "$reap_probe_failed" -eq 0 ] || return 1; '
        "return 0; "
        "}; _reap_verified_qemu"
    )


def build_rollout_vm_reap_script(
    pids: Iterable[str],
    owned_paths: Set[str],
    ports: Iterable[int | str] = (),
    *,
    pid_identities: Mapping[str, Iterable[str]] | None = None,
) -> str:
    """Return shell that reaps a rollout VM's launcher session and listeners."""
    pid_words = _clean_words(pids)
    port_words = _clean_ports(ports)
    if not pid_words and not owned_paths and not port_words:
        return "true"
    artifact_paths = _clean_owned_artifacts(owned_paths)
    if not artifact_paths:
        return 'echo "rollout VM reap refused: no registered owned paths" >&2; exit 1'

    pid_array = _quote_words(pid_words)
    port_array = _quote_words(port_words)
    qemu_kill_script = build_verified_qemu_kill_script(
        pid_words,
        artifact_paths,
        pid_identities=pid_identities,
        scan_all_user_qemu=True,
        defer_qemu=True,
    )
    owned_survivor_check = (
        'owned_qemu_scan=$(pgrep -u "$(id -u)" -f qemu-system 2>/dev/null); '
        "owned_qemu_scan_status=$?; "
        'case "$owned_qemu_scan_status" in '
        '0) ;; 1) owned_qemu_scan="";; *) reap_probe_failed=1; owned_qemu_scan="";; esac; '
        "for p in $owned_qemu_scan; do "
        '_pid_cmdline_matches_registered_artifact "$p"; argv_status=$?; '
        '[ "$argv_status" -eq 0 ] || continue; '
        '_candidate_pid_is_qemu "$p"; scan_qemu_status=$?; '
        'case "$scan_qemu_status" in '
        "0) ;; 1) continue;; *) reap_probe_failed=1; continue;; esac; "
        '_qemu_owns_registered_overlay "$p"; ownership_status=$?; '
        'case "$ownership_status" in '
        '0) _append_survivor "$p";; 1) ;; *) reap_probe_failed=1;; esac; '
        "done; "
        if artifact_paths
        else ""
    )
    # Leave one extra interval beyond the configured retry window for a
    # delayed exec, and use two quiet scans before accepting an empty session.
    discovery_attempts = REAP_DISCOVERY_RETRIES + 2
    if not pid_words:
        # A lost launch connection can leave the QEMU child unexeced when the
        # first reaper probe runs. Bounded polling either observes the exact
        # artifact-owning QEMU or leaves the marker unresolved for a retry.
        qemu_discovery_script = (
            "qemu_discovery_observed=0; "
            f"for qemu_discovery_attempt in $(seq 1 {discovery_attempts}); do "
            "reap_probe_failed=0; reap_pending=0; "
            f"{qemu_kill_script}; "
            "qemu_discovery_status=$?; "
            '[ "$qemu_discovery_status" -ne 0 ] && break; '
            '[ -n "$verified" ] && { qemu_discovery_observed=1; break; }; '
            f'[ "$qemu_discovery_attempt" -lt {discovery_attempts} ] && sleep {REAP_DISCOVERY_INTERVAL_S}; '
            "done; "
            '[ "$qemu_discovery_observed" -eq 1 ] || { '
            'echo "rollout VM reap failed: no verified artifact-owning QEMU observed" >&2; '
            "exit 1; }; "
        )
    else:
        # A live launcher session with only non-QEMU members is pending: the
        # child may still be between fork and QEMU exec. Retry the same bounded
        # window used by lost-PID discovery; an exited empty session succeeds.
        qemu_discovery_script = (
            "qemu_discovery_observed=0; "
            "qemu_quiet_streak=0; "
            f"for qemu_discovery_attempt in $(seq 1 {discovery_attempts}); do "
            "reap_probe_failed=0; reap_pending=0; "
            f"{qemu_kill_script}; "
            "qemu_discovery_status=$?; "
            '[ "$qemu_discovery_status" -ne 0 ] && break; '
            '[ "$reap_pending" -eq 1 ] && { '
            "qemu_quiet_streak=0; "
            f'[ "$qemu_discovery_attempt" -lt {discovery_attempts} ] && sleep {REAP_DISCOVERY_INTERVAL_S}; '
            "continue; }; "
            '[ "$reap_unverified_candidates" -eq 1 ] && { '
            '[ "$reap_unverified_quiet" -eq 1 ] || { reap_probe_failed=1; break; }; '
            "qemu_quiet_streak=$((qemu_quiet_streak + 1)); "
            '[ "$qemu_quiet_streak" -lt 2 ] && { '
            f'[ "$qemu_discovery_attempt" -lt {discovery_attempts} ] && sleep {REAP_DISCOVERY_INTERVAL_S}; '
            "continue; }; }; "
            "qemu_discovery_observed=1; break; "
            "done; "
            '[ "$qemu_discovery_observed" -eq 1 ] || { '
            'echo "rollout VM reap failed: no verified artifact-owning QEMU observed for live candidate session [discovery-empty]" >&2; '
            "exit 1; }; "
        )
    return (
        "set +e; "
        f"candidate_sids=( {pid_array} ); "
        f"listener_ports=( {port_array} ); "
        "_valid_num() { case \"$1\" in ''|*[!0-9]*) return 1;; *) return 0;; esac; }; "
        "_current_sid() { "
        'sid_output=$(ps -o sid= -p "$$" 2>/dev/null); sid_status=$?; '
        '[ "$sid_status" -eq 0 ] || return 2; '
        'sid=$(printf "%s" "$sid_output" | tr -d " "); sid_status=$?; '
        '[ "$sid_status" -eq 0 ] || return 2; '
        'case "$sid" in ""|*[!0-9]*) return 2;; esac; '
        'printf "%s" "$sid"; '
        "}; "
        "_session_has_live_verified_anchor() { "
        'sid="$1"; '
        "for anchor in $verified; do "
        'case " $verified_pid_sids " in *" $anchor|$sid "*) '
        '_verified_pid_is_current "$anchor"; anchor_status=$?; '
        'case "$anchor_status" in 0) return 0;; 1) ;; *) return 2;; esac; '
        ";; esac; "
        "done; "
        'session_pids=$(pgrep -s "$sid" 2>/dev/null); session_status=$?; '
        'case "$session_status" in 1) return 1;; 0|*) return 2;; esac; '
        "}; "
        "_collect_session_helpers() { "
        'sid="$1"; '
        'session_pids=$(pgrep -s "$sid" 2>/dev/null); session_status=$?; '
        'case "$session_status" in 1) return 0;; 0) ;; *) reap_probe_failed=1; return 2;; esac; '
        "for p in $session_pids; do "
        '[ "$p" = "$$" ] && continue; '
        '_candidate_pid_is_qemu "$p"; qemu_status=$?; '
        'case "$qemu_status" in 0) continue;; 1) ;; *) reap_probe_failed=1; return 2;; esac; '
        'current_sid_output=$(ps -o sid= -p "$p" 2>/dev/null); current_sid_status=$?; '
        '[ "$current_sid_status" -eq 0 ] || { [ -d "/proc/$p" ] || continue; reap_probe_failed=1; return 2; }; '
        'current_sid=$(printf "%s" "$current_sid_output" | tr -d " "); '
        'case "$current_sid" in ""|*[!0-9]*) reap_probe_failed=1; return 2;; esac; '
        '[ "$current_sid" = "$sid" ] || continue; '
        'case " $verified_session_helper_pids " in *" $p "*) ;; *) verified_session_helper_pids="$verified_session_helper_pids $p"; verified_session_helper_sid_pairs="$verified_session_helper_sid_pairs $p|$sid";; esac; '
        "done; return 0; "
        "}; "
        "_signal_session_helpers() { "
        'sig="$1"; sid="$2"; '
        "for pair in $verified_session_helper_sid_pairs; do "
        'pair_pid="${pair%%|*}"; pair_sid="${pair#*|}"; '
        '[ "$pair_sid" = "$sid" ] || continue; '
        'current_sid_output=$(ps -o sid= -p "$pair_pid" 2>/dev/null); current_sid_status=$?; '
        '[ "$current_sid_status" -eq 0 ] || { [ -d "/proc/$pair_pid" ] || continue; reap_probe_failed=1; return 2; }; '
        'current_sid=$(printf "%s" "$current_sid_output" | tr -d " "); '
        'case "$current_sid" in ""|*[!0-9]*) reap_probe_failed=1; return 2;; esac; '
        '[ "$current_sid" = "$sid" ] || { reap_probe_failed=1; return 2; }; '
        '_pid_still_running "$pair_pid"; running_status=$?; '
        'case "$running_status" in 1) continue;; 2) return 2;; esac; '
        '_audit_signal "$sig" session_helper "$pair_pid" _signal_session_helpers; '
        'kill -"$sig" "$pair_pid" 2>/dev/null; signal_status=$?; '
        '[ "$signal_status" -le 1 ] || { [ -d "/proc/$pair_pid" ] || continue; reap_probe_failed=1; return 2; }; '
        "done; return 0; "
        "}; "
        "_term_session() { "
        'sid="$1"; _valid_num "$sid" || return 0; '
        'current_sid="$(_current_sid)"; current_status=$?; '
        '[ "$current_status" -eq 0 ] || { reap_probe_failed=1; return 2; }; '
        '[ "$sid" = "$current_sid" ] && return 0; '
        'case " $verified_session_sids " in *" $sid "*) ;; *) verified_session_sids="$verified_session_sids $sid";; esac; '
        '_collect_session_helpers "$sid"; collect_status=$?; '
        'case "$collect_status" in 0) ;; 1) return 0;; *) return 2;; esac; '
        '_signal_session_helpers TERM "$sid"; signal_status=$?; '
        '[ "$signal_status" -eq 0 ] || return 2; '
        "}; "
        "_kill_session() { "
        'sid="$1"; _valid_num "$sid" || return 0; '
        'current_sid="$(_current_sid)"; current_status=$?; '
        '[ "$current_status" -eq 0 ] || { reap_probe_failed=1; return 2; }; '
        '[ "$sid" = "$current_sid" ] && return 0; '
        '_signal_session_helpers KILL "$sid"; signal_status=$?; '
        '[ "$signal_status" -eq 0 ] || return 2; '
        "}; "
        "_pid_in_verified_process_tree() { "
        'local p="$1" cursor="$1" depth=0; '
        'while [ "$depth" -lt 32 ]; do '
        '_candidate_pid_has_identity "$cursor"; anchor_status=$?; '
        'case "$anchor_status" in 0) return 0;; 1) ;; *) return 2;; esac; '
        '_qemu_owns_registered_overlay "$cursor"; qemu_status=$?; '
        'case "$qemu_status" in 0) return 0;; 1) ;; *) return 2;; esac; '
        'parent_output=$(ps -o ppid= -p "$cursor" 2>/dev/null); parent_status=$?; '
        '[ "$parent_status" -eq 0 ] || { [ -d "/proc/$cursor" ] || return 1; return 2; }; '
        'parent=$(printf "%s" "$parent_output" | tr -d " "); parent_status=$?; '
        '[ "$parent_status" -eq 0 ] || return 2; '
        'case "$parent" in "") [ -d "/proc/$cursor" ] || return 1; return 2;; "$cursor"|"1"|*[!0-9]*) return 1;; esac; '
        'cursor="$parent"; depth=$((depth + 1)); '
        "done; "
        "return 1; "
        "}; "
        "_owned_listener_pid() { "
        'p="$1"; _valid_num "$p" || return 1; '
        # A listener may be a proxy/helper rather than QEMU. It is owned when
        # it is in the verified launcher/QEMU session or process tree; a port
        # match alone is never sufficient.
        '_qemu_owns_registered_overlay "$p"; ownership_status=$?; '
        'case "$ownership_status" in 0) return 0;; 1) ;; *) return 2;; esac; '
        '_pid_in_verified_process_tree "$p"; tree_status=$?; '
        'case "$tree_status" in 0) return 0;; 1) ;; *) return 2;; esac; '
        "return 1; "
        "}; "
        "_listener_port_words() { "
        "words=' '; "
        'for port in "${listener_ports[@]}"; do '
        '_valid_num "$port" || continue; '
        'words="${words}${port} "; '
        "done; "
        'printf "%s" "$words"; '
        "}; "
        "_listener_pids_for_ports() { "
        'ports="$(_listener_port_words)"; '
        '[ "$ports" = " " ] && return 0; '
        "if command -v ss >/dev/null 2>&1; then "
        "ss_output=$(ss -H -ltnp 2>/dev/null); ss_status=$?; "
        '[ "$ss_status" -eq 0 ] || { printf "%s\\n" "PROBE_FAILED"; return 0; }; '
        'ss_pid_output=$(printf "%s\\n" "$ss_output" | awk -v ports="$ports" '
        "'{ line=$0; for (i=1; i<=NF; i++) { addr=$i; "
        'if (addr ~ /:[0-9][0-9]*$/) { sub(/^.*:/, "", addr); '
        'if (index(ports, " " addr " ")) { '
        # A LISTEN row without pid= belongs to another uid: ss always shows
        # the pid of our own sockets, so an unattributable listener on one of
        # our port numbers is a foreign collision, not a reap failure.
        "while (match(line, /pid=[0-9][0-9]*/)) { "
        "print substr(line, RSTART + 4, RLENGTH - 4); "
        "line = substr(line, RSTART + RLENGTH); "
        "} break; } } } }'); "
        "ss_pid_status=$?; "
        '[ "$ss_pid_status" -eq 0 ] || { printf "%s\\n" "PROBE_FAILED"; return 0; }; '
        'printf "%s\\n" "$ss_pid_output"; '
        "elif command -v lsof >/dev/null 2>&1; then "
        "lsof_status=0; "
        'for port in "${listener_ports[@]}"; do '
        '_valid_num "$port" || continue; '
        'lsof_output=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>&1); '
        "port_status=$?; "
        'if [ "$port_status" -eq 0 ]; then '
        'if [ -z "$lsof_output" ]; then '
        'printf "%s\\n" "PROBE_FAILED"; lsof_status=1; '
        "else "
        "for pid in $lsof_output; do "
        '_valid_num "$pid" || { printf "%s\\n" "PROBE_FAILED"; lsof_status=1; break; }; '
        'printf "%s\\n" "$pid"; '
        "done; "
        "fi; "
        'elif [ "$port_status" -eq 1 ]; then '
        '[ -z "$lsof_output" ] || { printf "%s\\n" "PROBE_FAILED"; lsof_status=1; }; '
        'elif [ "$port_status" -ne 1 ]; then lsof_status=1; '
        "fi; "
        "done; "
        '[ "$lsof_status" -eq 0 ] || printf "%s\\n" "PROBE_FAILED"; '
        "fi; "
        "}; "
        "_listener_ports_in_use() { "
        'ports="$(_listener_port_words)"; '
        '[ "$ports" = " " ] && return 0; '
        "if command -v ss >/dev/null 2>&1; then "
        "ss_output=$(ss -H -ltn 2>/dev/null); ss_status=$?; "
        '[ "$ss_status" -eq 0 ] || { printf "%s\\n" "PROBE_FAILED"; return 0; }; '
        'ss_port_output=$(printf "%s\\n" "$ss_output" | awk -v ports="$ports" '
        "'{ for (i=1; i<=NF; i++) { addr=$i; "
        'if (addr ~ /:[0-9][0-9]*$/) { sub(/^.*:/, "", addr); '
        'if (index(ports, " " addr " ")) { print addr; break; } } } }\'); '
        "ss_port_status=$?; "
        '[ "$ss_port_status" -eq 0 ] || { printf "%s\\n" "PROBE_FAILED"; return 0; }; '
        'printf "%s\\n" "$ss_port_output"; '
        "elif command -v lsof >/dev/null 2>&1; then "
        'for port in "${listener_ports[@]}"; do '
        '_valid_num "$port" || continue; '
        'lsof_output=$(lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>&1); '
        "lsof_status=$?; "
        'if [ "$lsof_status" -eq 0 ]; then '
        '[ -n "$lsof_output" ] && printf "%s\\n" "$port" || printf "%s\\n" "PROBE_FAILED"; '
        'elif [ "$lsof_status" -eq 1 ]; then '
        '[ -z "$lsof_output" ] || printf "%s\\n" "PROBE_FAILED"; '
        'elif [ "$lsof_status" -ne 1 ]; then '
        'printf "%s\\n" "PROBE_FAILED"; '
        "fi; "
        "done; "
        'else printf "%s\\n" "PROBE_FAILED"; '
        "fi; "
        "}; "
        "_signal_listener_ports() { "
        'sig="$1"; include_qemu="${2:-1}"; '
        'listener_pids="$(_listener_pids_for_ports)"; '
        'case "$listener_pids" in *PROBE_FAILED*) reap_probe_failed=1; return 0;; esac; '
        "for p in $(printf '%s\\n' \"$listener_pids\" | sort -u); do "
        '_owned_listener_pid "$p"; ownership_status=$?; '
        'case "$ownership_status" in '
        "0) "
        'if [ "$include_qemu" -eq 0 ]; then '
        '_candidate_pid_is_qemu "$p"; qemu_status=$?; '
        'case "$qemu_status" in '
        "0) continue;; "
        "1) ;; "
        "*) reap_probe_failed=1; continue;; "
        "esac; "
        "fi; "
        '_owned_listener_pid "$p"; ownership_status=$?; '
        'case "$ownership_status" in '
        '0) _audit_signal "$sig" listener "$p" _signal_listener_ports; kill -"$sig" "$p" 2>/dev/null || true;; '
        "1) ;; *) reap_probe_failed=1;; "
        "esac;; "
        "1) ;; *) reap_probe_failed=1;; "
        "esac; "
        "done; "
        "}; "
        "_owned_listener_pids() { "
        'include_qemu="${1:-1}"; '
        'listener_pids="$(_listener_pids_for_ports)"; '
        'case "$listener_pids" in *PROBE_FAILED*) printf "%s\\n" "PROBE_FAILED"; return 0;; esac; '
        "for p in $listener_pids; do "
        '_owned_listener_pid "$p"; ownership_status=$?; '
        'case "$ownership_status" in '
        "0) "
        'if [ "$include_qemu" -eq 0 ]; then '
        '_candidate_pid_is_qemu "$p"; qemu_status=$?; '
        'case "$qemu_status" in 0) continue;; 1) ;; *) printf "%s\\n" "PROBE_FAILED"; return 0;; esac; '
        "fi; "
        'printf "%s\\n" "$p";; '
        '1) ;; *) printf "%s\\n" "PROBE_FAILED"; return 0;; '
        "esac; "
        "done; "
        "}; "
        "_verify_listener_ports_free() { "
        '[ "${#listener_ports[@]}" -eq 0 ] && return 0; '
        "if ! command -v ss >/dev/null 2>&1 && "
        "! command -v lsof >/dev/null 2>&1; then "
        'echo "rollout VM reap failed: cannot verify listener ports [no-probe-tool]" >&2; '
        "return 1; "
        "fi; "
        'remaining_owned_listener_pids="$(_owned_listener_pids 0 | sort -u)"; '
        '[ -z "$remaining_owned_listener_pids" ] && return 0; '
        'case "$remaining_owned_listener_pids" in '
        "*PROBE_FAILED*) "
        'echo "rollout VM reap failed: cannot verify listener ports [probe-failed]" >&2; '
        ";; "
        "*) "
        'echo "rollout VM reap failed: owned listener ports still bound:$remaining_owned_listener_pids" >&2; '
        ";; "
        "esac; "
        "return 1; "
        "}; "
        "_pid_still_running() { "
        'stat_output=$(ps -o stat= -p "$1" 2>/dev/null); stat_status=$?; '
        '[ "$stat_status" -eq 0 ] || { [ -d "/proc/$1" ] || return 1; reap_probe_failed=1; return 2; }; '
        'stat=$(printf "%s" "$stat_output" | awk "{print \\$1}"); stat_status=$?; '
        '[ "$stat_status" -eq 0 ] || { reap_probe_failed=1; return 2; }; '
        'case "$stat" in "") [ -d "/proc/$1" ] || return 1; reap_probe_failed=1; return 2;; Z*) return 1;; *) return 0;; esac; '
        "}; "
        "survivors=''; "
        "_append_survivor() { "
        '_pid_still_running "$1"; running_status=$?; '
        'case "$running_status" in 0) ;; 1) return 0;; *) return 0;; esac; '
        'case " $survivors " in *" $1 "*) ;; *) survivors="$survivors $1";; esac; '
        "}; "
        "verified_session_sids=''; "
        "verified_session_helper_pids=''; "
        "verified_session_helper_sid_pairs=''; "
        + qemu_discovery_script
        + '[ "$qemu_discovery_status" -eq 0 ] && [ "$reap_probe_failed" -eq 0 ] || { echo "rollout VM reap failed: ownership or probe verification failed [discovery]" >&2; exit 1; }; '
        # Reap proxy/helper listeners while their QEMU/launcher ancestry is
        # still observable. Direct QEMU listeners are left for the verified
        # artifact reaper below; otherwise the candidate PID would disappear
        # before its QEMU identity is checked.
        "_signal_listener_ports TERM 0; "
        '[ "$reap_probe_failed" -eq 0 ] || { echo "rollout VM reap failed: ownership or probe verification failed [listener-term]" >&2; exit 1; }; '
        "_signal_listener_ports KILL 0; "
        '[ "$reap_probe_failed" -eq 0 ] || { echo "rollout VM reap failed: ownership or probe verification failed [listener-kill]" >&2; exit 1; }; '
        "_verify_listener_ports_free || exit 1; "
        # Sweep the verified launcher sessions while their QEMU anchors are
        # still live. After QEMU exits, the session ownership check correctly
        # fails closed and can no longer reap proxy/helper descendants.
        'for sid in $verified_sids; do _term_session "$sid"; done; '
        '[ "$reap_probe_failed" -eq 0 ] || { echo "rollout VM reap failed: ownership or probe verification failed [session-term]" >&2; exit 1; }; '
        'for sid in $verified_sids; do _kill_session "$sid"; done; '
        '[ "$reap_probe_failed" -eq 0 ] || { echo "rollout VM reap failed: ownership or probe verification failed [session-kill]" >&2; exit 1; }; '
        "_kill_verified_qemu; "
        "qemu_reap_status=$?; "
        '[ "$qemu_reap_status" -eq 0 ] && [ "$reap_probe_failed" -eq 0 ] || { echo "rollout VM reap failed: ownership or probe verification failed [qemu-kill]" >&2; exit 1; }; '
        "sleep 0.1; "
        "for sid in $verified_sids; do "
        'current_sid="$(_current_sid)"; current_status=$?; '
        '[ "$current_status" -eq 0 ] || { reap_probe_failed=1; continue; }; '
        '[ "$sid" = "$current_sid" ] && continue; '
        'session_pids=$(pgrep -s "$sid" 2>/dev/null); session_status=$?; '
        'case "$session_status" in '
        '0) for p in $session_pids; do _append_survivor "$p"; done;; '
        "1) ;; *) reap_probe_failed=1;; "
        "esac; done; "
        f"{owned_survivor_check}"
        '[ -z "$survivors" ] || { '
        'echo "rollout VM reap failed: surviving processes:$survivors" >&2; '
        "exit 1; }; "
        '[ "$reap_probe_failed" -eq 0 ] || { '
        'echo "rollout VM reap failed: ownership or probe verification failed [survivor-scan]" >&2; '
        "exit 1; }; "
        "true"
    )
