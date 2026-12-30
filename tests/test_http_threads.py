from __future__ import annotations

import unittest
from pathlib import Path

from onlinelatex_sync.config import Config
from onlinelatex_sync.http_client import HttpApi


class FakeResponse:
    def __init__(self, status_code: int = 204, text: str = ""):
        self.status_code = status_code
        self.text = text

    def json(self):
        raise ValueError("no json")


class RecordingApi(HttpApi):
    def __init__(self, responses: list[FakeResponse] | None = None):
        config = Config(
            base_url="https://example.test",
            project_id="p" * 24,
            cookies={"onlatex.sid": "x"},
            config_path=Path("config.json"),
            mirror_dir=Path("mirror"),
            state_dir=Path(".state"),
            lock_dir=Path(".locks"),
        )
        super().__init__(config)
        self._csrf = "csrf-token"
        self.calls: list[dict] = []
        self.responses = list(responses or [])

    def request(self, method, path, **kwargs):
        self.calls.append({"method": method, "path": path, **kwargs})
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse()


class ThreadHttpTests(unittest.TestCase):
    def test_post_thread_message(self) -> None:
        api = RecordingApi()
        api.post_thread_message("t" * 24, "hello")
        self.assertEqual(len(api.calls), 1)
        call = api.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], f"/project/{'p' * 24}/thread/{'t' * 24}/messages")
        self.assertEqual(call["json_body"], {"content": "hello"})
        self.assertTrue(call["csrf"])

    def test_resolve_uses_doc_route(self) -> None:
        api = RecordingApi()
        api.set_thread_resolved("d" * 24, "t" * 24, True)
        self.assertEqual(api.calls[0]["path"], f"/project/{'p' * 24}/doc/{'d' * 24}/thread/{'t' * 24}/resolve")
        self.assertEqual(len(api.calls), 1)

    def test_resolve_falls_back_to_project_route(self) -> None:
        api = RecordingApi([FakeResponse(404, "not found"), FakeResponse(204)])
        api.set_thread_resolved("d" * 24, "t" * 24, False)
        self.assertEqual(api.calls[0]["path"], f"/project/{'p' * 24}/doc/{'d' * 24}/thread/{'t' * 24}/reopen")
        self.assertEqual(api.calls[1]["path"], f"/project/{'p' * 24}/thread/{'t' * 24}/reopen")

    def test_delete_thread_falls_back(self) -> None:
        api = RecordingApi([FakeResponse(404), FakeResponse(204)])
        api.delete_thread("d" * 24, "t" * 24)
        self.assertEqual(api.calls[0]["method"], "DELETE")
        self.assertEqual(api.calls[0]["path"], f"/project/{'p' * 24}/doc/{'d' * 24}/thread/{'t' * 24}")
        self.assertEqual(api.calls[1]["path"], f"/project/{'p' * 24}/thread/{'t' * 24}")


if __name__ == "__main__":
    unittest.main()
