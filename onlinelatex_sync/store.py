"""Local mirror, persistent state, and bidirectional synchronisation."""

from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .config import Config
from .errors import PresenceError, SyncError
from .http_client import HttpApi
from .model import Entity, path_join, path_name, path_parent
from .ops import (
    replace_op,
    sha256_text,
    unified_diff,
)
from .socket_client import DocSnapshot, RealtimeClient


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_text_file(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def safe_relative_path(value: str) -> str:
    value = value.replace("\\", "/")
    parts = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise SyncError(f"path escapes the project: {value!r}")
        parts.append(part)
    if not parts:
        raise SyncError("path must not be empty")
    return "/".join(parts)


@dataclass
class FileState:
    id: str
    kind: str
    version: int | None
    sha256: str
    synced_at: float

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "version": self.version,
            "sha256": self.sha256,
            "synced_at": self.synced_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FileState":
        return cls(
            id=str(data.get("id")),
            kind=str(data.get("kind") or "doc"),
            version=data.get("version"),
            sha256=str(data.get("sha256") or ""),
            synced_at=float(data.get("synced_at") or 0),
        )


class State:
    def __init__(self, path: Path, project_id: str):
        self.path = path
        self.project_id = project_id
        self.files: dict[str, FileState] = {}
        self.updated_at: float = 0
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SyncError(f"cannot read state file {self.path}: {exc}") from exc
        if data.get("project_id") not in (None, self.project_id):
            raise SyncError(
                f"state file belongs to project {data.get('project_id')}, "
                f"not {self.project_id}"
            )
        self.updated_at = float(data.get("updated_at") or 0)
        for rel, item in (data.get("files") or {}).items():
            self.files[rel] = FileState.from_dict(item)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = time.time()
        payload = {
            "version": 1,
            "project_id": self.project_id,
            "updated_at": self.updated_at,
            "files": {rel: item.to_dict() for rel, item in sorted(self.files.items())},
        }
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    def get(self, rel: str) -> FileState | None:
        return self.files.get(rel)

    def put(self, rel: str, item: FileState) -> None:
        self.files[rel] = item

    def record(self, rel: str, entity: Entity, sha256: str, version: int | None) -> None:
        self.files[rel] = FileState(
            id=entity.id,
            kind=entity.kind,
            version=version,
            sha256=sha256,
            synced_at=time.time(),
        )

    def remove(self, rel: str) -> None:
        self.files.pop(rel, None)


class Mirror:
    def __init__(self, root: Path):
        self.root = root

    def path_for(self, rel: str) -> Path:
        rel = safe_relative_path(rel)
        candidate = (self.root / Path(*rel.split("/"))).resolve()
        root = self.root.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise SyncError(f"path escapes the mirror directory: {rel}") from exc
        return candidate

    def exists(self, rel: str) -> bool:
        return self.path_for(rel).is_file()

    def read_text(self, rel: str) -> str:
        return read_text_file(self.path_for(rel))

    def write_text(self, rel: str, text: str) -> None:
        path = self.path_for(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def read_bytes(self, rel: str) -> bytes:
        return self.path_for(rel).read_bytes()

    def write_bytes(self, rel: str, data: bytes) -> None:
        path = self.path_for(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def delete(self, rel: str) -> None:
        import shutil

        path = self.path_for(rel)
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
        # Remove empty parent directories, but stop at the mirror root.
        parent = path.parent
        root = self.root.resolve()
        while parent != root and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def sha256(self, rel: str) -> str:
        return hash_bytes(self.path_for(rel).read_bytes())

    def list_files(self, prefix: str = "") -> list[str]:
        if not self.root.is_dir():
            return []
        result: list[str] = []
        for path in self.root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            if any(part.startswith(".onlinelatex") for part in rel.split("/")):
                continue
            if prefix and not (rel == prefix or rel.startswith(prefix.rstrip("/") + "/")):
                continue
            result.append(rel)
        return sorted(result)


@dataclass
class Change:
    action: str
    path: str
    status: str = "done"
    message: str = ""
    version_before: int | None = None
    version_after: int | None = None
    diff: str = ""

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "path": self.path,
            "status": self.status,
            "message": self.message,
            "version_before": self.version_before,
            "version_after": self.version_after,
            "diff": self.diff,
        }


@dataclass
class SyncReport:
    changes: list[Change] = field(default_factory=list)

    def add(self, change: Change) -> Change:
        self.changes.append(change)
        return change

    @property
    def conflicts(self) -> list[Change]:
        return [c for c in self.changes if c.status == "conflict"]

    def to_dict(self) -> dict:
        return {
            "changes": [c.to_dict() for c in self.changes],
            "summary": {
                "total": len(self.changes),
                "done": sum(1 for c in self.changes if c.status == "done"),
                "conflicts": len(self.conflicts),
                "skipped": sum(1 for c in self.changes if c.status == "skipped"),
            },
        }


def _selected(rel: str, filters: list[str] | None) -> bool:
    if not filters:
        return True
    for item in filters:
        item = safe_relative_path(item)
        if rel == item or rel.startswith(item + "/"):
            return True
    return False


class SyncEngine:
    def __init__(self, config: Config, http: HttpApi | None = None):
        self.config = config
        self.http = http or HttpApi(config)
        self.state = State(
            config.state_dir / f"{config.project_id}.json", config.project_id
        )
        self.mirror = Mirror(config.mirror_dir)

    # -- locking ---------------------------------------------------------
    @contextmanager
    def lock(self, rel: str, *, stale_after: float = 300) -> Iterator[None]:
        key = hashlib.sha1(
            f"{self.config.project_id}:{rel}".encode("utf-8")
        ).hexdigest()[:16]
        lock_dir = self.config.lock_dir / self.config.project_id
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{key}.lock"
        if lock_path.exists():
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = stale_after + 1
            if age > stale_after:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
            else:
                raise PresenceError(
                    f"another local agent is editing {rel} "
                    f"(lock: {lock_path}, age {age:.0f}s). "
                    "Wait for it to finish or remove the stale lock."
                )
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise PresenceError(f"another local agent is editing {rel}") from exc
        try:
            os.write(fd, f"{os.getpid()} {time.time()}\n".encode("ascii"))
            os.close(fd)
            yield
        finally:
            try:
                lock_path.unlink()
            except OSError:
                pass

    # -- shared helpers --------------------------------------------------
    def _connect(self) -> RealtimeClient:
        return RealtimeClient(self.config, self.http).connect()

    def _remote_text(self, rt: RealtimeClient, entity: Entity) -> DocSnapshot:
        return rt.read_doc(entity.id)

    def _record_snapshot(self, rel: str, entity: Entity, snapshot: DocSnapshot) -> None:
        self.state.record(rel, entity, sha256_text(snapshot.text), snapshot.version)

    def _conflict_copy(self, rel: str, text: str) -> str:
        base = rel + ".remote"
        candidate = base
        index = 1
        while self.mirror.exists(candidate):
            candidate = f"{rel}.remote-{index}"
            index += 1
        self.mirror.write_text(candidate, text)
        return candidate

    def _ensure_folders(self, rt: RealtimeClient, rel: str) -> str:
        """Create missing parent folders for ``rel``; return parent folder id."""
        parent = path_parent(rel)
        tree = rt.require_tree()
        if not parent:
            return tree.root_id
        current_id = tree.root_id
        current_path = ""
        for part in parent.split("/"):
            current_path = path_join(current_path, part)
            existing = tree.get(current_path)
            if existing is not None:
                current_id = existing.id
                continue
            data = self.http.create_folder(part, current_id)
            entity = Entity(
                id=str(data["_id"]),
                name=part,
                kind="folder",
                path=current_path,
                parent_id=current_id,
            )
            tree.entities[current_path] = entity
            tree.by_id[entity.id] = entity
            current_id = entity.id
        return current_id

    def _create_doc(self, rt: RealtimeClient, rel: str, content: str) -> tuple[Entity, DocSnapshot]:
        parent_id = self._ensure_folders(rt, rel)
        name = path_name(rel)
        data = self.http.create_doc(name, parent_id)
        entity = Entity(
            id=str(data["_id"]),
            name=name,
            kind="doc",
            path=rel,
            parent_id=parent_id,
        )
        rt.require_tree().entities[rel] = entity
        rt.require_tree().by_id[entity.id] = entity
        snapshot = rt.join_doc(entity.id)
        if content:
            op = replace_op(snapshot.text, content)
            if op:
                base_version = snapshot.version
                rt.apply_op(entity.id, op, base_version)
                snapshot = rt.refresh_after_write(entity.id, base_version)
        return entity, snapshot

    def _create_file(self, rt: RealtimeClient, rel: str, data: bytes) -> Entity:
        parent_id = self._ensure_folders(rt, rel)
        name = path_name(rel)
        result = self.http.upload_file(name, parent_id, data)
        entity = Entity(
            id=str(result["_id"]),
            name=name,
            kind="file",
            path=rel,
            parent_id=parent_id,
        )
        rt.require_tree().entities[rel] = entity
        rt.require_tree().by_id[entity.id] = entity
        return entity

    def _guard_presence(self, rt: RealtimeClient, entity: Entity, *, force: bool) -> None:
        if force:
            return
        page = self.http.get_project_page()
        users = rt.collaborators(include_self=True)
        active = [
            u for u in users
            if not u.get("is_self") and str(u.get("doc_id") or "") == entity.id
        ]
        other_users = [
            u for u in active if str(u.get("user_id") or "") != str(page.user_id)
        ]
        if self.config.block_on_other_clients and active:
            names = ", ".join(u.get("name") or u.get("email") or u["client_id"] for u in active)
            raise PresenceError(
                f"{entity.path} is open in another client ({names}); "
                "close it or use --force"
            )
        if other_users:
            names = ", ".join(
                u.get("name") or u.get("email") or u["client_id"] for u in other_users
            )
            raise PresenceError(
                f"{entity.path} is open in another account ({names}); "
                "wait, or use --allow-collaborators/--force"
            )

    def _push_doc(
        self,
        rt: RealtimeClient,
        rel: str,
        entity: Entity,
        content: str,
        entry: FileState | None,
        *,
        force: bool = False,
    ) -> Change:
        self._guard_presence(rt, entity, force=force)
        snapshot = rt.join_doc(entity.id)
        change = Change(
            action="push",
            path=rel,
            version_before=snapshot.version,
        )
        if entry is not None and snapshot.version != entry.version and not force:
            # The version token can lag behind the content on Overleaf's
            # realtime cache.  Treat identical content as "not changed".
            if sha256_text(snapshot.text) != entry.sha256:
                change.status = "conflict"
                change.message = (
                    f"remote version {snapshot.version} != last synced {entry.version}"
                )
                return change
        op = replace_op(snapshot.text, content, max_diff_chars=self.config.max_diff_chars)
        if not op:
            self.mirror.write_text(rel, snapshot.text)
            self._record_snapshot(rel, entity, snapshot)
            change.status = "skipped"
            change.message = "identical"
            return change
        change.diff = unified_diff(snapshot.text, content, path=rel, max_lines=300)
        rt.apply_op(entity.id, op, snapshot.version)
        refreshed = rt.refresh_after_write(entity.id, snapshot.version)
        change.version_after = refreshed.version
        if refreshed.text != content:
            change.message = (
                "remote text differs after applying the update "
                "(a concurrent edit was merged; the local mirror now holds the merged text)"
            )
        # Write the canonical text back so Windows CRLF files do not look dirty
        # immediately after a successful push.
        self.mirror.write_text(rel, refreshed.text)
        self.state.record(rel, entity, sha256_text(refreshed.text), refreshed.version)
        rt.leave_doc(entity.id)
        return change

    # -- pull ------------------------------------------------------------
    def pull(
        self,
        paths: list[str] | None = None,
        *,
        include_binary: bool = True,
        force: bool = False,
        dry_run: bool = False,
    ) -> SyncReport:
        report = SyncReport()
        with self._connect() as rt:
            tree = rt.require_tree()
            entities: list[Entity] = list(tree.all_docs())
            if include_binary:
                entities += list(tree.all_files())
            entities.sort(key=lambda e: e.path)
            for entity in entities:
                rel = entity.path
                if not _selected(rel, paths):
                    continue
                entry = self.state.get(rel)
                local_exists = self.mirror.exists(rel)
                local_dirty = bool(
                    local_exists and entry and self.mirror.sha256(rel) != entry.sha256
                )
                if local_exists and local_dirty and not force:
                    change = Change(action="pull", path=rel, status="conflict")
                    if entity.kind == "doc":
                        snapshot = rt.read_doc(entity.id)
                        copy = self._conflict_copy(rel, snapshot.text)
                        change.message = (
                            f"local file has unsynced changes; remote copy written to {copy}"
                        )
                    else:
                        change.message = "local file has unsynced changes; download skipped"
                    report.add(change)
                    continue
                if entity.kind == "doc":
                    snapshot = rt.read_doc(entity.id)
                    change = Change(
                        action="pull",
                        path=rel,
                        version_before=snapshot.version,
                        version_after=snapshot.version,
                    )
                    if local_exists and not force:
                        try:
                            local_text = self.mirror.read_text(rel)
                        except (OSError, UnicodeDecodeError):
                            local_text = None
                        if entry is None and local_text != snapshot.text:
                            copy = self._conflict_copy(rel, snapshot.text)
                            change.status = "conflict"
                            change.message = (
                                f"local file is untracked and differs from remote; "
                                f"remote copy written to {copy}"
                            )
                            report.add(change)
                            continue
                        if local_text == snapshot.text:
                            change.status = "skipped"
                            change.message = "already up to date"
                            if not dry_run:
                                if self.mirror.sha256(rel) != sha256_text(snapshot.text):
                                    # Normalise CRLF from Windows editors.
                                    self.mirror.write_text(rel, snapshot.text)
                                self._record_snapshot(rel, entity, snapshot)
                            report.add(change)
                            continue
                        change.diff = unified_diff(
                            local_text or "", snapshot.text, path=rel, max_lines=200
                        )
                    if not dry_run:
                        self.mirror.write_text(rel, snapshot.text)
                        self._record_snapshot(rel, entity, snapshot)
                    report.add(change)
                else:
                    data = self.http.download_file(entity.id)
                    change = Change(action="pull", path=rel)
                    if local_exists:
                        if self.mirror.sha256(rel) == hash_bytes(data):
                            change.status = "skipped"
                            change.message = "already up to date"
                            if not dry_run and entry is None:
                                self.state.record(rel, entity, hash_bytes(data), None)
                            report.add(change)
                            continue
                        if entry is None and not force:
                            change.status = "conflict"
                            change.message = (
                                "local file is untracked and differs from remote; "
                                "download skipped"
                            )
                            report.add(change)
                            continue
                    if not dry_run:
                        self.mirror.write_bytes(rel, data)
                        self.state.record(rel, entity, hash_bytes(data), None)
                    report.add(change)
            if not dry_run:
                self.state.save()
        return report

    # -- push ------------------------------------------------------------
    def push(
        self,
        paths: list[str] | None = None,
        *,
        add_new: bool = True,
        include_binary: bool = True,
        delete_remote: bool = False,
        force: bool = False,
        dry_run: bool = False,
    ) -> SyncReport:
        report = SyncReport()
        with self._connect() as rt:
            tree = rt.require_tree()
            local_files = self.mirror.list_files()
            local_set = set(local_files)
            for rel in local_files:
                if not _selected(rel, paths):
                    continue
                entry = self.state.get(rel)
                entity = tree.get(rel)
                local_path = self.mirror.path_for(rel)
                content_bytes = local_path.read_bytes()
                if entity is None:
                    if entry is not None:
                        report.add(Change(
                            action="push", path=rel, status="skipped",
                            message="remote file was deleted; local copy kept",
                        ))
                        continue
                    if not add_new:
                        report.add(Change(
                            action="push", path=rel, status="skipped",
                            message="new local file (use --add-new to upload)",
                        ))
                        continue
                    if dry_run:
                        report.add(Change(action="push", path=rel, status="planned",
                                          message="new remote file"))
                        continue
                    if self.config.is_text_path(rel):
                        text = read_text_file(local_path)
                        entity, snapshot = self._create_doc(rt, rel, text)
                        self.mirror.write_text(rel, snapshot.text)
                        self._record_snapshot(rel, entity, snapshot)
                        report.add(Change(
                            action="push", path=rel, version_after=snapshot.version,
                            message="created remote document",
                        ))
                    elif include_binary:
                        entity = self._create_file(rt, rel, content_bytes)
                        self.state.record(rel, entity, hash_bytes(content_bytes), None)
                        report.add(Change(action="push", path=rel,
                                          message="uploaded new file"))
                    else:
                        report.add(Change(action="push", path=rel, status="skipped",
                                          message="binary uploads are disabled"))
                    continue

                if entry is None:
                    # Remote exists but this file was never pulled.  Only adopt
                    # it when the contents match; never overwrite blindly.
                    if entity.kind == "doc":
                        snapshot = rt.read_doc(entity.id)
                        remote_sha = sha256_text(snapshot.text)
                    else:
                        remote_sha = hash_bytes(self.http.download_file(entity.id))
                    local_sha = hash_bytes(content_bytes)
                    if remote_sha == local_sha:
                        if not dry_run:
                            self.state.record(rel, entity, local_sha,
                                              snapshot.version if entity.kind == "doc" else None)
                        report.add(Change(action="push", path=rel, status="skipped",
                                          message="untracked but identical; state adopted"))
                    else:
                        report.add(Change(
                            action="push", path=rel, status="conflict",
                            message="remote file exists but has never been pulled locally",
                        ))
                    continue

                local_sha = hash_bytes(content_bytes)
                if local_sha == entry.sha256:
                    continue
                if entity.kind == "doc":
                    if not self.config.is_text_path(rel):
                        report.add(Change(action="push", path=rel, status="skipped",
                                          message="not a text file"))
                        continue
                    text = read_text_file(local_path)
                    if dry_run:
                        snapshot = rt.read_doc(entity.id)
                        change = Change(action="push", path=rel, status="planned",
                                        version_before=snapshot.version,
                                        message="local changes")
                        change.diff = unified_diff(snapshot.text, text, path=rel, max_lines=200)
                        report.add(change)
                    else:
                        change = self._push_doc(rt, rel, entity, text, entry, force=force)
                        report.add(change)
                else:
                    if not include_binary:
                        report.add(Change(action="push", path=rel, status="skipped",
                                          message="binary uploads are disabled"))
                        continue
                    if entry.sha256 != local_sha:
                        change = Change(action="push", path=rel)
                        remote_data = self.http.download_file(entity.id)
                        remote_sha = hash_bytes(remote_data)
                        if remote_sha != entry.sha256 and not force:
                            change.status = "conflict"
                            change.message = (
                                "remote binary file changed since the last pull; "
                                "pull and merge manually (or use --force)"
                            )
                        elif not force:
                            change.status = "conflict"
                            change.message = (
                                "binary files cannot be merged; re-run with --force "
                                "to replace the remote file (delete + upload)"
                            )
                        elif dry_run:
                            change.status = "planned"
                            change.message = "would replace the remote binary file"
                        else:
                            self.http.delete_entity("file", entity.id)
                            new_entity = self._create_file(rt, rel, content_bytes)
                            self.state.record(rel, new_entity, local_sha, None)
                            change.message = "remote file replaced"
                        report.add(change)

            # Local deletions
            for rel, entry in list(self.state.files.items()):
                if rel in local_set or not _selected(rel, paths):
                    continue
                entity = tree.get(rel)
                if entity is None:
                    if not dry_run:
                        self.state.remove(rel)
                    report.add(Change(action="push", path=rel, status="skipped",
                                      message="already deleted remotely"))
                    continue
                if delete_remote:
                    if not dry_run:
                        self.http.delete_entity(entity.kind, entity.id)
                        self.state.remove(rel)
                        tree.entities.pop(rel, None)
                    report.add(Change(action="push", path=rel,
                                      message="deleted remote file"))
                else:
                    report.add(Change(
                        action="push", path=rel, status="skipped",
                        message="deleted locally; remote copy kept (use --delete-remote)",
                    ))
            if not dry_run:
                self.state.save()
        return report

    # -- sync ------------------------------------------------------------
    def sync(
        self,
        paths: list[str] | None = None,
        *,
        include_binary: bool = True,
        add_new: bool = True,
        force: bool = False,
        dry_run: bool = False,
    ) -> SyncReport:
        """Pull clean remote changes, push clean local changes, report conflicts."""
        report = SyncReport()
        with self._connect() as rt:
            tree = rt.require_tree()
            local_files = self.mirror.list_files()
            local_set = set(local_files)
            remote_entities: dict[str, Entity] = {
                e.path: e for e in tree.all_docs()
            }
            if include_binary:
                remote_entities.update({e.path: e for e in tree.all_files()})

            # 1. Remote files: pull when clean, push when only local changed.
            for rel, entity in sorted(remote_entities.items()):
                if not _selected(rel, paths):
                    continue
                entry = self.state.get(rel)
                local_exists = rel in local_set
                if not local_exists:
                    if entry is not None:
                        report.add(Change(
                            action="sync", path=rel, status="skipped",
                            message="deleted locally; remote copy kept",
                        ))
                        continue
                    # New remote file
                    if entity.kind == "doc":
                        snapshot = rt.read_doc(entity.id)
                        if not dry_run:
                            self.mirror.write_text(rel, snapshot.text)
                            self._record_snapshot(rel, entity, snapshot)
                        report.add(Change(action="pull", path=rel,
                                          version_after=snapshot.version,
                                          message="new remote document"))
                    else:
                        data = self.http.download_file(entity.id)
                        if not dry_run:
                            self.mirror.write_bytes(rel, data)
                            self.state.record(rel, entity, hash_bytes(data), None)
                        report.add(Change(action="pull", path=rel,
                                          message="new remote file"))
                    continue

                local_sha = self.mirror.sha256(rel)
                local_dirty = entry is not None and local_sha != entry.sha256
                if entry is None:
                    # Untracked local file.  Adopt if identical to remote.
                    if entity.kind == "doc":
                        snapshot = rt.read_doc(entity.id)
                        remote_sha = sha256_text(snapshot.text)
                        version = snapshot.version
                    else:
                        data = self.http.download_file(entity.id)
                        remote_sha = hash_bytes(data)
                        version = None
                    if remote_sha == local_sha:
                        if not dry_run:
                            self.state.record(rel, entity, local_sha, version)
                        report.add(Change(action="sync", path=rel, status="skipped",
                                          message="untracked but identical; state adopted"))
                    else:
                        report.add(Change(
                            action="sync", path=rel, status="conflict",
                            message="remote and local differ, and no sync state exists",
                        ))
                    continue

                if entity.kind == "doc":
                    snapshot = rt.read_doc(entity.id)
                    remote_sha = sha256_text(snapshot.text)
                    remote_changed = remote_sha != entry.sha256
                    if remote_changed and not local_dirty:
                        if not dry_run:
                            self.mirror.write_text(rel, snapshot.text)
                            self.state.record(rel, entity, remote_sha, snapshot.version)
                        report.add(Change(action="pull", path=rel,
                                          version_before=entry.version,
                                          version_after=snapshot.version,
                                          message="pulled remote changes"))
                    elif local_dirty and not remote_changed:
                        if dry_run:
                            report.add(Change(action="push", path=rel, status="planned",
                                              message="local changes"))
                        else:
                            change = self._push_doc(rt, rel, entity,
                                                    self.mirror.read_text(rel), entry,
                                                    force=force)
                            report.add(change)
                    elif local_dirty and remote_changed:
                        copy = self._conflict_copy(rel, snapshot.text)
                        report.add(Change(
                            action="sync", path=rel, status="conflict",
                            message=(
                                f"both sides changed: local version {entry.version} and "
                                f"remote version {snapshot.version}; remote copy at {copy}"
                            ),
                        ))
                    elif snapshot.version != entry.version and not dry_run:
                        # Content is identical; only the version token drifted.
                        self.state.record(rel, entity, remote_sha, snapshot.version)
                else:
                    data = self.http.download_file(entity.id)
                    remote_sha = hash_bytes(data)
                    remote_changed = remote_sha != entry.sha256
                    if remote_changed and not local_dirty:
                        if not dry_run:
                            self.mirror.write_bytes(rel, data)
                            self.state.record(rel, entity, remote_sha, None)
                        report.add(Change(action="pull", path=rel,
                                          message="pulled remote binary file"))
                    elif local_dirty and not remote_changed:
                        if not include_binary:
                            report.add(Change(action="sync", path=rel, status="skipped",
                                              message="binary uploads are disabled"))
                        elif not force:
                            report.add(Change(
                                action="sync", path=rel, status="conflict",
                                message="binary file changed locally; use --force to replace",
                            ))
                        elif dry_run:
                            report.add(Change(action="push", path=rel, status="planned",
                                              message="would replace remote binary"))
                        else:
                            self.http.delete_entity("file", entity.id)
                            new_entity = self._create_file(rt, rel, data)
                            self.state.record(rel, new_entity, remote_sha, None)
                            report.add(Change(action="push", path=rel,
                                              message="remote binary replaced"))
                    elif local_dirty and remote_changed:
                        report.add(Change(
                            action="sync", path=rel, status="conflict",
                            message="both binary files changed",
                        ))

            # 2. Local files that do not exist remotely.
            for rel in local_files:
                if not _selected(rel, paths):
                    continue
                if rel in remote_entities:
                    continue
                entry = self.state.get(rel)
                if entry is not None:
                    report.add(Change(
                        action="sync", path=rel, status="skipped",
                        message="remote file was deleted; local copy kept",
                    ))
                    continue
                if not add_new:
                    report.add(Change(action="sync", path=rel, status="skipped",
                                      message="new local file (use --add-new)"))
                    continue
                if dry_run:
                    report.add(Change(action="push", path=rel, status="planned",
                                      message="new local file"))
                    continue
                if self.config.is_text_path(rel):
                    text = read_text_file(self.mirror.path_for(rel))
                    entity, snapshot = self._create_doc(rt, rel, text)
                    self.mirror.write_text(rel, snapshot.text)
                    self._record_snapshot(rel, entity, snapshot)
                    report.add(Change(action="push", path=rel,
                                      version_after=snapshot.version,
                                      message="created remote document"))
                elif include_binary:
                    data = self.mirror.read_bytes(rel)
                    entity = self._create_file(rt, rel, data)
                    self.state.record(rel, entity, hash_bytes(data), None)
                    report.add(Change(action="push", path=rel,
                                      message="uploaded new remote file"))
                else:
                    report.add(Change(action="sync", path=rel, status="skipped",
                                      message="new binary file (uploads disabled)"))
            if not dry_run:
                self.state.save()
        return report

    # -- diff ------------------------------------------------------------
    def diff(self, paths: list[str] | None = None) -> list[dict]:
        results: list[dict] = []
        with self._connect() as rt:
            tree = rt.require_tree()
            entities: dict[str, Entity] = {e.path: e for e in tree.all_docs()}
            entities.update({e.path: e for e in tree.all_files()})
            for rel, entity in sorted(entities.items()):
                if not _selected(rel, paths):
                    continue
                if not self.mirror.exists(rel):
                    results.append({"path": rel, "status": "missing_local", "diff": ""})
                    continue
                if entity.kind == "doc":
                    snapshot = rt.read_doc(entity.id)
                    local_text = self.mirror.read_text(rel)
                    if local_text == snapshot.text:
                        results.append({"path": rel, "status": "same", "diff": ""})
                    else:
                        results.append({
                            "path": rel,
                            "status": "different",
                            "diff": unified_diff(local_text, snapshot.text, path=rel),
                            "local_version": self.state.get(rel).version if self.state.get(rel) else None,
                            "remote_version": snapshot.version,
                        })
                else:
                    data = self.http.download_file(entity.id)
                    local_data = self.mirror.read_bytes(rel)
                    results.append({
                        "path": rel,
                        "status": "same" if local_data == data else "different",
                        "diff": "",
                    })
            for rel in self.mirror.list_files():
                if not _selected(rel, paths):
                    continue
                if rel not in entities:
                    results.append({"path": rel, "status": "missing_remote", "diff": ""})
        return results

    # -- local status ----------------------------------------------------
    def local_status(self) -> dict:
        dirty = []
        missing = []
        untracked = []
        tracked = set(self.state.files)
        for rel, entry in sorted(self.state.files.items()):
            if not self.mirror.exists(rel):
                missing.append(rel)
                continue
            if self.mirror.sha256(rel) != entry.sha256:
                dirty.append(rel)
        for rel in self.mirror.list_files():
            if rel not in tracked:
                untracked.append(rel)
        return {
            "mirror_dir": str(self.mirror.root),
            "state_file": str(self.state.path),
            "tracked": len(self.state.files),
            "dirty": dirty,
            "missing": missing,
            "untracked": untracked,
            "last_sync": self.state.updated_at,
        }
