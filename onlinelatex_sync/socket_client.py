"""Minimal Socket.IO 0.9 client for OnlineLaTeX's realtime service.

The service speaks the pre-Engine.IO Socket.IO protocol (``0.9.17``): a
handshake over HTTP, then WebSocket frames formatted as
``type:id:endpoint:data``.  Documents are opened with ``joinDoc`` and edited
with ShareJS operations via ``applyOtUpdate``.

The implementation intentionally keeps the browser's session and load-balancer
cookies, does not send a manual ``1::`` connect packet (the server sends it),
and retries ``joinDoc`` on the transient ``joinLeaveEpoch mismatch`` response.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

import requests
import websocket

from .config import Config
from .errors import (
    AuthError,
    ConflictError,
    NetworkError,
    NotFoundError,
    ProtocolError,
    SyncError,
)
from .model import Entity, ProjectTree
from .ops import apply_text_op, decode_overleaf_text

DEBUG = os.environ.get("ONLINELATEX_DEBUG", "").strip().lower() in {"1", "true", "yes"}


def _debug(*parts: Any) -> None:
    if DEBUG:
        print("[olsync]", *parts, file=sys.stderr)


@dataclass
class DocSnapshot:
    doc_id: str
    text: str
    version: int
    ranges: dict = field(default_factory=dict)
    joined: bool = True


class _XhrPollingTransport:
    """Minimal Socket.IO 0.9 ``xhr-polling`` transport with a WebSocket-like API.

    Used automatically when WebSocket upgrades are blocked (e.g. by an HTTP
    proxy returning 403) and the server advertises ``xhr-polling``.
    """

    def __init__(self, http: Any, project_id: str, sid: str, *, timeout: float = 30):
        self.http = http
        self.project_id = project_id
        self.sid = sid
        self.path = f"/socket.io/1/xhr-polling/{sid}"
        self._timeout: float = timeout
        self._closed = False

    def _params(self) -> dict[str, str]:
        return {
            "projectId": self.project_id,
            "esh": "1",
            "ssp": "1",
            "t": str(int(time.time() * 1000)),
        }

    def gettimeout(self) -> float:
        return self._timeout

    def settimeout(self, timeout: float | None) -> None:
        if timeout is not None:
            self._timeout = float(timeout)

    def send(self, packet: str) -> None:
        if self._closed:
            raise NetworkError("xhr-polling transport is closed")
        resp = self.http.request(
            "POST",
            self.path,
            params=self._params(),
            data=packet.encode("utf-8"),
            headers={"Content-Type": "text/plain;charset=UTF-8"},
            timeout=max(self._timeout, 15.0),
        )
        if resp.status_code != 200:
            raise NetworkError(
                f"xhr-polling send failed: HTTP {resp.status_code}: {resp.text[:200]}"
            )

    def recv(self) -> str:
        if self._closed:
            raise NetworkError("xhr-polling transport is closed")
        # Non-blocking poll (e.g. RealtimeClient.poll(0.0)): avoid issuing a
        # round-trip HTTP request with a 1 ms timeout.
        if self._timeout <= 0.05:
            raise websocket.WebSocketTimeoutException("xhr-polling non-blocking poll")
        try:
            resp = self.http.request(
                "GET",
                self.path,
                params=self._params(),
                timeout=self._timeout,
            )
        except NetworkError as exc:
            if isinstance(exc.__cause__, requests.Timeout):
                raise websocket.WebSocketTimeoutException(str(exc)) from exc
            raise
        if resp.status_code != 200:
            raise NetworkError(
                f"xhr-polling receive failed: HTTP {resp.status_code}: {resp.text[:200]}"
            )
        return resp.text

    def close(self) -> None:
        self._closed = True


class RealtimeClient:
    def __init__(self, config: Config, http: Any, *, timeout: float = 30):
        self.config = config
        self.http = http
        self.timeout = timeout
        self.ws: Any = None
        self.transport: str = ""
        self.sid: str | None = None
        self.project: dict = {}
        self.tree: ProjectTree | None = None
        self.permissions: str = ""
        self.public_id: str = ""
        self.protocol_version: int | None = None
        self.user_id: str = ""
        self._next_ack = 1
        self._acks: dict[str, Any] = {}
        self._events: deque[dict] = deque()
        self._joined: dict[str, DocSnapshot] = {}
        self._ot_errors: dict[str, str] = {}
        self._closed = False

    # ------------------------------------------------------------------
    # Connection setup
    # ------------------------------------------------------------------
    def connect(self) -> "RealtimeClient":
        page = self.http.get_project_page()
        self.user_id = page.user_id
        params = {
            "projectId": self.config.project_id,
            "esh": "1",
            "ssp": "1",
            "t": str(int(time.time() * 1000)),
        }
        handshake = self.http.request(
            "GET", "/socket.io/1/", params=params, timeout=min(self.timeout, 30)
        )
        if handshake.status_code != 200:
            raise NetworkError(
                f"realtime handshake failed: HTTP {handshake.status_code}: "
                f"{handshake.text[:200]}"
            )
        body = handshake.text.strip()
        match = re.match(r"^([^:]+):(\d+):(\d+):(.+)$", body)
        if not match:
            raise AuthError(
                "realtime handshake was rejected (is the session cookie valid?). "
                f"Response: {body[:200]!r}"
            )
        self.sid = match.group(1)
        heartbeat = int(match.group(2))
        transports = [t.strip() for t in match.group(4).split(",") if t.strip()]
        _debug("handshake sid", self.sid, "heartbeat", heartbeat, "transports", transports)

        preferred = os.environ.get("ONLINELATEX_TRANSPORT", "auto").strip().lower()
        use_xhr = preferred == "xhr-polling"

        if not use_xhr:
            parsed = urlparse(self.config.base_url)
            scheme = "wss" if parsed.scheme == "https" else "ws"
            ws_path = f"/socket.io/1/websocket/{self.sid}"
            query = urlencode({
                "projectId": self.config.project_id,
                "esh": "1",
                "ssp": "1",
            })
            ws_url = urlunparse((scheme, parsed.netloc, ws_path, "", query, ""))
            headers = [
                f"Cookie: {self.http.cookie_header}",
                f"User-Agent: {self.config.user_agent}",
                f"Origin: {self.config.base_url}",
            ]
            _debug("connecting websocket", ws_url)
            sslopt = {"cert_reqs": ssl.CERT_NONE} if not parsed.scheme == "https" else None
            try:
                self.ws = websocket.create_connection(
                    ws_url,
                    header=headers,
                    timeout=min(self.timeout, 30),
                    sslopt=sslopt,
                )
                self.transport = "websocket"
            except Exception as exc:
                if preferred == "websocket" or "xhr-polling" not in transports:
                    raise NetworkError(f"websocket connection failed: {exc}") from exc
                _debug("websocket failed, falling back to xhr-polling:", exc)
                use_xhr = True

        if use_xhr:
            if "xhr-polling" not in transports:
                raise NetworkError(
                    f"xhr-polling transport not supported by server (advertised: {transports})"
                )
            _debug("connecting xhr-polling", self.sid)
            self.ws = _XhrPollingTransport(
                self.http, self.config.project_id, self.sid, timeout=self.timeout
            )
            self.transport = "xhr-polling"

        self.ws.settimeout(self.timeout)

        event = self.wait_event("joinProjectResponse", timeout=self.timeout)
        if event is None:
            raise ProtocolError("realtime server did not send joinProjectResponse")
        payload = event["args"][0]
        self.project = payload.get("project") or {}
        self.permissions = str(payload.get("permissionsLevel") or "")
        self.public_id = str(payload.get("publicId") or "")
        self.protocol_version = payload.get("protocolVersion")
        if not self.project:
            raise ProtocolError("joinProjectResponse did not contain a project")
        self.tree = ProjectTree.from_project(self.project)
        _debug(
            "joined project", self.project.get("name"), self.permissions, self.public_id
        )
        return self

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for doc_id in list(self._joined):
            try:
                self.leave_doc(doc_id, timeout=2)
            except Exception:
                pass
        if self.ws is not None:
            try:
                self._send("0::")
            except Exception:
                pass
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def __enter__(self) -> "RealtimeClient":
        if self.ws is None:
            self.connect()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Packet plumbing
    # ------------------------------------------------------------------
    def _send(self, packet: str) -> None:
        if self.ws is None:
            raise NetworkError("websocket is not connected")
        _debug(">>", packet[:300])
        try:
            self.ws.send(packet)
        except Exception as exc:
            raise NetworkError(f"websocket send failed: {exc}") from exc

    def _send_event(self, name: str, args: list, ack: bool = True) -> str | None:
        payload = json.dumps(
            {"name": name, "args": args}, separators=(",", ":"), ensure_ascii=False
        )
        if ack:
            ack_id = str(self._next_ack)
            self._next_ack += 1
            self._send(f"5:{ack_id}+::" + payload)
            return ack_id
        self._send("5:::" + payload)
        return None

    def emit_ack(self, name: str, args: list, timeout: float = 30) -> Any:
        ack_id = self._send_event(name, args, ack=True)
        assert ack_id is not None
        return self.wait_ack(ack_id, timeout=timeout)

    def wait_ack(self, ack_id: str, timeout: float = 30) -> Any:
        deadline = time.monotonic() + timeout
        while ack_id not in self._acks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError(f"timed out waiting for server acknowledgement ({ack_id})")
            self._pump(remaining)
        return self._acks.pop(ack_id)

    def wait_event(self, name: str, timeout: float = 30) -> dict | None:
        deadline = time.monotonic() + timeout
        while True:
            for event in list(self._events):
                if event.get("name") == name:
                    self._events.remove(event)
                    return event
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._pump(remaining)

    def poll(self, timeout: float = 0.0) -> int:
        """Process pending frames, at most for ``timeout`` seconds."""
        processed = 0
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            if self._pump(remaining, raise_on_timeout=False):
                processed += 1
            else:
                break
            if timeout <= 0:
                break
        return processed

    def _pump(self, timeout: float, *, raise_on_timeout: bool = True) -> bool:
        if self.ws is None:
            raise NetworkError("websocket is not connected")
        old_timeout = self.ws.gettimeout()
        try:
            self.ws.settimeout(max(0.001, timeout))
            message = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            if raise_on_timeout:
                raise NetworkError("timed out waiting for a realtime message")
            return False
        except Exception as exc:
            raise NetworkError(f"websocket receive failed: {exc}") from exc
        finally:
            try:
                self.ws.settimeout(old_timeout)
            except Exception:
                pass
        if message is None or message == "":
            return True
        if isinstance(message, bytes):
            message = message.decode("utf-8", errors="replace")
        _debug("<<", message[:400])
        for frame in self._split_frames(message):
            self._handle_frame(frame)
        return True

    @staticmethod
    def _split_frames(message: str) -> list[str]:
        frames: list[str] = []
        while message.startswith("\ufffd"):
            second = message.find("\ufffd", 1)
            if second < 0:
                break
            try:
                length = int(message[1:second])
            except ValueError:
                break
            start = second + 1
            frames.append(message[start:start + length])
            message = message[start + length:]
        if message:
            frames.append(message)
        return frames

    def _handle_frame(self, packet: str) -> None:
        parts = packet.split(":", 3)
        packet_type = parts[0]
        if packet_type == "0":
            raise NetworkError("realtime server closed the connection")
        if packet_type == "1":
            return
        if packet_type == "2":
            self._send("2::")
            return
        if packet_type == "7":
            reason = parts[3] if len(parts) > 3 else ""
            raise ProtocolError(f"realtime server error: {reason}")
        if packet_type == "5":
            self._handle_event(packet)
            return
        if packet_type == "6":
            self._handle_ack(parts)
            return
        if packet_type == "8":
            return

    def _handle_ack(self, parts: list[str]) -> None:
        data = parts[3] if len(parts) > 3 else ""
        ack_id, sep, payload = data.partition("+")
        if not ack_id:
            return
        value: Any = None
        if sep and payload:
            try:
                value = json.loads(payload)
            except json.JSONDecodeError:
                value = payload
        self._acks[ack_id] = value

    def _handle_event(self, packet: str) -> None:
        parts = packet.split(":", 3)
        event_id = parts[1] if len(parts) > 1 else ""
        data = parts[3] if len(parts) > 3 else ""
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            _debug("bad event json", data[:200])
            return
        name = event.get("name") or ""
        args = event.get("args") or []
        if name == "serverPing":
            self._send_event("clientPong", args, ack=False)
            return
        if name == "connectionRejected":
            info = args[0] if args else {}
            code = info.get("code") if isinstance(info, dict) else None
            message = info.get("message") if isinstance(info, dict) else str(info)
            if code in {"ProjectNotFound", "NotFound"}:
                raise NotFoundError(f"project not found: {message}")
            raise AuthError(f"realtime connection rejected: {message or code}")
        if name == "joinProjectResponse" and args:
            payload = args[0]
            if not self.project:
                self.project = payload.get("project") or {}
                self.permissions = str(payload.get("permissionsLevel") or "")
                self.public_id = str(payload.get("publicId") or "")
                self.protocol_version = payload.get("protocolVersion")
                if self.project:
                    self.tree = ProjectTree.from_project(self.project)
        if name == "otUpdateApplied" and args:
            self._track_remote_update(args[0])
        if name == "otUpdateError" and args:
            message = args[0] if isinstance(args[0], str) else str(args[0])
            info = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            doc_id = info.get("doc_id") or info.get("doc")
            if doc_id:
                self._ot_errors[str(doc_id)] = message
        if event_id.endswith("+") and event_id[:-1]:
            # Server-side event that expects an acknowledgement.
            self._send("6:::" + event_id[:-1] + "+[]")
        self._events.append(event)

    def _track_remote_update(self, update: dict) -> None:
        doc_id = update.get("doc") or update.get("doc_id")
        if not doc_id or doc_id not in self._joined:
            return
        snapshot = self._joined[doc_id]
        base_version = update.get("v")
        op = update.get("op")
        if op:
            try:
                snapshot.text = apply_text_op(snapshot.text, op)
            except Exception as exc:
                _debug("could not apply remote op", exc)
                return
            if isinstance(base_version, int):
                snapshot.version = base_version + 1
        elif isinstance(base_version, int):
            # Our own update was applied; the next version is one higher.
            snapshot.version = max(snapshot.version, base_version + 1)

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------
    def _decode_lines(self, lines: list[str]) -> str:
        return "\n".join(decode_overleaf_text(line) for line in lines)

    def join_doc(self, doc_id: str, *, retries: int = 6) -> DocSnapshot:
        delays = [0.4, 0.8, 1.2, 2.0, 3.0, 4.0]
        last_error: Exception | None = None
        for attempt in range(retries):
            result = self.emit_ack(
                "joinDoc", [doc_id, {"encodeRanges": True}], timeout=self.timeout
            )
            if isinstance(result, list) and result:
                first = result[0]
                if isinstance(first, dict) and "message" in first:
                    message = str(first.get("message"))
                    last_error = ProtocolError(f"joinDoc failed: {message}")
                    if "joinLeaveEpoch" in message and attempt < retries - 1:
                        time.sleep(delays[min(attempt, len(delays) - 1)])
                        continue
                    if "not authorized" in message.lower():
                        raise AuthError(f"not authorised to read this document: {message}")
                    if "not found" in message.lower():
                        raise NotFoundError(f"document not found: {doc_id}")
                    raise last_error
                if len(result) >= 3 and isinstance(result[1], list):
                    text = self._decode_lines(result[1])
                    version = int(result[2] or 0)
                    snapshot = DocSnapshot(
                        doc_id=doc_id,
                        text=text,
                        version=version,
                        ranges=result[4] if len(result) > 4 and isinstance(result[4], dict) else {},
                    )
                    self._joined[doc_id] = snapshot
                    _debug("joined doc", doc_id, "version", version, "chars", len(text))
                    return snapshot
            last_error = ProtocolError(f"unexpected joinDoc response: {result!r}")
            time.sleep(delays[min(attempt, len(delays) - 1)])
        raise last_error or ProtocolError(f"could not join document {doc_id}")

    def leave_doc(self, doc_id: str, *, timeout: float = 5) -> None:
        if doc_id not in self._joined:
            return
        try:
            self.emit_ack("leaveDoc", [doc_id], timeout=timeout)
        finally:
            self._joined.pop(doc_id, None)

    def refresh_doc(self, doc_id: str) -> DocSnapshot:
        return self.join_doc(doc_id)

    def refresh_after_write(
        self, doc_id: str, base_version: int, *, timeout: float = 1.2
    ) -> DocSnapshot:
        """Read a document after an update, waiting for the version to settle.

        The realtime service can acknowledge a write before its document cache
        exposes the new version.  Joining again after a short delay avoids
        storing a one-behind version in the local sync state.
        """
        snapshot = self.join_doc(doc_id)
        deadline = time.monotonic() + timeout
        while snapshot.version <= base_version and time.monotonic() < deadline:
            time.sleep(0.2)
            snapshot = self.join_doc(doc_id)
        return snapshot

    def read_doc(self, doc_id: str, *, leave: bool = True) -> DocSnapshot:
        snapshot = self.join_doc(doc_id)
        text, version = snapshot.text, snapshot.version
        if leave:
            self.leave_doc(doc_id)
        return DocSnapshot(
            doc_id=doc_id,
            text=text,
            version=version,
            ranges=snapshot.ranges,
            joined=not leave,
        )

    def _check_ot_error(self, doc_id: str) -> None:
        message = self._ot_errors.pop(doc_id, None)
        if message:
            if "version" in message.lower() or "out of date" in message.lower():
                raise ConflictError(f"document changed while editing: {message}")
            raise ProtocolError(f"server rejected the update: {message}")

    def apply_op(self, doc_id: str, op: list[dict], version: int) -> dict:
        if self.permissions == "readOnly":
            raise AuthError("this project is read-only for the current account")
        if not op:
            return {"ok": True, "version": version, "applied": None, "noop": True}
        snapshot = self._joined.get(doc_id)
        if snapshot is not None and snapshot.version != version:
            raise ConflictError(
                f"document version changed ({version} -> {snapshot.version}); re-read and retry"
            )
        # Process anything already queued so a concurrent edit is noticed before
        # we submit our operation.
        self.poll(0.0)
        snapshot = self._joined.get(doc_id)
        if snapshot is not None and snapshot.version != version:
            raise ConflictError(
                f"document changed while preparing the edit "
                f"({version} -> {snapshot.version}); re-read and retry"
            )
        ack_id = self._send_event(
            "applyOtUpdate",
            [doc_id, {"doc": doc_id, "op": op, "v": version}],
            ack=True,
        )
        assert ack_id is not None
        deadline = time.monotonic() + self.timeout
        applied: dict | None = None
        while time.monotonic() < deadline:
            if ack_id in self._acks:
                ack_value = self._acks.pop(ack_id)
                if isinstance(ack_value, list) and ack_value and isinstance(ack_value[0], dict):
                    message = str(ack_value[0].get("message") or ack_value[0])
                    raise ProtocolError(f"server rejected the update: {message}")
                self._check_ot_error(doc_id)
                return {
                    "ok": True,
                    "version": version + 1,
                    "applied": applied,
                }
            for event in list(self._events):
                if event.get("name") == "otUpdateApplied" and event.get("args"):
                    info = event["args"][0]
                    if (info.get("doc") or info.get("doc_id")) == doc_id:
                        self._events.remove(event)
                        applied = info
                elif event.get("name") == "otUpdateError" and event.get("args"):
                    self._check_ot_error(doc_id)
            self._pump(max(0.01, deadline - time.monotonic()))
        raise NetworkError("timed out waiting for the update to be applied")

    # ------------------------------------------------------------------
    # Presence / collaborators
    # ------------------------------------------------------------------
    def get_connected_users(self) -> list[dict]:
        result = self.emit_ack("clientTracking.getConnectedUsers", [], timeout=self.timeout)
        if isinstance(result, list) and len(result) >= 2 and isinstance(result[1], list):
            return [u for u in result[1] if isinstance(u, dict)]
        if isinstance(result, list) and all(isinstance(u, dict) for u in result):
            return result
        return []

    def update_position(self, doc_id: str, row: int = 0, column: int = 0) -> None:
        try:
            self._send_event(
                "clientTracking.updatePosition",
                [{"row": row, "column": column, "doc_id": doc_id}],
                ack=False,
            )
        except SyncError:
            pass

    def collaborators(self, *, include_self: bool = False) -> list[dict]:
        users = self.get_connected_users()
        tree = self.tree
        result = []
        for user in users:
            client_id = str(user.get("client_id") or "")
            is_self = client_id == self.public_id
            if is_self and not include_self:
                continue
            cursor = user.get("cursorData") or {}
            doc_id = cursor.get("doc_id")
            item = {
                "client_id": client_id,
                "user_id": user.get("user_id"),
                "name": " ".join(
                    str(x) for x in (user.get("first_name"), user.get("last_name")) if x
                ).strip(),
                "email": user.get("email"),
                "connected": bool(user.get("connected", True)),
                "age": user.get("client_age"),
                "doc_id": doc_id,
                "path": None,
                "row": cursor.get("row"),
                "column": cursor.get("column"),
                "is_self": is_self,
            }
            if doc_id and tree is not None:
                entity = tree.by_id.get(str(doc_id))
                item["path"] = entity.path if entity else None
            result.append(item)
        result.sort(key=lambda u: (u["is_self"], u["name"] or u["email"] or ""))
        return result

    @staticmethod
    def active_on_doc(users: list[dict], doc_id: str, *, max_age: float = 30 * 60) -> list[dict]:
        active = []
        for user in users:
            if str(user.get("doc_id") or "") != str(doc_id):
                continue
            age = user.get("age")
            if isinstance(age, (int, float)) and age > max_age:
                continue
            active.append(user)
        return active

    # ------------------------------------------------------------------
    # Tree helpers
    # ------------------------------------------------------------------
    def require_tree(self) -> ProjectTree:
        if self.tree is None:
            raise ProtocolError("project tree is not loaded")
        return self.tree

    def find_doc(self, path: str) -> Entity:
        return self.require_tree().require_doc(path)

    def refresh_tree(self) -> ProjectTree:
        """Fetch a fresh project tree (used after HTTP tree mutations)."""
        # The realtime service sends ``reciveNewDoc`` / ``removeEntity`` events;
        # a simple rejoin is the most reliable way to get the full tree.
        self.close()
        self._closed = False
        self._acks.clear()
        self._events.clear()
        self._joined.clear()
        return self.connect().require_tree()

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def status(self) -> dict:
        return {
            "project_id": self.config.project_id,
            "project_name": self.project.get("name"),
            "owner": (self.project.get("owner") or {}).get("email"),
            "permissions": self.permissions,
            "public_id": self.public_id,
            "protocol_version": self.protocol_version,
            "root_doc_id": self.project.get("rootDoc_id"),
            "tree": self.require_tree().to_listing(),
            "collaborators": self.collaborators(include_self=True),
        }
