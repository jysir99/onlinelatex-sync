"""Command-line interface for onlinelatex-sync.

The commands deliberately mirror ordinary file-editing operations: read a line,
replace a line range, insert, delete, replace text, write a whole file.  Line
numbers are 1-based and inclusive.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import Config
from .errors import (
    AuthError,
    ConfigError,
    ConflictError,
    NotFoundError,
    PresenceError,
    ProtocolError,
    SyncError,
)
from .history import (
    HistoryUpdate,
    get_diff_texts,
    get_updates,
    get_version_text,
    latest_version,
)
from .http_client import HttpApi
from .model import Entity, normalise_path, path_name, path_parent
from .ops import (
    RangeError,
    append_text,
    decode_overleaf_text,
    delete_lines,
    has_non_bmp,
    insert_lines,
    line_count,
    replace_lines,
    replace_op,
    replace_text,
    resolve_comment_anchor,
    sha256_text,
    split_lines,
    unified_diff,
)
from .socket_client import RealtimeClient
from .store import SyncEngine, SyncReport


# ---------------------------------------------------------------------------
# Shared argument handling
# ---------------------------------------------------------------------------

def add_common(parser: argparse.ArgumentParser) -> None:
    # SUPPRESS keeps a value given before the subcommand from being overwritten
    # by the subparser's default.  main() fills in absent defaults.
    parser.add_argument("--config", default=argparse.SUPPRESS, help="path to config.json")
    parser.add_argument("--project", default=argparse.SUPPRESS, help="project id or URL (overrides config)")
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable JSON output")
    parser.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS,
                        help="only print errors")
    parser.add_argument("--force", action="store_true", default=argparse.SUPPRESS,
                        help="bypass conflict/presence checks")
    parser.add_argument(
        "--allow-collaborators",
        action="store_true",
        default=argparse.SUPPRESS,
        help="allow editing while another account has the same document open",
    )
    parser.add_argument(
        "--strict-presence",
        action="store_true",
        default=argparse.SUPPRESS,
        help="also block when another client of the same account has the file open",
    )
    parser.add_argument(
        "--no-mirror",
        action="store_true",
        default=argparse.SUPPRESS,
        help="do not update the local mirror after a remote edit",
    )
    parser.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="show what would change")
    parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS,
                        help="network timeout in seconds")


def text_input_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--text-file", help="read the replacement text from a UTF-8 file")
    parser.add_argument("--stdin", action="store_true", help="read the replacement text from stdin")
    parser.add_argument(
        "--escape",
        action="store_true",
        help=r"interpret \n and \t in a positional text argument",
    )


class Context:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.config = Config.load(args.config, args.project)
        if getattr(args, "timeout", None):
            self.config.request_timeout = args.timeout
        self.http = HttpApi(self.config)
        self.engine = SyncEngine(self.config, self.http)

    @property
    def json(self) -> bool:
        return bool(self.args.json)

    def emit(self, data: Any, text: str = "") -> None:
        if self.json:
            print(json.dumps({"ok": True, "command": self.args.command, "data": data},
                             ensure_ascii=False))
        elif text and not self.args.quiet:
            print(text)

    def warn(self, message: str) -> None:
        if not self.args.quiet:
            print(f"warning: {message}", file=sys.stderr)


def decode_escapes(value: str) -> str:
    return (
        value.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\\\\", "\\")
    )


def _normalise_text_input(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def resolve_text(args: argparse.Namespace, positional: str | None, *, name: str = "text") -> str:
    if getattr(args, "text_file", None):
        return _normalise_text_input(
            Path(args.text_file).read_text(encoding="utf-8-sig")
        )
    if getattr(args, "stdin", False):
        return _normalise_text_input(sys.stdin.read())
    if positional is None:
        raise SyncError(f"no {name} provided (use a positional argument, --text-file, or --stdin)")
    if positional == "-":
        return _normalise_text_input(sys.stdin.read())
    if positional.startswith("@"):
        return _normalise_text_input(
            Path(positional[1:]).read_text(encoding="utf-8-sig")
        )
    if getattr(args, "escape", False):
        return decode_escapes(positional)
    return positional


def resolve_optional_text(
    args: argparse.Namespace,
    positional: str | None,
    *,
    file_attr: str,
    name: str,
) -> str:
    if getattr(args, file_attr, None):
        return _normalise_text_input(
            Path(getattr(args, file_attr)).read_text(encoding="utf-8-sig")
        )
    if positional is None:
        raise SyncError(f"no {name} provided")
    if positional == "-":
        return _normalise_text_input(sys.stdin.read())
    if positional.startswith("@"):
        return _normalise_text_input(
            Path(positional[1:]).read_text(encoding="utf-8-sig")
        )
    if getattr(args, "escape", False):
        return decode_escapes(positional)
    return positional


def format_entity(entity: Entity) -> str:
    marker = {"doc": "doc ", "file": "file", "folder": "dir "}[entity.kind]
    return f"{marker} {entity.path}"


def format_collaborator(user: dict) -> str:
    name = user.get("name") or user.get("email") or "(unknown)"
    if user.get("is_self"):
        name += " (you)"
    location = user.get("path") or "-"
    cursor = ""
    if user.get("row") is not None:
        cursor = f":{int(user['row']) + 1}:{int(user.get('column') or 0) + 1}"
    age = user.get("age")
    age_text = f"{age:.0f}s" if isinstance(age, (int, float)) else "?"
    return f"{name}  {location}{cursor}  last seen {age_text}"


# ---------------------------------------------------------------------------
# Presence and edit helpers
# ---------------------------------------------------------------------------

def check_presence(ctx: Context, rt: RealtimeClient, entity: Entity) -> dict:
    if ctx.args.force:
        return {"active": [], "other_users": [], "same_user_clients": []}
    users = rt.collaborators(include_self=True)
    others = [u for u in users if not u.get("is_self")]
    active = [u for u in others if str(u.get("doc_id") or "") == entity.id]
    me = str(ctx.http.get_project_page().user_id)
    other_users = [
        u for u in active if str(u.get("user_id") or "") != me
    ]
    same_account = [
        u for u in active if str(u.get("user_id") or "") == me
    ]
    if other_users and ctx.config.block_on_collaborators and not ctx.args.allow_collaborators:
        names = ", ".join(u.get("name") or u.get("email") or u["client_id"] for u in other_users)
        raise PresenceError(
            f"{entity.path} is currently open in another account ({names}). "
            "Ask them to close it, wait, or use --allow-collaborators/--force."
        )
    if ctx.args.strict_presence and active:
        names = ", ".join(u.get("name") or u.get("email") or u["client_id"] for u in active)
        raise PresenceError(
            f"{entity.path} is open in another client ({names}); "
            "close it or use --force."
        )
    return {
        "active": active,
        "other_users": other_users,
        "same_user_clients": same_account,
    }


def check_local_guard(ctx: Context, path: str, remote_text: str) -> None:
    """Refuse to overwrite a local file that has unsynced edits."""
    if ctx.args.no_mirror:
        return
    mirror = ctx.engine.mirror
    if not mirror.exists(path):
        return
    entry = ctx.engine.state.get(path)
    local_sha = mirror.sha256(path)
    if entry is not None:
        if local_sha != entry.sha256 and not ctx.args.force:
            raise ConflictError(
                f"local copy of {path} has unsynced edits. "
                "Run 'olsync pull'/'olsync push', or use --force/--no-mirror."
            )
    elif sha256_text(remote_text) != local_sha and not ctx.args.force:
        raise ConflictError(
            f"local file {path} exists but is not tracked in the sync state, and "
            "differs from the remote copy. Pull first or use --force."
        )


def record_after_edit(
    ctx: Context,
    entity: Entity,
    text: str,
    version: int,
    *,
    mirror_before_existed: bool,
) -> None:
    if ctx.args.no_mirror:
        return
    mirror = ctx.engine.mirror
    if mirror_before_existed or mirror.exists(entity.path):
        mirror.write_text(entity.path, text)
        ctx.engine.state.record(entity.path, entity, sha256_text(text), version)
        ctx.engine.state.save()


def edit_remote(
    ctx: Context,
    path: str,
    mutate: Callable[[str], str],
    *,
    expect_version: int | None = None,
    expect_sha: str | None = None,
    description: str = "edit",
) -> dict:
    path = normalise_path(path)
    with ctx.engine.lock(path):
        rt = RealtimeClient(ctx.config, ctx.http).connect()
        try:
            tree = rt.require_tree()
            entity = tree.require_doc(path)
            presence = check_presence(ctx, rt, entity)
            if presence["same_user_clients"]:
                ctx.warn(
                    f"{entity.path} is also open in another client of this account; "
                    "edits may interleave (use --strict-presence to block)"
                )
            if presence["other_users"] and ctx.args.allow_collaborators:
                ctx.warn(
                    f"{entity.path} is open in another account; proceeding because "
                    "--allow-collaborators was given"
                )
            mirror_before = ctx.engine.mirror.exists(path)
            last_conflict: ConflictError | None = None
            for attempt in range(2):
                snapshot = rt.join_doc(entity.id)
                check_local_guard(ctx, path, snapshot.text)
                if expect_version is not None and snapshot.version != expect_version:
                    raise ConflictError(
                        f"{path} is at version {snapshot.version}, expected {expect_version}"
                    )
                if expect_sha is not None and sha256_text(snapshot.text) != expect_sha:
                    raise ConflictError(
                        f"{path} content hash does not match --expect-sha "
                        f"(remote sha256 {sha256_text(snapshot.text)})"
                    )
                new_text = mutate(snapshot.text)
                if new_text == snapshot.text:
                    return {
                        "path": path,
                        "changed": False,
                        "message": "no change",
                        "version": snapshot.version,
                        "version_before": snapshot.version,
                        "version_after": snapshot.version,
                        "presence": presence,
                    }
                if has_non_bmp(new_text):
                    ctx.warn(
                        "the text contains non-BMP characters (emoji); Overleaf's OT "
                        "layer may corrupt them"
                    )
                op = replace_op(
                    snapshot.text, new_text, max_diff_chars=ctx.config.max_diff_chars
                )
                diff = unified_diff(snapshot.text, new_text, path=path)
                if ctx.args.dry_run:
                    return {
                        "path": path,
                        "changed": False,
                        "dry_run": True,
                        "diff": diff,
                        "version": snapshot.version,
                        "version_before": snapshot.version,
                        "version_after": snapshot.version,
                        "presence": presence,
                        "description": description,
                    }
                # A remote edit may have arrived while we were computing the
                # operation.  Drain the socket and compare the tracked version.
                rt.poll(0.0)
                current = rt._joined.get(entity.id)  # noqa: SLF001 - same package
                if current is not None and current.version != snapshot.version:
                    last_conflict = ConflictError(
                        f"{path} changed while preparing the edit "
                        f"({snapshot.version} -> {current.version}); retrying"
                    )
                    if attempt == 0:
                        continue
                    raise last_conflict
                try:
                    rt.apply_op(entity.id, op, snapshot.version)
                except ConflictError as exc:
                    last_conflict = exc
                    if attempt == 0:
                        continue
                    raise
                refreshed = rt.refresh_after_write(entity.id, snapshot.version)
                merged = refreshed.text != new_text
                version_after = refreshed.version
                record_after_edit(
                    ctx, entity, refreshed.text, version_after,
                    mirror_before_existed=mirror_before,
                )
                result = {
                    "path": path,
                    "changed": True,
                    "version_before": snapshot.version,
                    "version_after": version_after,
                    "version_token_stale": version_after == snapshot.version,
                    "lines_before": line_count(snapshot.text),
                    "lines_after": line_count(refreshed.text),
                    "sha256": sha256_text(refreshed.text),
                    "merged": merged,
                    "diff": diff,
                    "presence": presence,
                    "description": description,
                }
                if merged:
                    result["message"] = (
                        "a concurrent edit was merged by the server; "
                        "the local mirror contains the merged text"
                    )
                return result
            if last_conflict:
                raise last_conflict
            raise ProtocolError("edit failed without a result")
        finally:
            rt.close()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_status(ctx: Context) -> int:
    page = ctx.http.get_project_page()
    result: dict[str, Any] = {
        "logged_in": True,
        "user": {
            "id": page.user_id,
            "email": page.user_email,
            "name": f"{page.first_name} {page.last_name}".strip(),
            "anonymous": page.anonymous,
        },
        "project": {
            "id": page.project_id,
            "name": page.project_name,
        },
        "config": ctx.config.public_dict(),
        "local": ctx.engine.local_status(),
    }
    realtime: dict[str, Any] | None = None
    realtime_error = None
    try:
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            realtime = rt.status()
            result["permissions"] = rt.permissions
            result["root_doc_id"] = rt.project.get("rootDoc_id")
    except SyncError as exc:
        realtime_error = str(exc)
        result["permissions"] = None
    result["realtime"] = realtime
    if realtime_error:
        result["realtime_error"] = realtime_error

    lines = [
        f"Logged in as {page.user_email or page.user_id}",
        f"Project: {page.project_name} ({page.project_id})",
    ]
    if realtime:
        lines.append(f"Permissions: {realtime['permissions']}")
        lines.append(
            f"Files: {len(realtime['tree'])} entities "
            f"({sum(1 for e in realtime['tree'] if e['kind'] == 'doc')} documents)"
        )
        users = realtime.get("collaborators") or []
        others = [u for u in users if not u.get("is_self")]
        other_accounts = [
            u for u in others if str(u.get("user_id") or "") != str(page.user_id)
        ]
        same_account = [
            u for u in others if str(u.get("user_id") or "") == str(page.user_id)
        ]
        active_paths = sorted({
            u.get("path") for u in others if u.get("path")
        })
        result["collaboration"] = {
            "other_accounts": other_accounts,
            "same_account_clients": same_account,
            "active_paths": active_paths,
            "safe_to_edit_without_force": not (
                other_accounts and ctx.config.block_on_collaborators
            ),
        }
        lines.append(f"Other clients: {len(others)}")
        for user in others:
            suffix = (
                " [same account]"
                if str(user.get("user_id") or "") == str(page.user_id)
                else ""
            )
            lines.append("  " + format_collaborator(user) + suffix)
        lines.append(
            "Safe to edit: "
            + ("yes" if result["collaboration"]["safe_to_edit_without_force"]
               else "no (another account is editing; --allow-collaborators/--force to override)")
        )
    elif realtime_error:
        lines.append(f"Realtime: unavailable ({realtime_error})")
    local = result["local"]
    lines.append(
        f"Mirror: {local['mirror_dir']} "
        f"(tracked {local['tracked']}, dirty {len(local['dirty'])}, "
        f"untracked {len(local['untracked'])}, missing {len(local['missing'])})"
    )
    if local["dirty"]:
        lines.append("  dirty: " + ", ".join(local["dirty"][:10]))
    if local["untracked"]:
        lines.append("  untracked: " + ", ".join(local["untracked"][:10]))
    ctx.emit(result, "\n".join(lines))
    return 0


def cmd_ls(ctx: Context) -> int:
    path = normalise_path(ctx.args.path or "")
    if ctx.args.local:
        files = ctx.engine.mirror.list_files(path)
        data = {"path": path, "entries": [{"path": f, "kind": "file"} for f in files]}
        ctx.emit(data, "\n".join(files))
        return 0
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        tree = rt.require_tree()
        if path:
            entity = tree.get(path)
            if entity is not None and entity.kind != "folder":
                ctx.emit({"path": path, "entries": [entity.to_dict()]}, format_entity(entity))
                return 0
            tree.require_folder(path)
            entries = tree.children(path)
        else:
            entries = sorted(tree.entities.values(), key=lambda e: e.path)
        data = {"path": path, "entries": [e.to_dict() for e in entries]}
        ctx.emit(data, "\n".join(format_entity(e) for e in entries))
    return 0


def cmd_read(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    if ctx.args.local:
        if not ctx.engine.mirror.exists(path):
            raise NotFoundError(f"local file not found: {path}")
        text = ctx.engine.mirror.read_text(path)
        version = None
        entity = None
    else:
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            tree = rt.require_tree()
            entity = tree.require_doc(path)
            snapshot = rt.read_doc(entity.id)
            text = snapshot.text
            version = snapshot.version
    lines = split_lines(text)
    start = ctx.args.start or 1
    end = ctx.args.end if ctx.args.end is not None else len(lines)
    if start < 1 or end < start or end > len(lines):
        raise RangeError(f"line range {start}-{end} is outside the document (1-{len(lines)})")
    selected = lines[start - 1:end]
    numbered = not ctx.args.plain
    if numbered:
        width = len(str(end))
        body = "\n".join(f"{start + i:>{width}}  {line}" for i, line in enumerate(selected))
    else:
        body = "\n".join(selected)
    data = {
        "path": path,
        "version": version,
        "total_lines": len(lines),
        "start": start,
        "end": end,
        "lines": [{"n": start + i, "text": line} for i, line in enumerate(selected)],
        "text": "\n".join(selected),
        "sha256": sha256_text(text),
        "id": entity.id if entity else None,
    }
    ctx.emit(data, body)
    return 0


def cmd_line(ctx: Context) -> int:
    ctx.args.start = ctx.args.number
    ctx.args.end = ctx.args.number
    ctx.args.plain = False
    return cmd_read(ctx)


def _format_history_ts(value: Any) -> str:
    if not isinstance(value, (int, float)):
        return "-"
    try:
        return datetime.fromtimestamp(value / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "-"


def _history_row(update: HistoryUpdate, path: str | None) -> str:
    return (
        f"{update.version_label:<12} "
        f"{_format_history_ts(update.end_ts):<19} "
        f"{update.user_names:<24} "
        f"{update.summary(path)}"
    )


def cmd_history(ctx: Context) -> int:
    path = normalise_path(ctx.args.path) if ctx.args.path else None
    updates = get_updates(ctx.http)
    latest = latest_version(updates)
    selected = [u for u in updates if u.touches(path)] if path else updates
    total = len(selected)
    if not ctx.args.all:
        selected = selected[: max(0, ctx.args.limit)]
    data = {
        "path": path,
        "latest_version": latest,
        "total": total,
        "updates": [
            {**u.raw, "version_label": u.version_label, "summary": u.summary(path)}
            for u in selected
        ],
    }
    if ctx.json:
        ctx.emit(data)
        return 0
    if ctx.args.quiet:
        return 0
    title = f"History for {path}" if path else "Project history"
    print(f"{title} (latest v{latest}, {total} change(s))")
    if not selected:
        print("  no recorded changes")
        return 0
    for update in selected:
        print("  " + _history_row(update, path))
    return 0


def cmd_show_version(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    version = ctx.args.version
    if version < 0:
        raise NotFoundError(f"version must be >= 0 (got {version})")
    text = get_version_text(ctx.http, path, version)
    lines = split_lines(text)
    start = ctx.args.start or 1
    end = ctx.args.end if ctx.args.end is not None else len(lines)
    if start < 1 or end < start or end > len(lines):
        raise RangeError(f"line range {start}-{end} is outside the document (1-{len(lines)})")
    selected = lines[start - 1:end]
    if ctx.args.plain:
        body = "\n".join(selected)
    else:
        width = len(str(end))
        body = "\n".join(
            f"{start + i:>{width}}  {line}" for i, line in enumerate(selected)
        )
    data = {
        "path": path,
        "version": version,
        "historical": True,
        "total_lines": len(lines),
        "start": start,
        "end": end,
        "lines": [{"n": start + i, "text": line} for i, line in enumerate(selected)],
        "text": "\n".join(selected),
        "sha256": sha256_text(text),
    }
    ctx.emit(data, body)
    return 0


def cmd_history_diff(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    from_version = ctx.args.from_version
    to_version = ctx.args.to_version
    from_text, to_text, components = get_diff_texts(
        ctx.http, path, from_version, to_version
    )
    diff = unified_diff(
        from_text, to_text, path=path, context=ctx.args.context
    )
    data = {
        "path": path,
        "from_version": from_version,
        "to_version": to_version,
        "from_sha256": sha256_text(from_text),
        "to_sha256": sha256_text(to_text),
        "diff": diff,
        "components": components,
    }
    if ctx.json:
        ctx.emit(data)
        return 0
    if not ctx.args.quiet:
        print(f"{path}: v{from_version} -> v{to_version}")
        if diff:
            print(diff, end="")
        else:
            print("no differences")
    return 0


def cmd_history_tree(ctx: Context) -> int:
    updates = get_updates(ctx.http)
    latest = latest_version(updates)
    from_version = ctx.args.from_version if ctx.args.from_version is not None else 0
    to_version = ctx.args.to_version if ctx.args.to_version is not None else latest
    changes = ctx.http.get_filetree_diff(from_version, to_version)
    data = {
        "latest_version": latest,
        "from_version": from_version,
        "to_version": to_version,
        "changes": changes,
    }
    if ctx.json:
        ctx.emit(data)
        return 0
    if not ctx.args.quiet:
        print(f"File-tree changes v{from_version} -> v{to_version}")
        if not changes:
            print("  no file-tree changes")
        for change in changes:
            operation = change.get("operation") or "edited"
            line = f"  {operation:<8} {change.get('pathname', '')}"
            if change.get("deletedAtV") is not None:
                line += f"  (deleted at v{change['deletedAtV']})"
            print(line)
    return 0


def cmd_restore_version(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    version = ctx.args.version
    if not ctx.args.yes and not ctx.args.dry_run:
        raise SyncError("refusing to restore without --yes")
    text = get_version_text(ctx.http, path, version)

    def mutate(_old: str) -> str:
        return text

    result = edit_remote(
        ctx, path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description=f"restore version {version}",
    )
    result["restored_from_version"] = version
    _emit_edit(ctx, result)
    return 0


def cmd_replace_line(ctx: Context) -> int:
    text = resolve_text(ctx.args, ctx.args.text)
    line = ctx.args.line

    def mutate(old: str) -> str:
        return replace_lines(old, line, line, text)

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description=f"replace line {line}",
    )
    _emit_edit(ctx, result)
    return 0


def cmd_replace_lines(ctx: Context) -> int:
    text = resolve_text(ctx.args, ctx.args.text)
    start, end = ctx.args.start, ctx.args.end

    def mutate(old: str) -> str:
        return replace_lines(old, start, end, text)

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description=f"replace lines {start}-{end}",
    )
    _emit_edit(ctx, result)
    return 0


def cmd_insert_lines(ctx: Context) -> int:
    text = resolve_text(ctx.args, ctx.args.text)
    before = ctx.args.before

    def mutate(old: str) -> str:
        return insert_lines(old, before, text)

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description=f"insert before line {before}",
    )
    _emit_edit(ctx, result)
    return 0


def cmd_delete_lines(ctx: Context) -> int:
    start = ctx.args.start
    end = ctx.args.end if ctx.args.end is not None else start

    def mutate(old: str) -> str:
        return delete_lines(old, start, end)

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description=f"delete lines {start}-{end}",
    )
    _emit_edit(ctx, result)
    return 0


def cmd_replace(ctx: Context) -> int:
    old = resolve_optional_text(ctx.args, ctx.args.old, file_attr="old_file", name="--old text")
    new = resolve_optional_text(ctx.args, ctx.args.new, file_attr="new_file", name="--new text")
    count = 0 if ctx.args.all else (ctx.args.count or 1)
    replaced_counter = {"n": 0}

    def mutate(text: str) -> str:
        result, n = replace_text(
            text, old, new, count=count, regex=ctx.args.regex
        )
        replaced_counter["n"] = n
        if n == 0:
            raise NotFoundError(f"search text was not found in {ctx.args.path}")
        return result

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description="replace text",
    )
    result["replacements"] = replaced_counter["n"]
    result["description"] = f"replace {replaced_counter['n']} occurrence(s)"
    _emit_edit(ctx, result)
    return 0


def cmd_write(ctx: Context) -> int:
    if ctx.args.file:
        content = Path(ctx.args.file).read_text(encoding="utf-8-sig")
    elif ctx.args.stdin:
        content = sys.stdin.read()
    else:
        raise SyncError("write requires --file or --stdin")
    content = content.replace("\r\n", "\n").replace("\r", "\n")

    def mutate(_old: str) -> str:
        return content

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description="write whole document",
    )
    _emit_edit(ctx, result)
    return 0


def cmd_append(ctx: Context) -> int:
    text = resolve_text(ctx.args, ctx.args.text)

    def mutate(old: str) -> str:
        return append_text(old, text)

    result = edit_remote(
        ctx, ctx.args.path, mutate,
        expect_version=ctx.args.expect_version,
        expect_sha=ctx.args.expect_sha,
        description="append",
    )
    _emit_edit(ctx, result)
    return 0


def _emit_edit(ctx: Context, result: dict) -> None:
    if ctx.json:
        ctx.emit(result)
        return
    if ctx.args.quiet:
        return
    path = result["path"]
    if not result.get("changed"):
        if result.get("dry_run"):
            print(f"would edit {path} ({result.get('description', '')})")
            if result.get("diff"):
                print(result["diff"], end="")
        else:
            print(f"{path}: no change")
        return
    version_note = (
        f"version {result['version_before']} -> {result['version_after']}"
        if result["version_before"] != result["version_after"]
        else "content updated"
    )
    print(
        f"{path}: {result.get('description', 'edited')} "
        f"({version_note}, "
        f"{result['lines_before']} -> {result['lines_after']} lines)"
    )
    if result.get("merged"):
        print(f"note: {result.get('message')}")
    if result.get("diff") and (ctx.args.show_diff or result.get("merged")):
        print(result["diff"], end="")


def cmd_diff(ctx: Context) -> int:
    results = ctx.engine.diff(ctx.args.paths)
    if ctx.json:
        ctx.emit({"files": results})
        return 0
    any_diff = False
    for item in results:
        status = item["status"]
        if status == "same":
            continue
        any_diff = True
        print(f"--- {item['path']} ({status})")
        if item.get("diff"):
            print(item["diff"], end="")
    if not any_diff and not ctx.args.quiet:
        print("no differences")
    return 0


def _print_report(ctx: Context, report: SyncReport) -> None:
    if ctx.json:
        ctx.emit(report.to_dict())
        return
    if not report.changes:
        if not ctx.args.quiet:
            print("already in sync")
        return
    for change in report.changes:
        prefix = f"[{change.status}] {change.action} {change.path}"
        details = []
        if change.version_before is not None:
            details.append(f"v{change.version_before}->v{change.version_after}")
        if change.message:
            details.append(change.message)
        if details:
            prefix += "  " + "  ".join(details)
        print(prefix)
        if ctx.args.show_diff and change.diff:
            print(change.diff, end="")


def _report_exit(report: SyncReport, *, dry_run: bool = False) -> int:
    if report.conflicts and not dry_run:
        return 4
    return 0


def cmd_pull(ctx: Context) -> int:
    report = ctx.engine.pull(
        ctx.args.paths,
        include_binary=not ctx.args.text_only,
        force=ctx.args.force,
        dry_run=ctx.args.dry_run,
    )
    _print_report(ctx, report)
    return _report_exit(report, dry_run=ctx.args.dry_run)


def cmd_push(ctx: Context) -> int:
    report = ctx.engine.push(
        ctx.args.paths,
        add_new=not ctx.args.no_add_new,
        include_binary=not ctx.args.text_only,
        delete_remote=ctx.args.delete_remote,
        force=ctx.args.force,
        dry_run=ctx.args.dry_run,
    )
    _print_report(ctx, report)
    return _report_exit(report, dry_run=ctx.args.dry_run)


def cmd_sync(ctx: Context) -> int:
    report = ctx.engine.sync(
        ctx.args.paths,
        include_binary=not ctx.args.text_only,
        add_new=not ctx.args.no_add_new,
        force=ctx.args.force,
        dry_run=ctx.args.dry_run,
    )
    _print_report(ctx, report)
    return _report_exit(report, dry_run=ctx.args.dry_run)


def cmd_users(ctx: Context) -> int:
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        users = rt.collaborators(include_self=True)
        data = {
            "collaborators": users,
            "me": {
                "public_id": rt.public_id,
                "user_id": ctx.http.get_project_page().user_id,
            },
        }
        if ctx.json:
            ctx.emit(data)
        else:
            print(f"{len(users)} connected client(s)")
            for user in users:
                print("  " + format_collaborator(user))
    return 0


def cmd_create(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    content = ""
    if ctx.args.content is not None:
        content = ctx.args.content
    elif ctx.args.text_file:
        content = Path(ctx.args.text_file).read_text(encoding="utf-8-sig")
    elif ctx.args.stdin:
        content = sys.stdin.read()
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    if ctx.args.dry_run:
        ctx.emit({"path": path, "dry_run": True, "content_length": len(content)},
                 f"would create {path}")
        return 0
    with ctx.engine.lock(path):
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            tree = rt.require_tree()
            if tree.get(path) is not None:
                raise ConflictError(f"remote path already exists: {path}")
            entity, snapshot = ctx.engine._create_doc(rt, path, content)  # noqa: SLF001
            if ctx.args.mirror:
                ctx.engine.mirror.write_text(path, snapshot.text)
                ctx.engine.state.record(path, entity, sha256_text(snapshot.text), snapshot.version)
                ctx.engine.state.save()
            data = {
                "path": path,
                "id": entity.id,
                "version": snapshot.version,
                "lines": line_count(snapshot.text),
            }
            ctx.emit(data, f"created {path} (id {entity.id}, {line_count(snapshot.text)} lines)")
    return 0


def cmd_mkdir(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    if ctx.args.dry_run:
        ctx.emit({"path": path, "dry_run": True}, f"would create folder {path}")
        return 0
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        tree = rt.require_tree()
        existing = tree.get(path)
        if existing is not None:
            if existing.kind == "folder":
                ctx.emit({"path": path, "id": existing.id, "created": False},
                         f"folder already exists: {path}")
                return 0
            raise ConflictError(f"remote path already exists and is not a folder: {path}")
        # Create the folder chain; the target itself is created by this call.
        ctx.engine._ensure_folders(rt, path + "/__placeholder__")  # noqa: SLF001
        entity = tree.get(path)
        if entity is None:
            raise ProtocolError(f"folder creation did not produce {path}")
        ctx.emit({"path": path, "id": entity.id, "created": True},
                 f"created folder {path} (id {entity.id})")
    return 0


def cmd_rm(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    if not ctx.args.yes and not ctx.args.dry_run:
        raise SyncError("refusing to delete without --yes")
    with ctx.engine.lock(path):
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            tree = rt.require_tree()
            entity = tree.require(path)
            if entity.kind == "folder" and not ctx.args.recursive:
                if tree.children(path):
                    raise SyncError(f"folder is not empty; use --recursive: {path}")
            if ctx.args.dry_run:
                ctx.emit({"path": path, "dry_run": True, "kind": entity.kind},
                         f"would delete {entity.kind} {path}")
                return 0
            ctx.http.delete_entity(entity.kind, entity.id)
            if not ctx.args.keep_local:
                prefix = path + "/"
                for tracked in list(ctx.engine.state.files):
                    if tracked == path or tracked.startswith(prefix):
                        ctx.engine.state.remove(tracked)
                ctx.engine.mirror.delete(path)
                ctx.engine.state.save()
            ctx.emit({"path": path, "deleted": True, "kind": entity.kind},
                     f"deleted {entity.kind} {path}")
    return 0


def cmd_mv(ctx: Context) -> int:
    old_path = normalise_path(ctx.args.old)
    new_path = normalise_path(ctx.args.new)
    if path_parent(old_path) != path_parent(new_path):
        raise SyncError("mv only supports renaming within the same folder")
    if old_path == new_path:
        raise SyncError("source and destination are the same")
    with ctx.engine.lock(old_path):
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            tree = rt.require_tree()
            entity = tree.require(old_path)
            if tree.get(new_path) is not None:
                raise ConflictError(f"destination already exists: {new_path}")
            data = ctx.http.rename_entity(entity.kind, entity.id, path_name(new_path))
            tree.entities.pop(old_path, None)
            entity.path = new_path
            entity.name = path_name(new_path)
            tree.entities[new_path] = entity
            old_state = ctx.engine.state.get(old_path)
            if old_state is not None:
                ctx.engine.state.remove(old_path)
                ctx.engine.state.put(new_path, old_state)
            if ctx.engine.mirror.exists(old_path) and not ctx.args.no_mirror:
                if entity.kind == "doc":
                    content = ctx.engine.mirror.read_text(old_path)
                    ctx.engine.mirror.write_text(new_path, content)
                else:
                    data = ctx.engine.mirror.read_bytes(old_path)
                    ctx.engine.mirror.write_bytes(new_path, data)
                ctx.engine.mirror.delete(old_path)
            ctx.engine.state.save()
            ctx.emit({"old": old_path, "new": new_path, "id": entity.id, "response": data},
                     f"renamed {old_path} -> {new_path}")
    return 0


def cmd_compile(ctx: Context) -> int:
    page = ctx.http.get_project_page()
    root_doc_id = None
    root_path = None
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        tree = rt.require_tree()
        if ctx.args.root:
            entity = tree.require_doc(ctx.args.root)
            root_doc_id = entity.id
            root_path = entity.path
        else:
            root_doc_id = rt.project.get("rootDoc_id")
            if root_doc_id and root_doc_id in tree.by_id:
                root_path = tree.by_id[root_doc_id].path
    started = time.time()
    result = ctx.http.compile(root_doc_id, timeout=getattr(ctx.args, "timeout", None) or 240)
    elapsed = time.time() - started
    status = result.get("status")
    output_files = result.get("outputFiles") or []
    clsi = result.get("clsiServerId")
    pdf_file = None
    for item in output_files:
        if isinstance(item, dict) and item.get("path") == "output.pdf":
            pdf_file = item
            break
    if pdf_file is None:
        for item in output_files:
            if isinstance(item, dict) and str(item.get("path", "")).endswith(".pdf"):
                pdf_file = item
                break
    output_path = None
    if pdf_file and not ctx.args.no_download:
        data = ctx.http.download_output(pdf_file.get("url", ""), clsi)
        if ctx.args.out:
            out = Path(ctx.args.out)
        else:
            # Keep compiled artifacts out of the sync mirror, otherwise the next
            # `push` would upload output.pdf as a new project file.
            out = ctx.config.config_path.parent / "_build" / "output.pdf"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        output_path = str(out.resolve())
    data = {
        "status": status,
        "elapsed_seconds": round(elapsed, 1),
        "root_doc_id": root_doc_id,
        "root_path": root_path,
        "clsi_server_id": clsi,
        "output_files": output_files,
        "pdf": output_path,
        "project": page.project_id,
    }
    if ctx.json:
        ctx.emit(data)
    else:
        print(f"compile status: {status} ({elapsed:.1f}s)")
        if output_path:
            print(f"pdf: {output_path}")
        for item in output_files:
            if isinstance(item, dict):
                print(f"  {item.get('path')}  {item.get('type', '')}")
    return 0 if status == "success" else 1


def _offset_to_line(text: str, offset: int) -> int:
    if offset <= 0:
        return 1
    return text.count("\n", 0, min(offset, len(text))) + 1


def _new_thread_id() -> str:
    """Generate a 24-hex thread id (Mongo ObjectId style)."""
    return f"{int(time.time()):08x}" + secrets.token_hex(8)


def _doc_comment_anchors(
    path: str, doc_id: str, text: str, ranges: Any
) -> list[dict[str, Any]]:
    """Extract comment range anchors from a joined document's ranges."""
    anchors: list[dict[str, Any]] = []
    if not isinstance(ranges, dict):
        return anchors
    for item in ranges.get("comments") or []:
        if not isinstance(item, dict):
            continue
        op = item.get("op") if isinstance(item.get("op"), dict) else {}
        tid = str(op.get("t") or item.get("t") or "")
        if not tid:
            continue
        pos = op.get("p") if isinstance(op.get("p"), int) else item.get("p")
        quote_raw = op.get("c") if isinstance(op.get("c"), str) else ""
        anchors.append(
            {
                "thread_id": tid,
                "doc_id": doc_id,
                "path": path,
                "line": _offset_to_line(text, pos) if isinstance(pos, int) else None,
                "offset": pos,
                "quote": decode_overleaf_text(quote_raw),
            }
        )
    return anchors


def _locate_thread_anchor(
    ctx: Context, thread_id: str, *, path: str | None = None
) -> dict[str, Any] | None:
    """Find the document anchoring a comment thread.

    Returns an anchor dict with ``anchored: True``; orphaned threads fall back
    to the root document with ``anchored: False`` (state routes still accept
    any doc id).  Returns ``None`` if no document can be addressed.
    """
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        tree = rt.require_tree()
        if path is not None:
            docs = [(path, tree.require_doc(path))]
        else:
            docs = [
                (rel, entity)
                for rel, entity in sorted(tree.entities.items())
                if entity.kind == "doc"
            ]
        for rel, entity in docs:
            snap = rt.read_doc(entity.id)
            for anchor in _doc_comment_anchors(rel, entity.id, snap.text, snap.ranges):
                if anchor["thread_id"] == thread_id:
                    return {**anchor, "anchored": True}
        if path is not None or not docs:
            return None
        root_id = str(rt.project.get("rootDoc_id") or "")
        chosen = next(((rel, entity) for rel, entity in docs if entity.id == root_id), docs[0])
        return {
            "thread_id": thread_id,
            "doc_id": chosen[1].id,
            "path": chosen[0],
            "line": None,
            "offset": None,
            "quote": None,
            "anchored": False,
        }


def cmd_comments(ctx: Context) -> int:
    ctx.http.get_project_page()
    raw_threads = ctx.http.get_threads()

    path_filter = normalise_path(ctx.args.path) if ctx.args.path else None
    anchors: dict[str, list[dict[str, Any]]] = {}
    track_changes: list[dict[str, Any]] = []
    if not getattr(ctx.args, "no_anchors", False):
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            tree = rt.require_tree()
            for path, entity in sorted(tree.entities.items()):
                if entity.kind != "doc":
                    continue
                if path_filter and path != path_filter:
                    continue
                snap = rt.read_doc(entity.id)
                for anchor in _doc_comment_anchors(path, entity.id, snap.text, snap.ranges):
                    anchors.setdefault(anchor["thread_id"], []).append(
                        {
                            "path": anchor["path"],
                            "doc_id": anchor["doc_id"],
                            "line": anchor["line"],
                            "offset": anchor["offset"],
                            "quote": anchor["quote"],
                        }
                    )
                ranges = snap.ranges if isinstance(snap.ranges, dict) else {}
                for ch in ranges.get("changes") or []:
                    if not isinstance(ch, dict):
                        continue
                    op = ch.get("op") if isinstance(ch.get("op"), dict) else {}
                    pos = op.get("p") if isinstance(op.get("p"), int) else None
                    line_no = _offset_to_line(snap.text, pos) if isinstance(pos, int) else None
                    track_changes.append({"path": path, "line": line_no, "change": ch})

    thread_list: list[dict[str, Any]] = []
    for tid, tdata in raw_threads.items():
        if not isinstance(tdata, dict):
            continue
        resolved = bool(tdata.get("resolved", False))
        if not getattr(ctx.args, "all", False) and resolved:
            continue
        msgs_out = []
        for m in tdata.get("messages") or []:
            if not isinstance(m, dict):
                continue
            user = m.get("user") if isinstance(m.get("user"), dict) else {}
            author = (
                f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
                or str(user.get("email") or m.get("user_id") or "unknown")
            )
            msgs_out.append(
                {
                    "id": m.get("id"),
                    "author": author,
                    "content": m.get("content", ""),
                    "timestamp": m.get("timestamp"),
                }
            )
        thread_anchors = anchors.get(tid, [])
        if ctx.args.path and not thread_anchors:
            # When filtering by path, keep unanchored threads unless anchors exist elsewhere
            pass
        thread_list.append(
            {
                "thread_id": tid,
                "resolved": resolved,
                "anchors": thread_anchors,
                "messages": msgs_out,
            }
        )

    payload = {
        "project": ctx.config.project_id,
        "count": len(thread_list),
        "threads": thread_list,
        "changes": track_changes,
    }
    if ctx.json:
        ctx.emit(payload)
    else:
        print(f"Review threads: {len(thread_list)}")
        for idx, t in enumerate(thread_list, 1):
            status_str = "resolved" if t["resolved"] else "open"
            loc = ", ".join(
                f"{a['path']}:{a['line']}" if a.get("line") else str(a.get("path"))
                for a in t["anchors"]
            ) or "unanchored"
            print(f"[{idx}] {t['thread_id']} ({status_str}, {loc})")
            for a in t["anchors"]:
                quote = str(a.get("quote") or "").replace("\n", " ").strip()
                if quote:
                    if len(quote) > 80:
                        quote = quote[:77] + "..."
                    print(f"    anchor: \"{quote}\"")
            for m in t["messages"]:
                print(f"    - [{m['author']}] {m['content']}")
        if track_changes:
            print(f"Track changes: {len(track_changes)}")
    return 0


def _discard_thread(ctx: Context, doc_id: str, thread_id: str) -> None:
    """Best-effort removal of a thread whose anchor could not be written."""
    try:
        ctx.http.delete_thread(doc_id, thread_id)
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the real error
        ctx.warn(f"could not remove unanchored thread {thread_id}: {exc}")


def cmd_comment_add(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    content = resolve_text(ctx.args, ctx.args.text, name="comment")
    if not content.strip():
        raise SyncError("comment text must not be empty")
    if has_non_bmp(content):
        ctx.warn("the comment contains non-BMP characters (emoji); the server may mangle them")

    with ctx.engine.lock(path):
        rt = RealtimeClient(ctx.config, ctx.http).connect()
        try:
            tree = rt.require_tree()
            entity = tree.require_doc(path)
            presence = check_presence(ctx, rt, entity)
            if presence["same_user_clients"]:
                ctx.warn(
                    f"{entity.path} is also open in another client of this account; "
                    "the comment may interleave with other edits (use --strict-presence to block)"
                )
            if presence["other_users"] and ctx.args.allow_collaborators:
                ctx.warn(
                    f"{entity.path} is open in another account; proceeding because "
                    "--allow-collaborators was given"
                )
            mirror_before = ctx.engine.mirror.exists(path)
            thread_id = _new_thread_id()
            message_posted = False
            last_conflict: ConflictError | None = None
            for attempt in range(2):
                snapshot = rt.join_doc(entity.id)
                check_local_guard(ctx, path, snapshot.text)
                if ctx.args.expect_version is not None and snapshot.version != ctx.args.expect_version:
                    raise ConflictError(
                        f"{path} is at version {snapshot.version}, expected {ctx.args.expect_version}"
                    )
                if ctx.args.expect_sha is not None and sha256_text(snapshot.text) != ctx.args.expect_sha:
                    raise ConflictError(
                        f"{path} content hash does not match --expect-sha "
                        f"(remote sha256 {sha256_text(snapshot.text)})"
                    )
                anchor = resolve_comment_anchor(
                    snapshot.text,
                    ctx.args.line,
                    quote=ctx.args.quote,
                    occurrence=ctx.args.occurrence,
                )
                if ctx.args.dry_run:
                    ctx.emit(
                        {
                            "path": path,
                            "line": anchor.line,
                            "offset": anchor.offset,
                            "quote": anchor.quote,
                            "message": content,
                            "thread_id": thread_id,
                            "version": snapshot.version,
                            "dry_run": True,
                            "presence": presence,
                        },
                        f"would add a comment on {path}:{anchor.line} (v{snapshot.version}): "
                        f"{anchor.quote!r} -> {content!r}",
                    )
                    return 0
                rt.poll(0.0)
                current = rt._joined.get(entity.id)  # noqa: SLF001 - same package
                if current is not None and current.version != snapshot.version:
                    last_conflict = ConflictError(
                        f"{path} changed while preparing the comment "
                        f"({snapshot.version} -> {current.version}); retrying"
                    )
                    if attempt == 0:
                        continue
                    raise last_conflict
                if not message_posted:
                    ctx.http.post_thread_message(thread_id, content)
                    message_posted = True
                try:
                    rt.apply_op(
                        entity.id,
                        [{"p": anchor.offset, "c": anchor.quote, "t": thread_id}],
                        snapshot.version,
                    )
                except ConflictError as exc:
                    last_conflict = exc
                    if attempt == 0:
                        continue
                    _discard_thread(ctx, entity.id, thread_id)
                    raise
                except Exception:
                    _discard_thread(ctx, entity.id, thread_id)
                    raise
                refreshed = rt.refresh_after_write(entity.id, snapshot.version)
                record_after_edit(
                    ctx,
                    entity,
                    refreshed.text,
                    refreshed.version,
                    mirror_before_existed=mirror_before,
                )
                anchored = any(
                    item["thread_id"] == thread_id
                    for item in _doc_comment_anchors(
                        path, entity.id, refreshed.text, refreshed.ranges
                    )
                )
                result = {
                    "thread_id": thread_id,
                    "path": path,
                    "line": anchor.line,
                    "offset": anchor.offset,
                    "quote": anchor.quote,
                    "message": content,
                    "anchored": anchored,
                    "version_before": snapshot.version,
                    "version_after": refreshed.version,
                    "version_token_stale": refreshed.version == snapshot.version,
                    "presence": presence,
                }
                text = (
                    f"added comment thread {thread_id} on {path}:{anchor.line}\n"
                    f"  quote: {anchor.quote}\n"
                    f"  comment: {content}\n"
                    f"  version: {snapshot.version} -> {refreshed.version}"
                )
                if not anchored:
                    text += (
                        "\n  warning: anchor not visible after refresh; "
                        "run 'olsync comments' to verify"
                    )
                ctx.emit(result, text)
                return 0
            if last_conflict:
                raise last_conflict
            raise ProtocolError("comment creation failed without a result")
        finally:
            rt.close()


def cmd_comment_reply(ctx: Context) -> int:
    thread_id = str(ctx.args.thread_id).strip()
    content = resolve_text(ctx.args, ctx.args.text, name="reply")
    if not content.strip():
        raise SyncError("reply text must not be empty")
    if has_non_bmp(content):
        ctx.warn("the reply contains non-BMP characters (emoji); the server may mangle them")
    ctx.http.get_project_page()
    threads = ctx.http.get_threads()
    if thread_id not in threads:
        raise NotFoundError(f"comment thread {thread_id} not found in this project")
    if ctx.args.dry_run:
        ctx.emit(
            {"thread_id": thread_id, "message": content, "dry_run": True},
            f"would reply to thread {thread_id}: {content!r}",
        )
        return 0
    ctx.http.post_thread_message(thread_id, content)
    entry = ctx.http.get_threads().get(thread_id)
    messages = entry.get("messages") if isinstance(entry, dict) else None
    ctx.emit(
        {
            "thread_id": thread_id,
            "message": content,
            "message_count": len(messages) if isinstance(messages, list) else None,
        },
        f"replied to thread {thread_id} ({len(content)} chars)",
    )
    return 0


def _thread_state_command(ctx: Context, *, resolved: bool) -> int:
    thread_id = str(ctx.args.thread_id).strip()
    ctx.http.get_project_page()
    threads = ctx.http.get_threads()
    entry = threads.get(thread_id)
    if not isinstance(entry, dict):
        raise NotFoundError(f"comment thread {thread_id} not found in this project")
    current = bool(entry.get("resolved"))
    if current == resolved:
        state = "resolved" if resolved else "open"
        ctx.emit(
            {"thread_id": thread_id, "resolved": current, "changed": False},
            f"thread {thread_id} is already {state}; nothing to do",
        )
        return 0
    path = normalise_path(ctx.args.path) if getattr(ctx.args, "path", None) else None
    anchor = _locate_thread_anchor(ctx, thread_id, path=path)
    if anchor is None:
        if path:
            raise NotFoundError(f"thread {thread_id} is not anchored in {path}")
        raise NotFoundError(f"thread {thread_id} has no document to act on")
    action = "resolve" if resolved else "reopen"
    if ctx.args.dry_run:
        ctx.emit(
            {
                "thread_id": thread_id,
                "path": anchor["path"],
                "doc_id": anchor["doc_id"],
                "resolved": resolved,
                "dry_run": True,
            },
            f"would {action} thread {thread_id} (anchored in {anchor['path']})",
        )
        return 0
    ctx.http.set_thread_resolved(anchor["doc_id"], thread_id, resolved)
    after = ctx.http.get_threads().get(thread_id)
    verified = bool(after.get("resolved")) if isinstance(after, dict) else None
    data = {
        "thread_id": thread_id,
        "path": anchor["path"],
        "doc_id": anchor["doc_id"],
        "anchored": anchor["anchored"],
        "resolved": resolved,
        "changed": True,
        "verified": verified == resolved,
    }
    past = "resolved" if resolved else "reopened"
    ctx.emit(data, f"{past} thread {thread_id} (doc {anchor['path']})")
    return 0


def cmd_comment_resolve(ctx: Context) -> int:
    return _thread_state_command(ctx, resolved=True)


def cmd_comment_reopen(ctx: Context) -> int:
    return _thread_state_command(ctx, resolved=False)


def cmd_comment_delete(ctx: Context) -> int:
    thread_id = str(ctx.args.thread_id).strip()
    if not ctx.args.yes and not ctx.args.dry_run:
        raise SyncError("refusing to delete a comment thread without --yes")
    ctx.http.get_project_page()
    threads = ctx.http.get_threads()
    if thread_id not in threads:
        raise NotFoundError(f"comment thread {thread_id} not found in this project")
    path = normalise_path(ctx.args.path) if getattr(ctx.args, "path", None) else None
    anchor = _locate_thread_anchor(ctx, thread_id, path=path)
    if anchor is None:
        if path:
            raise NotFoundError(f"thread {thread_id} is not anchored in {path}")
        raise NotFoundError(f"thread {thread_id} has no document to act on")
    if ctx.args.dry_run:
        ctx.emit(
            {
                "thread_id": thread_id,
                "path": anchor["path"],
                "doc_id": anchor["doc_id"],
                "dry_run": True,
            },
            f"would delete thread {thread_id} (anchored in {anchor['path']})",
        )
        return 0
    ctx.http.delete_thread(anchor["doc_id"], thread_id)
    gone = thread_id not in ctx.http.get_threads()
    ctx.emit(
        {
            "thread_id": thread_id,
            "path": anchor["path"],
            "doc_id": anchor["doc_id"],
            "anchored": anchor["anchored"],
            "deleted": True,
            "verified": gone,
        },
        f"deleted comment thread {thread_id} (doc {anchor['path']})",
    )
    return 0


def cmd_prune(ctx: Context) -> int:
    """Drop state entries whose file is gone both locally and remotely."""
    removed = []
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        tree = rt.require_tree()
        for rel in list(ctx.engine.state.files):
            local = ctx.engine.mirror.exists(rel)
            remote = tree.get(rel) is not None
            if not local and not remote:
                ctx.engine.state.remove(rel)
                removed.append(rel)
        if removed and not ctx.args.dry_run:
            ctx.engine.state.save()
    data = {"removed": removed}
    ctx.emit(data, "\n".join(f"pruned {rel}" for rel in removed) or "nothing to prune")
    return 0


def cmd_download(ctx: Context) -> int:
    path = normalise_path(ctx.args.path)
    with RealtimeClient(ctx.config, ctx.http).connect() as rt:
        entity = rt.require_tree().require(path)
        if entity.kind == "doc":
            snapshot = rt.read_doc(entity.id)
            data = snapshot.text.encode("utf-8")
        else:
            data = ctx.http.download_file(entity.id)
    out = Path(ctx.args.out) if ctx.args.out else Path(path_name(path))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    ctx.emit({"path": path, "out": str(out.resolve()), "bytes": len(data)},
             f"downloaded {path} -> {out} ({len(data)} bytes)")
    return 0


def cmd_upload(ctx: Context) -> int:
    local = Path(ctx.args.local)
    if not local.is_file():
        raise NotFoundError(f"local file not found: {local}")
    remote_path = normalise_path(ctx.args.remote)
    data = local.read_bytes()
    if ctx.args.dry_run:
        ctx.emit({"path": remote_path, "dry_run": True, "bytes": len(data)},
                 f"would upload {local} -> {remote_path}")
        return 0
    with ctx.engine.lock(remote_path):
        with RealtimeClient(ctx.config, ctx.http).connect() as rt:
            tree = rt.require_tree()
            if tree.get(remote_path) is not None:
                raise ConflictError(f"remote path already exists: {remote_path}")
            entity = ctx.engine._create_file(rt, remote_path, data)  # noqa: SLF001
            ctx.engine.state.record(remote_path, entity, sha256_text_bytes(data), None)
            ctx.engine.state.save()
            ctx.emit({"path": remote_path, "id": entity.id, "bytes": len(data)},
                     f"uploaded {local} -> {remote_path} ({len(data)} bytes)")
    return 0


def sha256_text_bytes(data: bytes) -> str:
    # Small helper kept local to avoid importing hashlib twice.
    import hashlib

    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    add_common(common)

    parser = argparse.ArgumentParser(
        prog="olsync",
        description="Edit and synchronise OnlineLaTeX/Overleaf projects.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str, func: Callable[[Context], int]) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, parents=[common])
        p.set_defaults(func=func, command=name)
        return p

    p = add("status", "show login, project, collaborators, and local sync state", cmd_status)
    p.set_defaults(command="status")

    p = add("ls", "list remote files (or use --local for the mirror)", cmd_ls)
    p.add_argument("path", nargs="?", help="folder or file path")
    p.add_argument("--local", action="store_true", help="list the local mirror instead")

    p = add("read", "read a document or a line range", cmd_read)
    p.add_argument("path")
    p.add_argument("--start", type=int, help="first line (1-based)")
    p.add_argument("--end", type=int, help="last line (inclusive)")
    p.add_argument("--plain", action="store_true", help="do not print line numbers")
    p.add_argument("--local", action="store_true", help="read the local mirror (offline)")

    p = add("line", "show one line", cmd_line)
    p.add_argument("path")
    p.add_argument("number", type=int)
    p.add_argument("--local", action="store_true", help="read the local mirror (offline)")

    p = add("history", "list project-history versions, optionally for one file", cmd_history)
    p.add_argument("path", nargs="?", help="only show changes touching this file")
    p.add_argument("--limit", type=int, default=20, help="number of versions to show (default 20)")
    p.add_argument("--all", action="store_true", help="show all versions")

    p = add("show-version", "show a file as it was at a historical version", cmd_show_version)
    p.add_argument("path")
    p.add_argument("version", type=int)
    p.add_argument("--start", type=int, help="first line (1-based)")
    p.add_argument("--end", type=int, help="last line (inclusive)")
    p.add_argument("--plain", action="store_true", help="do not print line numbers")

    p = add("history-diff", "diff one file between two historical versions", cmd_history_diff)
    p.add_argument("path")
    p.add_argument("from_version", type=int, metavar="FROM")
    p.add_argument("to_version", type=int, metavar="TO")
    p.add_argument("--context", type=int, default=3, help="unified diff context lines")

    p = add("history-tree", "list file additions/removals/renames between versions", cmd_history_tree)
    p.add_argument("--from", dest="from_version", type=int, help="start version (default 0)")
    p.add_argument("--to", dest="to_version", type=int, help="end version (default latest)")

    p = add("restore-version", "restore a file's content from a historical version", cmd_restore_version)
    p.add_argument("path")
    p.add_argument("version", type=int)
    p.add_argument("--yes", action="store_true", help="confirm the restore")
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("replace-line", "replace one line (1-based)", cmd_replace_line)
    p.add_argument("path")
    p.add_argument("line", type=int)
    p.add_argument("text", nargs="?")
    text_input_options(p)
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("replace-lines", "replace an inclusive line range", cmd_replace_lines)
    p.add_argument("path")
    p.add_argument("start", type=int)
    p.add_argument("end", type=int)
    p.add_argument("text", nargs="?")
    text_input_options(p)
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("insert-line", "insert text before a line", cmd_insert_lines)
    p.add_argument("path")
    p.add_argument("before", type=int)
    p.add_argument("text", nargs="?")
    text_input_options(p)
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")
    p = add("insert-lines", "insert text before a line", cmd_insert_lines)
    p.add_argument("path")
    p.add_argument("before", type=int)
    p.add_argument("text", nargs="?")
    text_input_options(p)
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("delete-lines", "delete an inclusive line range", cmd_delete_lines)
    p.add_argument("path")
    p.add_argument("start", type=int)
    p.add_argument("end", type=int, nargs="?")
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")
    p = add("delete-line", "delete one line", cmd_delete_lines)
    p.add_argument("path")
    p.add_argument("start", type=int)
    p.add_argument("end", type=int, nargs="?")
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("replace", "replace literal or regex text", cmd_replace)
    p.add_argument("path")
    p.add_argument("--old", help="text to find (or @file)")
    p.add_argument("--new", help="replacement text (or @file)")
    p.add_argument("--old-file")
    p.add_argument("--new-file")
    p.add_argument("--all", action="store_true", help="replace all occurrences")
    p.add_argument("--count", type=int, help="replace at most N occurrences")
    p.add_argument("--regex", action="store_true", help="treat --old as a regular expression")
    p.add_argument("--escape", action="store_true")
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("write", "replace the whole document from a local file or stdin", cmd_write)
    p.add_argument("path")
    p.add_argument("--file")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("append", "append text at the end", cmd_append)
    p.add_argument("path")
    p.add_argument("text", nargs="?")
    text_input_options(p)
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")
    p.add_argument("--show-diff", action="store_true")

    p = add("create", "create a remote document", cmd_create)
    p.add_argument("path")
    p.add_argument("--content")
    p.add_argument("--text-file")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--mirror", action="store_true", help="also write it to the local mirror")

    p = add("mkdir", "create remote folders", cmd_mkdir)
    p.add_argument("path")

    p = add("rm", "delete a remote file or folder", cmd_rm)
    p.add_argument("path")
    p.add_argument("--yes", action="store_true", help="confirm deletion")
    p.add_argument("--recursive", action="store_true")
    p.add_argument("--keep-local", action="store_true", help="keep the mirror copy")

    p = add("comments", "list remote review comments and track changes", cmd_comments)
    p.add_argument("path", nargs="?", help="optional document path filter")
    p.add_argument("--all", action="store_true", help="include resolved comment threads")
    p.add_argument("--no-anchors", action="store_true", help="skip realtime doc anchor lookup")

    p = add("comment-add", "add a review comment anchored to a line or quoted text", cmd_comment_add)
    p.add_argument("path")
    p.add_argument("line", type=int, help="1-based line number")
    p.add_argument("text", nargs="?")
    text_input_options(p)
    p.add_argument("--quote", help="anchor only this exact substring on the line")
    p.add_argument("--occurrence", type=int, help="1-based occurrence of --quote to anchor")
    p.add_argument("--expect-version", type=int)
    p.add_argument("--expect-sha")

    p = add("comment-reply", "reply to an existing review comment thread", cmd_comment_reply)
    p.add_argument("thread_id")
    p.add_argument("text", nargs="?")
    text_input_options(p)

    p = add("comment-resolve", "resolve a review comment thread", cmd_comment_resolve)
    p.add_argument("thread_id")
    p.add_argument("--path", help="document anchoring the thread (skips the lookup)")

    p = add("comment-reopen", "reopen a resolved review comment thread", cmd_comment_reopen)
    p.add_argument("thread_id")
    p.add_argument("--path", help="document anchoring the thread (skips the lookup)")

    p = add("comment-delete", "delete a review comment thread and its messages", cmd_comment_delete)
    p.add_argument("thread_id")
    p.add_argument("--yes", action="store_true", help="confirm deletion")
    p.add_argument("--path", help="document anchoring the thread (skips the lookup)")

    p = add("mv", "rename a remote file in the same folder", cmd_mv)
    p.add_argument("old")
    p.add_argument("new")

    p = add("pull", "download remote documents and files", cmd_pull)
    p.add_argument("paths", nargs="*")
    p.add_argument("--text-only", action="store_true")
    p.add_argument("--show-diff", action="store_true")

    p = add("push", "upload local changes", cmd_push)
    p.add_argument("paths", nargs="*")
    p.add_argument("--no-add-new", action="store_true")
    p.add_argument("--text-only", action="store_true")
    p.add_argument("--delete-remote", action="store_true",
                   help="delete remote files that were deleted locally")
    p.add_argument("--show-diff", action="store_true")

    p = add("sync", "bidirectional sync (safe, conflict-aware)", cmd_sync)
    p.add_argument("paths", nargs="*")
    p.add_argument("--no-add-new", action="store_true")
    p.add_argument("--text-only", action="store_true")
    p.add_argument("--show-diff", action="store_true")

    p = add("diff", "compare the local mirror with remote", cmd_diff)
    p.add_argument("paths", nargs="*")

    p = add("prune", "remove sync-state entries that no longer exist anywhere", cmd_prune)

    p = add("users", "list connected clients/collaborators", cmd_users)

    p = add("compile", "compile the project and download output.pdf", cmd_compile)
    p.add_argument("--root", help="root .tex path (default: project root document)")
    p.add_argument("--out", help="where to save output.pdf")
    p.add_argument("--no-download", action="store_true")

    p = add("download", "download one remote file", cmd_download)
    p.add_argument("path")
    p.add_argument("--out")

    p = add("upload", "upload one local file", cmd_upload)
    p.add_argument("local")
    p.add_argument("remote")

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    for name, default in (
        ("config", None),
        ("project", None),
        ("json", False),
        ("quiet", False),
        ("force", False),
        ("allow_collaborators", False),
        ("strict_presence", False),
        ("no_mirror", False),
        ("dry_run", False),
        ("timeout", None),
    ):
        if not hasattr(args, name):
            setattr(args, name, default)
    ctx: Context | None = None
    try:
        ctx = Context(args)
        return int(args.func(ctx) or 0)
    except (ConfigError, AuthError, NotFoundError, ConflictError, PresenceError,
            ProtocolError, SyncError, RangeError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({
                "ok": False,
                "command": getattr(args, "command", None),
                "error": {
                    "type": getattr(exc, "kind", "error"),
                    "message": str(exc),
                    "exit_code": getattr(exc, "exit_code", 1),
                },
            }, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return int(getattr(exc, "exit_code", 1))
    except ValueError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": {"type": "error", "message": str(exc)}},
                             ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
