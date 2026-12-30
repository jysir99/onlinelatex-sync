"""Text operations compatible with Overleaf/ShareJS documents.

Overleaf stores a document as one string (its lines joined with ``\\n``) and
applies ShareJS text operations to it.  An operation is a list of components
applied left-to-right; each component's ``p`` is an offset into the document
*after* the previous components have been applied.

This module is deliberately dependency-free so it can be unit-tested offline.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from typing import Iterable


class OpError(ValueError):
    """An operation could not be applied to the given text."""


class RangeError(ValueError):
    """A line or character range is out of bounds."""

    exit_code = 3
    kind = "not_found"


# ---------------------------------------------------------------------------
# Overleaf text encoding
# ---------------------------------------------------------------------------

def decode_overleaf_text(value: str) -> str:
    """Decode Overleaf's byte-view strings into real Unicode text.

    The realtime service returns UTF-8 bytes as individual Latin-1 code units
    (one code unit per byte).  Real browser clients do the same conversion.
    ASCII is unaffected.  If the string is not a byte-view of valid UTF-8 it is
    returned unchanged (some endpoints already return real text).
    """
    if not value:
        return value
    try:
        raw = value.encode("latin-1")
    except UnicodeEncodeError:
        return value
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return value


def has_non_bmp(text: str) -> bool:
    """Overleaf's OT cannot represent astral-plane characters reliably."""
    return any(ord(ch) > 0xFFFF for ch in text)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Line semantics (1-based, inclusive -- the same convention as editors/sed)
# ---------------------------------------------------------------------------

def split_lines(text: str) -> list[str]:
    """Split a document into lines, preserving a trailing empty line.

    ``"a\\nb\\n"`` -> ``["a", "b", ""]``.  The final empty element is the
    editable empty line at end-of-file, exactly like an editor's last line.
    """
    return text.split("\n")


def line_count(text: str) -> int:
    return len(split_lines(text))


def _check_range(start: int, end: int, total: int) -> None:
    if start < 1:
        raise RangeError(f"line numbers are 1-based (got {start})")
    if end < start:
        raise RangeError(f"end line {end} is before start line {start}")
    if end > total:
        raise RangeError(f"line range {start}-{end} is outside the document ({total} lines)")


def get_line(text: str, number: int) -> str:
    lines = split_lines(text)
    if number < 1 or number > len(lines):
        raise RangeError(f"line {number} is outside the document (1-{len(lines)})")
    return lines[number - 1]


def get_lines(text: str, start: int, end: int) -> list[str]:
    lines = split_lines(text)
    _check_range(start, end, len(lines))
    return lines[start - 1:end]


def replace_lines(text: str, start: int, end: int, new_text: str) -> str:
    """Replace lines ``start``..``end`` (inclusive) with ``new_text``.

    The replacement is split on newlines, so a multi-line replacement can
    change the number of lines.
    """
    lines = split_lines(text)
    _check_range(start, end, len(lines))
    replacement = new_text.split("\n")
    return "\n".join(lines[:start - 1] + replacement + lines[end:])


def insert_lines(text: str, before: int, new_text: str) -> str:
    """Insert ``new_text`` before line ``before``.

    ``before == line_count + 1`` appends after the last line.
    """
    lines = split_lines(text)
    if before < 1 or before > len(lines) + 1:
        raise RangeError(
            f"insert position {before} is outside 1-{len(lines) + 1}"
        )
    replacement = new_text.split("\n")
    return "\n".join(lines[:before - 1] + replacement + lines[before - 1:])


def delete_lines(text: str, start: int, end: int) -> str:
    lines = split_lines(text)
    _check_range(start, end, len(lines))
    return "\n".join(lines[:start - 1] + lines[end:])


def append_text(text: str, new_text: str) -> str:
    """Append text after the last content line, preserving a final newline."""
    if not text:
        return new_text
    if text.endswith("\n"):
        return text + new_text
    return text + "\n" + new_text


@dataclass(frozen=True)
class CommentAnchor:
    """Where a review comment attaches: a line plus the exact quoted text."""

    line: int
    offset: int
    quote: str


def resolve_comment_anchor(
    text: str,
    line: int,
    *,
    quote: str | None = None,
    occurrence: int | None = None,
) -> CommentAnchor:
    """Resolve a 1-based line (and optional substring) to a comment anchor.

    Without ``quote`` the whole line (excluding the newline) is anchored; with
    ``quote`` the first (or ``occurrence``-th, 1-based) literal occurrence on
    that line is anchored.  Offsets are codepoint offsets into ``text``.
    """
    lines = split_lines(text)
    _check_range(line, line, len(lines))
    line_text = lines[line - 1]
    line_start = sum(len(item) + 1 for item in lines[: line - 1])
    if quote is None:
        if not line_text:
            raise RangeError(
                f"line {line} is empty; pass --quote to anchor text on a non-empty line"
            )
        return CommentAnchor(line=line, offset=line_start, quote=line_text)
    if quote == "":
        raise RangeError("--quote must not be empty")
    if occurrence is not None and occurrence < 1:
        raise RangeError("occurrence must be 1 or greater")
    positions: list[int] = []
    start = line_text.find(quote)
    while start != -1:
        positions.append(start)
        start = line_text.find(quote, start + 1)
    if not positions:
        raise RangeError(f"quote not found on line {line}: {quote!r}")
    if occurrence is None:
        if len(positions) > 1:
            raise RangeError(
                f"quote occurs {len(positions)} times on line {line}; "
                "pass --occurrence to choose one"
            )
        chosen = positions[0]
    else:
        if occurrence > len(positions):
            raise RangeError(
                f"occurrence {occurrence} requested, but the quote occurs "
                f"{len(positions)} time(s) on line {line}"
            )
        chosen = positions[occurrence - 1]
    return CommentAnchor(line=line, offset=line_start + chosen, quote=quote)


def replace_text(
    text: str,
    old: str,
    new: str,
    *,
    count: int = 0,
    regex: bool = False,
) -> tuple[str, int]:
    """Replace literal or regular-expression occurrences.

    ``count=0`` replaces all occurrences.  Returns ``(new_text, replacements)``.
    """
    if not old:
        raise ValueError("the search text must not be empty")
    if regex:
        pattern = re.compile(old, re.MULTILINE)
        result, n = pattern.subn(new, text, count=count)
        return result, n
    if count <= 0:
        return text.replace(old, new), text.count(old)
    n = text.count(old)
    if n == 0:
        return text, 0
    return text.replace(old, new, count), min(count, n)


# ---------------------------------------------------------------------------
# ShareJS operations
# ---------------------------------------------------------------------------

def replace_op(old: str, new: str, *, max_diff_chars: int = 600_000) -> list[dict]:
    """Build a ShareJS text operation that turns ``old`` into ``new``.

    Produces a compact diff for normal document sizes.  For very large inputs
    it falls back to a single delete-all + insert-all pair (still correct, but
    it transforms poorly against concurrent remote edits).
    """
    if old == new:
        return []

    total = len(old) + len(new)
    if total > max_diff_chars:
        return _whole_document_op(old, new)

    # Trim the common prefix and suffix first.  This keeps the diff small for
    # the common case of editing one line in a large file.
    start = 0
    max_prefix = min(len(old), len(new))
    while start < max_prefix and old[start] == new[start]:
        start += 1
    end_old = len(old)
    end_new = len(new)
    while (
        end_old > start
        and end_new > start
        and old[end_old - 1] == new[end_new - 1]
    ):
        end_old -= 1
        end_new -= 1

    old_mid = old[start:end_old]
    new_mid = new[start:end_new]
    if not old_mid:
        return [{"p": start, "i": new_mid}]
    if not new_mid:
        return [{"p": start, "d": old_mid}]

    matcher = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False)
    op: list[dict] = []
    pos = start
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            pos += i2 - i1
        elif tag == "delete":
            op.append({"p": pos, "d": old_mid[i1:i2]})
        elif tag == "insert":
            op.append({"p": pos, "i": new_mid[j1:j2]})
            pos += j2 - j1
        elif tag == "replace":
            op.append({"p": pos, "d": old_mid[i1:i2]})
            op.append({"p": pos, "i": new_mid[j1:j2]})
            pos += j2 - j1
        else:  # pragma: no cover - difflib only emits the four tags above
            raise OpError(f"unexpected diff tag {tag!r}")
    return op


def _whole_document_op(old: str, new: str) -> list[dict]:
    op: list[dict] = []
    if old:
        op.append({"p": 0, "d": old})
    if new:
        op.append({"p": 0, "i": new})
    return op


def apply_text_op(text: str, op: Iterable[dict]) -> str:
    """Apply a ShareJS text operation locally.

    Used to follow remote ``otUpdateApplied`` events and to verify operations
    before sending them.  Raises :class:`OpError` if a delete does not match.
    """
    for component in op:
        p = component.get("p")
        if not isinstance(p, int) or p < 0 or p > len(text):
            raise OpError(f"invalid operation position: {component!r}")
        # ShareJS components apply the deletion before the insertion.
        if "d" in component:
            value = decode_overleaf_text(component["d"])
            if text[p:p + len(value)] != value:
                raise OpError(
                    "delete does not match the current text "
                    f"(position {p}, expected {value!r})"
                )
            text = text[:p] + text[p + len(value):]
        if "i" in component:
            value = component["i"]
            text = text[:p] + value + text[p:]
    return text


def op_is_empty(op: Iterable[dict]) -> bool:
    return not any(component.get("i") or component.get("d") for component in op)


# ---------------------------------------------------------------------------
# Diffs for previews / conflict reports
# ---------------------------------------------------------------------------

def unified_diff(
    old: str,
    new: str,
    *,
    path: str = "document",
    context: int = 3,
    max_lines: int = 400,
) -> str:
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=context,
        )
    )
    if len(diff) > max_lines:
        diff = diff[:max_lines] + [f"... diff truncated ({len(diff) - max_lines} more lines)\n"]
    return "".join(diff)


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_end: int
    new_lines: list[str]


def describe_line_change(old: str, new: str, start: int, end: int) -> str:
    old_lines = get_lines(old, start, end)
    new_lines = new.split("\n")
    return (
        f"lines {start}-{end} ({len(old_lines)} line(s)) -> "
        f"{len(new_lines)} line(s)"
    )
