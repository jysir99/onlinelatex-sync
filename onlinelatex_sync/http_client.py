"""HTTP side of OnlineLaTeX: session, project page, CSRF, tree mutations."""

from __future__ import annotations

import html
import json
import mimetypes
import re
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import Any

import requests

from .config import Config
from .errors import (
    AuthError,
    ConflictError,
    NetworkError,
    NotFoundError,
    ProtocolError,
    SyncError,
)


@dataclass
class ProjectPage:
    project_id: str
    project_name: str
    user_id: str
    user_email: str
    first_name: str
    last_name: str
    csrf_token: str
    anonymous: bool
    raw_meta: dict[str, str]


class HttpApi:
    """A small requests wrapper that keeps the browser's cookie header intact.

    ``requests``' cookie jar may re-encode values such as ``s%3A...``; using an
    explicit ``Cookie`` header preserves the exact session value from the
    browser.  Cookies set by the server (notably the load-balancer affinity
    cookie) are merged back after every response.
    """

    def __init__(self, config: Config):
        self.config = config
        self.base_url = config.base_url
        self.cookies = dict(config.cookies)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": config.user_agent,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        self._csrf: str | None = None
        self._page: ProjectPage | None = None

    # -- cookies ---------------------------------------------------------
    def _update_cookies(self, response: requests.Response) -> None:
        headers: list[str] = []
        try:
            headers = response.raw.headers.getlist("Set-Cookie")  # type: ignore[attr-defined]
        except Exception:
            single = response.headers.get("Set-Cookie")
            if single:
                headers = [single]
        for header in headers:
            jar = SimpleCookie()
            try:
                jar.load(header)
            except Exception:
                continue
            for name, morsel in jar.items():
                if morsel.value:
                    self.cookies[name] = morsel.value

    @property
    def cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    # -- low-level request ----------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: Any = None,
        files: Any = None,
        params: dict | None = None,
        headers: dict | None = None,
        csrf: bool = False,
        timeout: float | None = None,
        allow_redirects: bool = True,
    ) -> requests.Response:
        url = path if path.startswith("http") else self.base_url + path
        request_headers = {
            "Cookie": self.cookie_header,
            "Referer": f"{self.base_url}/project/{self.config.project_id}",
        }
        if headers:
            request_headers.update(headers)
        if csrf:
            if not self._csrf:
                self.get_project_page()
            request_headers["X-CSRF-Token"] = self._csrf or ""
        if json_body is not None:
            request_headers.setdefault("Content-Type", "application/json")
        timeout = timeout or self.config.request_timeout
        try:
            response = self.session.request(
                method,
                url,
                json=json_body,
                data=data,
                files=files,
                params=params,
                headers=request_headers,
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
        except requests.Timeout as exc:
            raise NetworkError(f"{method} {url} timed out after {timeout:g}s") from exc
        except requests.RequestException as exc:
            raise NetworkError(f"{method} {url} failed: {exc}") from exc
        self._update_cookies(response)
        return response

    def _check(self, response: requests.Response, context: str) -> None:
        if response.status_code in (401, 403):
            if "csrf" in response.text.lower():
                raise AuthError(
                    f"{context}: CSRF rejected; the session may be stale. "
                    "Refresh the cookie from your browser."
                )
            raise AuthError(f"{context}: not authorised (HTTP {response.status_code})")
        if response.status_code == 404:
            raise NotFoundError(f"{context}: not found (HTTP 404)")
        if response.status_code >= 400:
            message = response.text.strip()
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    message = parsed.get("error") or parsed.get("message") or message
            except ValueError:
                pass
            if response.status_code == 422 and "duplicate" in message.lower():
                raise ConflictError(f"{context}: {message}")
            raise SyncError(f"{context}: HTTP {response.status_code}: {message[:300]}")

    # -- project page ----------------------------------------------------
    def get_project_page(self, force: bool = False) -> ProjectPage:
        if self._page is not None and not force:
            return self._page
        response = self.request("GET", f"/project/{self.config.project_id}")
        final_path = re.sub(r"^https?://[^/]+", "", response.url)
        if response.status_code == 404:
            raise NotFoundError(
                f"project {self.config.project_id} was not found, or this account "
                "does not have access to it"
            )
        self._check(response, "fetch project page")
        if "/login" in final_path or response.url.rstrip("/").endswith("/login"):
            raise AuthError(
                "not logged in (the project page redirected to /login). "
                "Refresh 'onlatex.sid' from your browser."
            )
        meta = self._parse_meta(response.text)
        if not meta.get("ol-project_id"):
            if "login" in response.text.lower() and "password" in response.text.lower():
                raise AuthError(
                    "not logged in: the project page is a login form. "
                    "Refresh 'onlatex.sid' from your browser."
                )
            raise AuthError(
                "could not read project metadata. The session is probably expired; "
                "refresh the cookies from your browser."
            )
        user: dict = {}
        if meta.get("ol-user"):
            try:
                user = json.loads(html.unescape(meta["ol-user"]))
            except json.JSONDecodeError:
                user = {}
        user_id = meta.get("ol-user_id") or str(user.get("id") or "")
        if not user_id:
            raise AuthError(
                "not logged in: no user id on the project page. "
                "Refresh the cookies from your browser."
            )
        anonymous = str(meta.get("ol-anonymous", "")).lower() == "true"
        self._csrf = meta.get("ol-csrfToken") or self._csrf
        if not self._csrf:
            raise ProtocolError("project page has no ol-csrfToken")
        self._page = ProjectPage(
            project_id=meta.get("ol-project_id", self.config.project_id),
            project_name=html.unescape(meta.get("ol-projectName", "")),
            user_id=user_id,
            user_email=meta.get("ol-usersEmail", "") or str(user.get("email") or ""),
            first_name=str(user.get("first_name") or ""),
            last_name=str(user.get("last_name") or ""),
            csrf_token=self._csrf,
            anonymous=anonymous,
            raw_meta=meta,
        )
        return self._page

    # -- CSRF ------------------------------------------------------------
    @property
    def csrf_token(self) -> str:
        if not self._csrf:
            self.get_project_page()
        assert self._csrf is not None
        return self._csrf

    # -- tree mutations --------------------------------------------------
    def create_doc(self, name: str, parent_folder_id: str) -> dict:
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/doc",
            json_body={"name": name, "parent_folder_id": parent_folder_id},
            csrf=True,
        )
        self._check(response, f"create document {name!r}")
        data = response.json()
        if not isinstance(data, dict) or not (data.get("_id") or data.get("id")):
            raise ProtocolError(f"create document returned an unexpected response: {data!r}")
        data.setdefault("_id", data.get("id"))
        return data

    def create_folder(self, name: str, parent_folder_id: str) -> dict:
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/folder",
            json_body={"name": name, "parent_folder_id": parent_folder_id},
            csrf=True,
        )
        self._check(response, f"create folder {name!r}")
        data = response.json()
        if not isinstance(data, dict) or not (data.get("_id") or data.get("id")):
            raise ProtocolError(f"create folder returned an unexpected response: {data!r}")
        data.setdefault("_id", data.get("id"))
        return data

    def delete_entity(self, kind: str, entity_id: str) -> None:
        if kind not in {"doc", "file", "folder"}:
            raise ValueError(f"unknown entity kind: {kind}")
        response = self.request(
            "DELETE",
            f"/project/{self.config.project_id}/{kind}/{entity_id}",
            csrf=True,
            headers={"X-CSRF-Token": self.csrf_token},
        )
        self._check(response, f"delete {kind} {entity_id}")

    def rename_entity(self, kind: str, entity_id: str, new_name: str) -> dict:
        if kind not in {"doc", "file", "folder"}:
            raise ValueError(f"unknown entity kind: {kind}")
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/{kind}/{entity_id}/rename",
            json_body={"name": new_name},
            csrf=True,
        )
        self._check(response, f"rename {kind} {entity_id}")
        try:
            return response.json()
        except ValueError:
            return {"name": new_name}

    # -- binary files ----------------------------------------------------
    def download_file(self, file_id: str) -> bytes:
        response = self.request(
            "GET",
            f"/project/{self.config.project_id}/file/{file_id}",
            timeout=max(self.config.request_timeout, 120),
        )
        self._check(response, f"download file {file_id}")
        return response.content

    def upload_file(
        self,
        name: str,
        parent_folder_id: str,
        content: bytes,
        content_type: str | None = None,
    ) -> dict:
        content_type = content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        files = {"qqfile": (name, content, content_type)}
        data = {"name": name, "type": content_type, "relativePath": ""}
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/upload",
            files=files,
            data=data,
            params={"folder_id": parent_folder_id},
            csrf=True,
            timeout=max(self.config.request_timeout, 120),
        )
        self._check(response, f"upload file {name!r}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProtocolError(f"upload returned non-JSON: {response.text[:300]}") from exc
        if isinstance(payload, dict) and payload.get("success") is False:
            raise SyncError(f"upload failed: {payload.get('error') or payload}")
        if isinstance(payload, dict) and payload.get("entity_id"):
            return {
                "_id": payload["entity_id"],
                "name": name,
                "entity_type": payload.get("entity_type"),
            }
        entity = payload.get("entity") if isinstance(payload, dict) else None
        entity = entity or payload
        if not isinstance(entity, dict) or not (entity.get("_id") or entity.get("id")):
            raise ProtocolError(f"upload returned an unexpected response: {payload!r}")
        entity.setdefault("_id", entity.get("id"))
        return entity

    # -- project history -------------------------------------------------
    def get_updates(self, *, before: int | None = None, min_count: int = 100) -> dict:
        """Fetch project-history updates, newest first."""
        params = {"min_count": str(int(min_count))}
        if before is not None:
            params["before"] = str(int(before))
        response = self.request(
            "GET",
            f"/project/{self.config.project_id}/updates",
            params=params,
        )
        self._check(response, "fetch project history")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProtocolError(f"history endpoint returned non-JSON: {response.text[:300]}") from exc
        if not isinstance(data, dict):
            raise ProtocolError(f"history endpoint returned an unexpected response: {data!r}")
        data.setdefault("updates", [])
        return data

    def get_file_diff(self, pathname: str, from_version: int, to_version: int) -> Any:
        """Return history diff components for one file.

        ``from_version == to_version`` acts as a snapshot: the server returns
        the whole file as a single ``{"u": "..."}`` component.  Binary files
        return ``{"binary": True}`` instead of a component list.
        """
        response = self.request(
            "GET",
            f"/project/{self.config.project_id}/diff",
            params={
                "from": str(int(from_version)),
                "to": str(int(to_version)),
                "pathname": pathname,
            },
        )
        if response.status_code in (400, 404, 500):
            raise NotFoundError(
                f"no history for {pathname!r} at version {from_version}"
                + (f"..{to_version}" if from_version != to_version else "")
                + " (the file may not exist at that version)"
            )
        self._check(response, f"fetch history diff for {pathname!r}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProtocolError(f"history diff returned non-JSON: {response.text[:300]}") from exc
        diff = data.get("diff") if isinstance(data, dict) else data
        if isinstance(diff, dict) and diff.get("binary"):
            return {"binary": True}
        if not isinstance(diff, list):
            raise ProtocolError(f"history diff returned an unexpected response: {data!r}")
        return diff

    def get_filetree_diff(self, from_version: int, to_version: int) -> list[dict]:
        response = self.request(
            "GET",
            f"/project/{self.config.project_id}/filetree/diff",
            params={"from": str(int(from_version)), "to": str(int(to_version))},
        )
        if response.status_code in (400, 404, 500):
            raise NotFoundError(
                f"no file-tree history for versions {from_version}..{to_version}"
            )
        self._check(response, "fetch history file-tree diff")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProtocolError(f"file-tree diff returned non-JSON: {response.text[:300]}") from exc
        diff = data.get("diff") if isinstance(data, dict) else data
        return diff if isinstance(diff, list) else []

    # -- compilation (optional) -----------------------------------------
    def compile(self, root_doc_id: str | None = None, *, timeout: float = 180) -> dict:
        body = {
            "rootDoc_id": root_doc_id,
            "draft": False,
            "check": "silent",
            "incrementalCompilesEnabled": True,
            "stopOnFirstError": False,
        }
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/compile",
            params={"auto_compile": "true"},
            json_body=body,
            csrf=True,
            timeout=timeout,
        )
        self._check(response, "compile project")
        try:
            return response.json()
        except ValueError as exc:
            raise ProtocolError(f"compile returned non-JSON: {response.text[:300]}") from exc

    def download_output(self, url: str, clsi_server_id: str | None) -> bytes:
        if url.startswith("/"):
            full_url = self.base_url + url
        elif url.startswith("http"):
            full_url = url
        else:
            full_url = self.base_url + "/" + url.lstrip("/")
        if clsi_server_id:
            separator = "&" if "?" in full_url else "?"
            full_url += f"{separator}clsiserverid={clsi_server_id}"
        response = self.request("GET", full_url, timeout=max(self.config.request_timeout, 180))
        self._check(response, "download compiled output")
        return response.content

    def get_threads(self) -> dict[str, Any]:
        """Fetch review comment threads for the configured project."""
        response = self.request("GET", f"/project/{self.config.project_id}/threads")
        self._check(response, "fetch comment threads")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProtocolError(f"threads returned non-JSON: {response.text[:300]}") from exc
        if not isinstance(data, dict):
            raise ProtocolError(f"unexpected threads payload: {type(data).__name__}")
        return data

    def post_thread_message(self, thread_id: str, content: str) -> None:
        """Post the first message of a new thread (or reply to an existing one).

        ``POST /project/<id>/thread/<threadId>/messages`` creates the thread on
        its first message; the thread id is generated by the caller.
        """
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/thread/{thread_id}/messages",
            json_body={"content": content},
            csrf=True,
        )
        self._check(response, f"post comment to thread {thread_id}")

    def set_thread_resolved(
        self, doc_id: str, thread_id: str, resolved: bool
    ) -> None:
        """Resolve or reopen a comment thread anchored in ``doc_id``.

        Newer Overleaf deployments use the doc-scoped route; older ones only
        expose the project-scoped route, so fall back to it on 404.
        """
        action = "resolve" if resolved else "reopen"
        response = self.request(
            "POST",
            f"/project/{self.config.project_id}/doc/{doc_id}/thread/{thread_id}/{action}",
            json_body={},
            csrf=True,
        )
        if response.status_code == 404:
            response = self.request(
                "POST",
                f"/project/{self.config.project_id}/thread/{thread_id}/{action}",
                json_body={},
                csrf=True,
            )
        self._check(response, f"{action} thread {thread_id}")

    def delete_thread(self, doc_id: str, thread_id: str) -> None:
        """Delete a comment thread and all its messages."""
        response = self.request(
            "DELETE",
            f"/project/{self.config.project_id}/doc/{doc_id}/thread/{thread_id}",
            csrf=True,
        )
        if response.status_code == 404:
            response = self.request(
                "DELETE",
                f"/project/{self.config.project_id}/thread/{thread_id}",
                csrf=True,
            )
        self._check(response, f"delete thread {thread_id}")

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _parse_meta(page: str) -> dict[str, str]:
        meta: dict[str, str] = {}
        for tag_match in re.finditer(r"<meta\b[^>]*>", page, re.IGNORECASE):
            tag = tag_match.group(0)
            name_match = re.search(r'name="([^"]+)"', tag, re.IGNORECASE)
            if not name_match:
                continue
            name = name_match.group(1)
            if not name.startswith("ol-"):
                continue
            content_match = re.search(r'content="([^"]*)"', tag, re.IGNORECASE)
            meta[name] = html.unescape(content_match.group(1)) if content_match else ""
        return meta
