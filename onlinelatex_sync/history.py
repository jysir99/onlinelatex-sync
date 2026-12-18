"""Project-history helpers: updates list, version snapshots, reconstructed diffs.

The history service behind ``/project/<id>/updates`` records *project* versions
(``fromV``/``toV``), which are different from a document's OT version returned by
``joinDoc``.  A file snapshot at a historical project version can be fetched
with ``/project/<id>/diff?from=V&to=V&pathname=<path>``; the server answers with
a component list:

* ``{"u": "..."}`` -- unchanged text (present in both sides)
* ``{"i": "..."}`` -- inserted text (only in the ``to`` side)
* ``{"d": "..."}`` -- deleted text (only in the ``from`` side)

The history API returns real Unicode (unlike the realtime byte-view), so no
Latin-1 decoding is needed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .errors import SyncError
from .http_client import HttpApi


class HistoryBinaryError(SyncError):
    """A binary file has no textual history to display."""

    kind = "history_binary"
    exit_code = 3


@dataclass
class HistoryUpdate:
    from_v: int
    to_v: int
    start_ts: int | None = None
    end_ts: int | None = None
    users: list[dict] = field(default_factory=list)
    pathnames: list[str] = field(default_factory=list)
    project_ops: list[dict] = field(default_factory=list)
    labels: list[Any] = field(default_factory=list)
    origin: dict | None = None
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> "HistoryUpdate":
        meta = data.get("meta") or {}
        return cls(
            from_v=int(data.get("fromV") or 0),
            to_v=int(data.get("toV") or 0),
            start_ts=meta.get("start_ts"),
            end_ts=meta.get("end_ts"),
            users=list(meta.get("users") or []),
            pathnames=list(data.get("pathnames") or []),
            project_ops=list(data.get("project_ops") or []),
            labels=list(data.get("labels") or []),
            origin=meta.get("origin"),
            raw=data,
        )

    @property
    def version_label(self) -> str:
        if self.to_v - self.from_v <= 1:
            return f"v{self.to_v}"
        return f"v{self.from_v}-v{self.to_v}"

    @property
    def user_names(self) -> str:
        names = []
        for user in self.users:
            if not isinstance(user, dict):
                continue
            name = " ".join(
                str(x) for x in (user.get("first_name"), user.get("last_name")) if x
            ).strip()
            names.append(name or str(user.get("email") or "unknown"))
        return ", ".join(names) or "unknown"

    def _op_matches(self, path: str, op: dict) -> tuple[str, str] | None:
        for key, verb in (("add", "added"), ("remove", "removed"), ("rename", "renamed")):
            item = op.get(key)
            if not isinstance(item, dict):
                continue
            old = str(item.get("pathname") or "")
            new = str(item.get("newPathname") or "")
            if path == old or path == new:
                if key == "rename":
                    return verb, f"renamed {old} -> {new}"
                return verb, f"{verb} {old or new}"
        return None

    def touches(self, path: str) -> bool:
        if path in self.pathnames:
            return True
        return any(self._op_matches(path, op) for op in self.project_ops if isinstance(op, dict))

    def summary(self, path: str | None = None) -> str:
        if path:
            details = []
            for op in self.project_ops:
                if not isinstance(op, dict):
                    continue
                matched = self._op_matches(path, op)
                if matched:
                    details.append(matched[1])
            if path in self.pathnames:
                details.append("edited")
            return "; ".join(details) or "changed"
        parts: list[str] = []
        if self.pathnames:
            shown = ", ".join(self.pathnames[:5])
            if len(self.pathnames) > 5:
                shown += f", +{len(self.pathnames) - 5} more"
            parts.append("edited " + shown)
        for op in self.project_ops:
            if not isinstance(op, dict):
                continue
            for key, verb in (("add", "added"), ("remove", "removed"), ("rename", "renamed")):
                item = op.get(key)
                if not isinstance(item, dict):
                    continue
                old = str(item.get("pathname") or "")
                new = str(item.get("newPathname") or "")
                parts.append(f"{verb} {old}" + (f" -> {new}" if new and key == "rename" else ""))
        return "; ".join(parts) or "no file changes"


def get_updates(http: HttpApi, *, max_updates: int = 2000) -> list[HistoryUpdate]:
    """Fetch history updates, following ``nextBeforeTimestamp`` pagination."""
    updates: list[HistoryUpdate] = []
    before: int | None = None
    seen_before: set[int] = set()
    while len(updates) < max_updates:
        data = http.get_updates(before=before, min_count=100)
        batch = data.get("updates") or []
        if not isinstance(batch, list):
            break
        updates.extend(HistoryUpdate.from_dict(item) for item in batch if isinstance(item, dict))
        next_before = data.get("nextBeforeTimestamp")
        if not batch or next_before is None:
            break
        try:
            next_before = int(next_before)
        except (TypeError, ValueError):
            break
        if next_before in seen_before:
            break
        seen_before.add(next_before)
        before = next_before
    return updates[:max_updates]


def latest_version(updates: list[HistoryUpdate]) -> int:
    return max((u.to_v for u in updates), default=0)


def reconstruct(components: list[dict], side: str) -> str:
    """Rebuild the ``from`` or ``to`` text from history diff components."""
    if isinstance(components, dict) and components.get("binary"):
        raise HistoryBinaryError("this is a binary file; textual history is not available")
    if side not in {"from", "to"}:
        raise ValueError("side must be 'from' or 'to'")
    parts: list[str] = []
    for component in components:
        if not isinstance(component, dict):
            continue
        if "u" in component:
            parts.append(str(component.get("u") or ""))
        elif side == "to" and "i" in component:
            parts.append(str(component.get("i") or ""))
        elif side == "from" and "d" in component:
            parts.append(str(component.get("d") or ""))
    return "".join(parts)


def get_version_text(http: HttpApi, path: str, version: int) -> str:
    components = http.get_file_diff(path, version, version)
    return reconstruct(components, "to")


def get_diff_texts(
    http: HttpApi, path: str, from_version: int, to_version: int
) -> tuple[str, str, list[dict]]:
    components = http.get_file_diff(path, from_version, to_version)
    if isinstance(components, dict) and components.get("binary"):
        raise HistoryBinaryError("this is a binary file; textual history is not available")
    return (
        reconstruct(components, "from"),
        reconstruct(components, "to"),
        components,
    )
