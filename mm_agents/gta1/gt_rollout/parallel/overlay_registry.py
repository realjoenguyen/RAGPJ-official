"""Overlay ownership registry for parallel GT rollout cleanup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set


@dataclass
class OverlayRecord:
    path: str
    role: str
    parent: Optional[str] = None
    pid: Optional[str] = None
    owned: bool = True


class OverlayRegistry:
    """Tracks rollout-owned qcow2 files and their backing relationships."""

    def __init__(self) -> None:
        self.records: Dict[str, OverlayRecord] = {}

    def register(
        self,
        path: str,
        *,
        role: str,
        parent: Optional[str] = None,
        owned: bool = True,
    ) -> None:
        if not path:
            return
        prior = self.records.get(path)
        pid = prior.pid if prior else None
        self.records[path] = OverlayRecord(
            path=path,
            role=role,
            parent=parent,
            pid=pid,
            owned=owned,
        )

    def bind_pid(self, path: str, pid: str) -> None:
        record = self.records.get(path)
        if record is None:
            return
        record.pid = str(pid)

    def pid_identities(
        self, paths: Optional[Iterable[str]] = None
    ) -> Dict[str, List[str]]:
        """Return exact owned artifact tokens grouped by their launcher PID."""
        allowed = set(paths) if paths is not None else None
        identities: Dict[str, List[str]] = {}
        for path, record in self.records.items():
            if not record.owned or not record.pid:
                continue
            if allowed is not None and path not in allowed:
                continue
            identities.setdefault(str(record.pid), []).append(path)
        return {pid: sorted(tokens) for pid, tokens in identities.items()}

    def discard(self, path: str) -> None:
        self.records.pop(path, None)

    def owned_paths(self) -> Set[str]:
        return {path for path, record in self.records.items() if record.owned}

    def cleanup_order(self) -> List[str]:
        children_by_parent: Dict[str, List[str]] = {}
        for record in self.records.values():
            if record.parent:
                children_by_parent.setdefault(record.parent, []).append(record.path)

        ordered: List[str] = []
        visited: Set[str] = set()

        def visit(path: str) -> None:
            if path in visited:
                return
            visited.add(path)
            for child in sorted(children_by_parent.get(path, [])):
                visit(child)
            record = self.records.get(path)
            if record is not None and record.owned:
                ordered.append(path)

        roots = sorted(
            path for path, record in self.records.items() if not record.parent
        )
        for root in roots:
            visit(root)
        for path in sorted(self.records):
            visit(path)
        return ordered

    def clear(self) -> None:
        self.records.clear()
