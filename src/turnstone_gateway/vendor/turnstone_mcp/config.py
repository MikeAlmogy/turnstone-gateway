"""Settings for turnstone-mcp, read from environment variables.

| Variable             | Default                               | Meaning                                   |
| -------------------- | ------------------------------------- | ----------------------------------------- |
| TS_URL               | https://192.0.2.10:8443            | Console URL; the code appends /v1/api     |
| TS_TOKEN_FILE        | (see below)                           | File holding the API token. Wins.         |
| TS_TOKEN             | -                                     | API token (only if no token file is set)  |
| TS_VERIFY            | true                                  | true / false / path to a CA file          |
| TS_TIMEOUT           | 15                                    | Seconds per HTTP request                  |
| TS_ENABLE_WRITE      | 0                                     | 1 registers the write tools               |
| TS_WRITE_ALLOW_IDS   | (empty = all sessions)                | Comma list of ws ids / prefixes           |
| TS_AUDIT_LOG         | ~/.claude-mcp/turnstone-audit.jsonl   | Audit log for write tools                 |
| TS_LOG_LEVEL         | WARNING                               | Log level (stderr only)                   |
| TS_TRANSPORT         | stdio                                 | stdio (Claude Desktop) or http (service)  |
| TS_HTTP_HOST         | 127.0.0.1                             | http mode: address to listen on           |
| TS_HTTP_PORT         | 8765                                  | http mode: port to listen on              |
| TS_MCP_TOKEN_FILE    | -                                     | http mode: file with the ACCESS token     |
| TS_MCP_TOKEN         | -                                     | http mode: access token (if no file)      |

Token lookup order: TS_TOKEN_FILE, then TS_TOKEN, then the default file
~/.claude-mcp/turnstone.token if it exists. Token files exist because programs
started by Claude Desktop do not see the user's environment variables.

Loading settings never fails because of the token: a missing token is recorded in
``Settings.token_problem`` and reported when the first API call is attempted, so
the MCP server can start (and explain the problem) even when the setup is
incomplete. The token never appears in ``repr`` / ``str`` of the settings.

Two different secrets exist in http mode: the Turnstone API token (TS_TOKEN_FILE,
used by this server towards Turnstone) and the MCP access token (TS_MCP_TOKEN_FILE,
which clients of this server must present). They must not be the same value.
The http mode refuses to start without an access token of at least 24 characters.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Tuple, Union

DEFAULT_URL = "https://192.0.2.10:8443"
API_PREFIX = "/v1/api"
DEFAULT_TIMEOUT = 15.0
DEFAULT_TOKEN_FILE = Path("~/.claude-mcp/turnstone.token")
DEFAULT_AUDIT_LOG = Path("~/.claude-mcp/turnstone-audit.jsonl")
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
MIN_MCP_TOKEN = 24
TRANSPORTS = ("stdio", "http")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class ConfigError(Exception):
    """A setting has a value that cannot be used. The message is safe to show."""


@dataclass(frozen=True)
class Settings:
    url: str = DEFAULT_URL
    token: str = field(default="", repr=False)
    token_source: str = "none"
    token_problem: str = ""
    verify: Union[bool, str] = True
    timeout: float = DEFAULT_TIMEOUT
    enable_write: bool = False
    write_allow_ids: Tuple[str, ...] = ()
    audit_log: Path = DEFAULT_AUDIT_LOG
    log_level: str = "WARNING"
    warnings: Tuple[str, ...] = ()
    transport: str = "stdio"
    http_host: str = DEFAULT_HTTP_HOST
    http_port: int = DEFAULT_HTTP_PORT
    mcp_token: str = field(default="", repr=False)
    mcp_token_problem: str = ""

    @property
    def api_base(self) -> str:
        return self.url + API_PREFIX

    def __repr__(self) -> str:  # never show the token
        return (
            f"Settings(url={self.url!r}, token={'<set>' if self.token else '<missing>'}, "
            f"token_source={self.token_source!r}, verify={self.verify!r}, "
            f"timeout={self.timeout!r}, enable_write={self.enable_write!r}, "
            f"write_allow_ids={self.write_allow_ids!r}, audit_log={str(self.audit_log)!r}, "
            f"log_level={self.log_level!r}, transport={self.transport!r}, "
            f"http={self.http_host}:{self.http_port}, "
            f"mcp_token={'<set>' if self.mcp_token else '<missing>'})"
        )

    __str__ = __repr__


def _decode_token_bytes(raw: bytes) -> str:
    """Decode a token file. Handles the BOMs Windows tools like to write."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8", errors="replace")


def read_token_file(path: Path) -> Tuple[str, str]:
    """Return (token, problem). Never puts file content into the problem text."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "", f"Token file not found: {path}"
    except OSError as exc:
        return "", f"Token file not readable: {path} ({type(exc).__name__})"
    token = _decode_token_bytes(raw).strip()
    if not token:
        return "", f"Token file is empty: {path}"
    if any(ch.isspace() for ch in token) or not token.isprintable():
        return "", (
            f"Token file {path} does not look like a token "
            "(it must contain exactly one line with the token and nothing else)"
        )
    return token, ""


def _parse_verify(value: Optional[str]) -> Union[bool, str]:
    if value is None or value.strip() == "":
        return True
    v = value.strip()
    if v.lower() in _TRUE:
        return True
    if v.lower() in _FALSE:
        return False
    return os.path.expanduser(v)  # path to a CA bundle; checked when the client starts


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    """Build Settings from ``env`` (default: os.environ)."""
    env = os.environ if env is None else env
    warnings = []

    url = (env.get("TS_URL") or DEFAULT_URL).strip().rstrip("/")
    if url.endswith(API_PREFIX):
        url = url[: -len(API_PREFIX)]
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ConfigError(f"TS_URL must start with https:// or http:// (got {url!r})")

    token, source, problem = "", "none", ""
    token_file = (env.get("TS_TOKEN_FILE") or "").strip()
    if token_file:
        path = Path(os.path.expandvars(token_file)).expanduser()
        token, problem = read_token_file(path)
        source = f"file:{path}"
    elif (env.get("TS_TOKEN") or "").strip():
        token, source = env["TS_TOKEN"].strip(), "env:TS_TOKEN"
    else:
        default = DEFAULT_TOKEN_FILE.expanduser()
        if default.is_file():
            token, problem = read_token_file(default)
            source = f"file:{default}"
        else:
            problem = (
                "No token configured: set TS_TOKEN_FILE to a file containing the "
                f"Turnstone API token (default location: {default})"
            )

    timeout = DEFAULT_TIMEOUT
    raw_timeout = (env.get("TS_TIMEOUT") or "").strip()
    if raw_timeout:
        try:
            timeout = float(raw_timeout)
            if not 1 <= timeout <= 300:
                raise ValueError
        except ValueError:
            warnings.append(f"TS_TIMEOUT={raw_timeout!r} is not a number between 1 and 300; using {DEFAULT_TIMEOUT:g}")
            timeout = DEFAULT_TIMEOUT

    raw_write = (env.get("TS_ENABLE_WRITE") or "").strip().lower()
    enable_write = raw_write in _TRUE
    if raw_write and raw_write not in _TRUE and raw_write not in _FALSE:
        warnings.append(f"TS_ENABLE_WRITE={raw_write!r} is not 0/1; write tools stay disabled")

    allow = tuple(
        part.strip().lower()
        for part in (env.get("TS_WRITE_ALLOW_IDS") or "").split(",")
        if part.strip()
    )

    audit = (env.get("TS_AUDIT_LOG") or "").strip()
    audit_log = Path(os.path.expandvars(audit)).expanduser() if audit else DEFAULT_AUDIT_LOG.expanduser()

    level = (env.get("TS_LOG_LEVEL") or "WARNING").strip().upper()
    if level not in LOG_LEVELS:
        warnings.append(f"TS_LOG_LEVEL={level!r} is unknown; using WARNING")
        level = "WARNING"

    transport = (env.get("TS_TRANSPORT") or "stdio").strip().lower()
    if transport in ("streamable-http", "streamable_http"):
        transport = "http"
    if transport not in TRANSPORTS:
        raise ConfigError(f"TS_TRANSPORT must be stdio or http (got {transport!r})")
    http_host = (env.get("TS_HTTP_HOST") or DEFAULT_HTTP_HOST).strip()
    raw_port = (env.get("TS_HTTP_PORT") or "").strip()
    http_port = DEFAULT_HTTP_PORT
    if raw_port:
        try:
            http_port = int(raw_port)
            if not 1 <= http_port <= 65535:
                raise ValueError
        except ValueError:
            raise ConfigError(f"TS_HTTP_PORT must be a port number (got {raw_port!r})") from None

    mcp_token, mcp_problem = "", ""
    mcp_file = (env.get("TS_MCP_TOKEN_FILE") or "").strip()
    if mcp_file:
        mcp_token, mcp_problem = read_token_file(Path(os.path.expandvars(mcp_file)).expanduser())
        mcp_problem = mcp_problem.replace("Token file", "Access token file")
    elif (env.get("TS_MCP_TOKEN") or "").strip():
        mcp_token = env["TS_MCP_TOKEN"].strip()
    else:
        mcp_problem = "No MCP access token configured (set TS_MCP_TOKEN_FILE)"
    if mcp_token and len(mcp_token) < MIN_MCP_TOKEN:
        mcp_token, mcp_problem = "", f"The MCP access token is too short (at least {MIN_MCP_TOKEN} characters are required)"
    if mcp_token and token and mcp_token == token:
        mcp_token, mcp_problem = "", "The MCP access token must not be the Turnstone API token"

    return Settings(
        transport=transport,
        http_host=http_host,
        http_port=http_port,
        mcp_token=mcp_token,
        mcp_token_problem=mcp_problem,
        url=url,
        token=token,
        token_source=source,
        token_problem=problem,
        verify=_parse_verify(env.get("TS_VERIFY")),
        timeout=timeout,
        enable_write=enable_write,
        write_allow_ids=allow,
        audit_log=audit_log,
        log_level=level,
        warnings=tuple(warnings),
    )
