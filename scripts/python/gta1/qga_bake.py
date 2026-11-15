"""Fail-closed selection of an experimental QGA-baked VM image."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess


logger = logging.getLogger(__name__)

QGA_BAKED_VM_PATH_ENV = "OSWORLD_QGA_BAKED_VM_PATH"
QGA_BAKE_MANIFEST_SUFFIX = ".qga-bake.json"
QGA_BAKE_MANIFEST_SCHEMA_VERSION = 1
QGA_BAKE_MANIFEST_KIND = "osworld-qga-bake"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REMOTE_HOST_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_REQUIRED_VERIFICATIONS = (
    "qemu_img_check",
    "qemu_guest_agent_package",
    "qemu_guest_agent_service",
    "qemu_guest_agent_device",
)


def _parser_error(parser: argparse.ArgumentParser, message: str) -> None:
    parser.error(f"--qga_bake: {message}")


def qga_bake_manifest_path(candidate: Path) -> Path:
    return Path(f"{candidate}{QGA_BAKE_MANIFEST_SUFFIX}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run_local_qemu_img_check(candidate: Path) -> None:
    try:
        info_result = subprocess.run(
            ["qemu-img", "info", "--output=json", str(candidate)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        result = subprocess.run(
            ["qemu-img", "check", "-q", "-f", "qcow2", str(candidate)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"qemu-img check failed for {candidate}: {exc}") from exc
    if info_result.returncode != 0:
        detail = (
            info_result.stderr or info_result.stdout or "qemu-img info failed"
        ).strip()
        raise RuntimeError(f"qemu-img info failed for {candidate}: {detail[-500:]}")
    try:
        image_info = json.loads(info_result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"qemu-img returned invalid JSON for {candidate}: {exc}"
        ) from exc
    if image_info.get("format") != "qcow2" or image_info.get("corrupt") is True:
        raise RuntimeError(f"candidate is not a clean qcow2 image: {candidate}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "qemu-img check failed").strip()
        raise RuntimeError(f"qemu-img check failed for {candidate}: {detail[-500:]}")


def _load_verified_manifest(
    candidate: Path, candidate_stat: os.stat_result
) -> tuple[Path, dict]:
    manifest_path = qga_bake_manifest_path(candidate)
    if manifest_path.is_symlink():
        raise RuntimeError(
            f"verification manifest must not be a symlink: {manifest_path}"
        )
    try:
        manifest_stat = manifest_path.stat()
    except OSError as exc:
        raise RuntimeError(
            f"missing bake verification manifest {manifest_path}: {exc}"
        ) from exc
    if not stat.S_ISREG(manifest_stat.st_mode):
        raise RuntimeError(f"verification manifest is not a file: {manifest_path}")
    if stat.S_IMODE(manifest_stat.st_mode) & 0o022:
        raise RuntimeError(
            f"verification manifest must not be group/world writable: {manifest_path}"
        )
    if manifest_stat.st_size > 64 * 1024:
        raise RuntimeError(
            f"verification manifest is unexpectedly large: {manifest_path}"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"invalid verification manifest {manifest_path}: {exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(
            f"verification manifest must be a JSON object: {manifest_path}"
        )
    if manifest.get("schema_version") != QGA_BAKE_MANIFEST_SCHEMA_VERSION:
        raise RuntimeError(f"unsupported verification manifest schema: {manifest_path}")
    if manifest.get("kind") != QGA_BAKE_MANIFEST_KIND:
        raise RuntimeError(f"unexpected verification manifest kind: {manifest_path}")

    candidate_record = manifest.get("candidate")
    if not isinstance(candidate_record, dict):
        raise RuntimeError(
            f"verification manifest lacks candidate record: {manifest_path}"
        )
    expected_path = str(candidate)
    if candidate_record.get("path") != expected_path:
        raise RuntimeError(
            f"verification manifest path mismatch: expected {expected_path}"
        )
    if candidate_record.get("size") != candidate_stat.st_size:
        raise RuntimeError(f"candidate size changed since bake: {candidate}")
    if candidate_record.get("mtime_ns") != candidate_stat.st_mtime_ns:
        raise RuntimeError(f"candidate mtime changed since bake: {candidate}")
    if candidate_record.get("inode") != candidate_stat.st_ino:
        raise RuntimeError(f"candidate inode changed since bake: {candidate}")
    expected_sha256 = str(candidate_record.get("sha256") or "").lower()
    if not _SHA256_RE.fullmatch(expected_sha256):
        raise RuntimeError(
            f"verification manifest has invalid SHA-256: {manifest_path}"
        )

    packages = manifest.get("packages")
    if not isinstance(packages, list) or "qemu-guest-agent" not in packages:
        raise RuntimeError(
            f"manifest does not verify qemu-guest-agent package: {manifest_path}"
        )
    verification = manifest.get("verification")
    if not isinstance(verification, dict) or any(
        verification.get(key) is not True for key in _REQUIRED_VERIFICATIONS
    ):
        raise RuntimeError(
            f"manifest lacks required QGA service/device verification: {manifest_path}"
        )

    try:
        actual_sha256 = _sha256_file(candidate)
    except OSError as exc:
        raise RuntimeError(f"could not hash candidate {candidate}: {exc}") from exc
    if actual_sha256 != expected_sha256:
        raise RuntimeError(f"candidate SHA-256 changed since bake: {candidate}")
    try:
        final_stat = candidate.stat()
    except OSError as exc:
        raise RuntimeError(
            f"candidate changed while verifying: {candidate}: {exc}"
        ) from exc
    initial_identity = (
        candidate_stat.st_dev,
        candidate_stat.st_ino,
        candidate_stat.st_size,
        candidate_stat.st_mtime_ns,
    )
    final_identity = (
        final_stat.st_dev,
        final_stat.st_ino,
        final_stat.st_size,
        final_stat.st_mtime_ns,
    )
    if candidate.is_symlink() or final_identity != initial_identity:
        raise RuntimeError(f"candidate changed while verifying: {candidate}")
    return manifest_path, manifest


def _assigned_remote_hosts(args: argparse.Namespace) -> set[str]:
    hosts = {
        str(host).strip()
        for host in (getattr(args, "_worker_singularity_hosts", ()) or ())
        if str(host or "").strip().lower()
        not in {"", "local", "localhost", "127.0.0.1"}
    }
    for env_name in (
        "SINGULARITY_SSH_VM_HOST",
        "SINGULARITY_REMOTE_VM_HOST",
        "SINGULARITY_REMOTE_HOST",
    ):
        host = os.environ.get(env_name, "").strip()
        if host.lower() not in {"", "local", "localhost", "127.0.0.1"}:
            hosts.add(host)
    return hosts


def _verify_remote_candidate(host: str, candidate: Path, expected_sha256: str) -> None:
    if host.startswith("-") or not _REMOTE_HOST_RE.fullmatch(host):
        raise RuntimeError(f"unsafe remote host name: {host!r}")
    quoted_path = shlex.quote(str(candidate))
    remote_command = (
        f"test -f {quoted_path} && test ! -L {quoted_path} && "
        f"test -r {quoted_path} && qemu-img info --output=json {quoted_path} >/dev/null && "
        f"qemu-img check -q -f qcow2 {quoted_path} && "
        f"sha256sum -- {quoted_path}"
    )
    try:
        timeout_s = max(
            30.0,
            float(os.environ.get("OSWORLD_QGA_BAKE_PREFLIGHT_TIMEOUT_S", "300")),
        )
    except ValueError:
        timeout_s = 300.0
    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "ServerAliveInterval=5",
                "-o",
                "ServerAliveCountMax=3",
                host,
                remote_command,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            f"remote candidate verification failed on {host}: {exc}"
        ) from exc
    remote_sha256 = (result.stdout or "").strip().split(maxsplit=1)[0].lower()
    if result.returncode != 0 or remote_sha256 != expected_sha256:
        detail = (result.stderr or result.stdout or "verification failed").strip()
        raise RuntimeError(
            f"remote candidate verification failed on {host}: {detail[-500:]}"
        )


def configure_qga_bake_vm_path(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    """Select a QGA-baked candidate only after an explicit CLI opt-in.

    Absence of ``--qga_bake`` is an intentional no-op: it must not resolve,
    normalize, or replace the existing ``path_to_vm`` behavior.
    """
    requested = getattr(args, "qga_bake", None)
    if requested is None:
        return

    if getattr(args, "path_to_vm", None):
        _parser_error(parser, "cannot be combined with --path_to_vm")

    dataset = str(getattr(args, "dataset", "osworld") or "osworld").strip().lower()
    if dataset != "osworld":
        _parser_error(parser, "candidate is only valid for the OSWorld dataset")

    worker_providers = list(getattr(args, "_worker_providers", ()) or ())
    if not worker_providers:
        worker_providers = [str(getattr(args, "provider_name", "") or "")]
    unsupported = sorted({name for name in worker_providers if name != "singularity"})
    if unsupported:
        _parser_error(
            parser,
            "requires every worker to use the singularity provider; found "
            + ", ".join(unsupported),
        )

    raw_path = (
        str(requested).strip() or os.environ.get(QGA_BAKED_VM_PATH_ENV, "").strip()
    )
    if not raw_path:
        _parser_error(
            parser,
            f"pass an absolute QCOW2 path or set {QGA_BAKED_VM_PATH_ENV}",
        )

    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        _parser_error(parser, f"candidate path must be absolute: {candidate}")
    if candidate.is_symlink():
        _parser_error(parser, f"candidate path must not be a symlink: {candidate}")

    try:
        resolved = candidate.resolve(strict=True)
        candidate_stat = resolved.stat()
    except OSError as exc:
        _parser_error(parser, f"candidate is unavailable: {candidate}: {exc}")
        return

    if not stat.S_ISREG(candidate_stat.st_mode):
        _parser_error(parser, f"candidate is not a regular file: {resolved}")
    if not os.access(resolved, os.R_OK):
        _parser_error(parser, f"candidate is not readable: {resolved}")
    if resolved.suffix.lower() != ".qcow2":
        _parser_error(parser, f"candidate must have a .qcow2 suffix: {resolved}")
    if stat.S_IMODE(candidate_stat.st_mode) & 0o022:
        _parser_error(
            parser,
            f"candidate must not be group/world writable: {resolved}",
        )

    try:
        _run_local_qemu_img_check(resolved)
        manifest_path, manifest = _load_verified_manifest(resolved, candidate_stat)
        expected_sha256 = str(manifest["candidate"]["sha256"]).lower()
        for host in sorted(_assigned_remote_hosts(args)):
            _verify_remote_candidate(host, resolved, expected_sha256)
    except RuntimeError as exc:
        _parser_error(parser, str(exc))
        return

    args.path_to_vm = str(resolved)
    args.qga_bake = str(resolved)
    logger.warning(
        "Experimental QGA-baked VM explicitly enabled: %s (manifest=%s); "
        "default VM image unchanged",
        resolved,
        manifest_path,
    )
