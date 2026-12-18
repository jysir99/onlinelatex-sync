"""Configuration loading for onlinelatex-sync."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError

DEFAULT_TEXT_EXTENSIONS = {
    "tex", "latex", "sty", "cls", "bst", "bib", "bibtex", "txt", "tikz",
    "mtx", "rtex", "md", "asy", "lbx", "bbx", "cbx", "m", "lco", "dtx",
    "ins", "ist", "def", "clo", "ldf", "rmd", "lua", "gv", "mf", "yml",
    "yaml", "lhs", "mk", "xmpdata", "cfg", "rnw", "ltx", "inc",
}

DEFAULT_EDITABLE_FILENAMES = {"latexmkrc", ".latexmkrc", "makefile", "gnumakefile"}

SESSION_COOKIE_NAMES = ("onlatex.sid", "overleaf_session2", "sharelatex.sid")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _parse_cookie_header(value: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in value.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, val = part.partition("=")
        cookies[name.strip()] = val.strip()
    return cookies


def _normalise_cookies(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        return _parse_cookie_header(raw)
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if isinstance(raw, list):
        cookies: dict[str, str] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if name and value is not None:
                cookies[str(name)] = str(value)
        return cookies
    raise ConfigError("config: 'cookies' must be a mapping, a list, or a cookie string")


def _config_search_paths() -> list[Path]:
    paths: list[Path] = []
    explicit = os.environ.get("ONLINELATEX_CONFIG")
    if explicit:
        paths.append(Path(explicit).expanduser())
    paths.append(Path.cwd() / "config.json")
    paths.append(Path.cwd() / "onlinelatex-sync" / "config.json")
    paths.append(Path(__file__).resolve().parent.parent / "config.json")
    paths.append(Path.home() / ".config" / "onlinelatex-sync" / "config.json")
    return paths


def find_config_path(path: str | os.PathLike[str] | None = None) -> Path:
    if path:
        candidate = Path(path).expanduser()
        if not candidate.is_file():
            raise ConfigError(f"config file not found: {candidate}")
        return candidate.resolve()
    for candidate in _config_search_paths():
        if candidate.is_file():
            return candidate.resolve()
    searched = "\n  ".join(str(p) for p in _config_search_paths())
    raise ConfigError(
        "config.json not found. Copy config.example.json to config.json and fill in "
        "the project id and cookies. Searched:\n  " + searched
    )


def normalise_project_id(value: str) -> str:
    value = value.strip()
    match = re.search(r"/project/([0-9a-zA-Z_-]+)", value)
    if match:
        return match.group(1)
    if re.fullmatch(r"[0-9a-zA-Z_-]+", value):
        return value
    raise ConfigError(f"invalid project id or URL: {value!r}")


@dataclass
class Config:
    base_url: str
    project_id: str
    cookies: dict[str, str]
    config_path: Path
    mirror_dir: Path
    state_dir: Path
    lock_dir: Path
    block_on_collaborators: bool = True
    block_on_other_clients: bool = False
    request_timeout: float = 30.0
    text_extensions: set[str] = field(default_factory=lambda: set(DEFAULT_TEXT_EXTENSIONS))
    editable_filenames: set[str] = field(default_factory=lambda: set(DEFAULT_EDITABLE_FILENAMES))
    max_diff_chars: int = 600_000
    user_agent: str = DEFAULT_USER_AGENT

    @classmethod
    def load(
        cls,
        path: str | os.PathLike[str] | None = None,
        project: str | None = None,
    ) -> "Config":
        config_path = find_config_path(path)
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"config file is not valid JSON: {config_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError("config file must contain a JSON object")

        base_url = str(raw.get("base_url") or "https://www.onlinelatex.com").rstrip("/")
        project_value = project or os.environ.get("ONLINELATEX_PROJECT") or raw.get("project") or raw.get("project_id")
        if not project_value:
            raise ConfigError("config: 'project' (the project id or URL) is required")
        project_id = normalise_project_id(str(project_value))

        cookies = _normalise_cookies(raw.get("cookies"))
        cookies.update(_normalise_cookies(raw.get("cookie")))
        env_cookie = os.environ.get("ONLINELATEX_COOKIE")
        if env_cookie:
            cookies.update(_parse_cookie_header(env_cookie))
        if not cookies:
            raise ConfigError(
                "config: no cookies. Put your browser cookies under 'cookies' "
                "(name -> value), or set ONLINELATEX_COOKIE."
            )
        if not any(name in cookies for name in SESSION_COOKIE_NAMES):
            raise ConfigError(
                "config: session cookie missing. Expected one of "
                + ", ".join(SESSION_COOKIE_NAMES)
            )

        def resolve(key: str, default: str) -> Path:
            value = raw.get(key) or os.environ.get("ONLINELATEX_" + key.upper()) or default
            path_value = Path(str(value)).expanduser()
            if not path_value.is_absolute():
                path_value = config_path.parent / path_value
            return path_value.resolve()

        mirror_dir = resolve("mirror_dir", f"projects/{project_id}")
        state_dir = resolve("state_dir", ".state")
        lock_dir = resolve("lock_dir", ".locks")

        text_extensions = set(DEFAULT_TEXT_EXTENSIONS)
        if isinstance(raw.get("text_extensions"), list):
            text_extensions = {str(x).lower().lstrip(".") for x in raw["text_extensions"]}
        editable_filenames = set(DEFAULT_EDITABLE_FILENAMES)
        if isinstance(raw.get("editable_filenames"), list):
            editable_filenames = {str(x).lower() for x in raw["editable_filenames"]}

        def as_bool(key: str, default: bool) -> bool:
            value = raw.get(key, default)
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on"}
            return bool(value)

        return cls(
            base_url=base_url,
            project_id=project_id,
            cookies=cookies,
            config_path=config_path,
            mirror_dir=mirror_dir,
            state_dir=state_dir,
            lock_dir=lock_dir,
            block_on_collaborators=as_bool("block_on_collaborators", True),
            block_on_other_clients=as_bool("block_on_other_clients", False),
            request_timeout=float(raw.get("request_timeout", 30)),
            text_extensions=text_extensions,
            editable_filenames=editable_filenames,
            max_diff_chars=int(raw.get("max_diff_chars", 600_000)),
            user_agent=str(raw.get("user_agent") or DEFAULT_USER_AGENT),
        )

    def is_text_path(self, path: str) -> bool:
        name = path.rsplit("/", 1)[-1]
        if name.lower() in self.editable_filenames:
            return True
        if "." not in name:
            return False
        return name.rsplit(".", 1)[-1].lower() in self.text_extensions

    @property
    def cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def public_dict(self) -> dict:
        return {
            "base_url": self.base_url,
            "project_id": self.project_id,
            "config_path": str(self.config_path),
            "mirror_dir": str(self.mirror_dir),
            "block_on_collaborators": self.block_on_collaborators,
            "block_on_other_clients": self.block_on_other_clients,
        }
