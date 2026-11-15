"""Compatibility exports for the shared desktop QEMU diagnostics."""

from desktop_env.qemu_crash_logging import (
    QEMU_KILL_AUDIT_ENV,
    QEMU_KILL_AUDIT_NAME,
    QEMU_LOG_DIR_NAME,
    QEMU_LOG_ROOT_ENV,
    append_qemu_kill_audit,
    configure_worker_qemu_logging,
    ensure_worker_qemu_log_root,
    qemu_log_root,
    qemu_stderr_path,
    qemu_status_path,
    shell_exit_status_trap,
    write_crash_bundle,
    write_qemu_crash_bundle,
    write_qemu_process_status,
)

__all__ = [
    "QEMU_KILL_AUDIT_ENV",
    "QEMU_KILL_AUDIT_NAME",
    "QEMU_LOG_DIR_NAME",
    "QEMU_LOG_ROOT_ENV",
    "append_qemu_kill_audit",
    "configure_worker_qemu_logging",
    "ensure_worker_qemu_log_root",
    "qemu_log_root",
    "qemu_stderr_path",
    "qemu_status_path",
    "shell_exit_status_trap",
    "write_crash_bundle",
    "write_qemu_crash_bundle",
    "write_qemu_process_status",
]
