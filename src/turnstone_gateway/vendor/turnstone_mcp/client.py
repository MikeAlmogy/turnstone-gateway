"""TurnstoneClient: a thin httpx wrapper around the Turnstone Console REST API.

This module has NO MCP imports on purpose: it is meant to be reused by other
projects (for example a future Turnstone gateway).

Safety properties
- Method guard: every request must match an explicit allow-list of
  (HTTP method, path template) pairs. Anything else raises ``TurnstoneError``
  before any network activity. Write pairs additionally require
  ``allow_write=True``. A second, independent check runs as an httpx request
  hook just before a request would leave the process.
- Error messages are short and readable and never contain the token or any
  request header.
"""
from __future__ import annotations

import json as json_module
import logging
import os
import re
import ssl
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import httpx

from .config import Settings

log = logging.getLogger("turnstone_mcp.client")

Pair = Tuple[str, str]

READ_ENDPOINTS: FrozenSet[Pair] = frozenset({
    ("GET", "/auth/whoami"),
    ("GET", "/models"),
    ("GET", "/personas"),
    ("GET", "/cluster/overview"),
    ("GET", "/cluster/nodes"),
    ("GET", "/cluster/snapshot"),
    ("GET", "/cluster/workstreams"),
    ("GET", "/cluster/ws/{ws_id}/detail"),
    ("GET", "/route/workstreams/{ws_id}/live"),
    ("GET", "/workstreams/saved"),
    ("GET", "/workstreams/{ws_id}"),
    ("GET", "/workstreams/{ws_id}/children"),
    ("GET", "/workstreams/{ws_id}/tasks"),
    ("GET", "/workstreams/{ws_id}/history"),
})

# Mock-tested only during the build; live tests are done by the owner and the CTO.
#
# Two documented families with identical request bodies:
#   /workstreams/{id}/...        coordinator sessions (what the console UI calls)
#   /route/workstreams/{id}/...  node sessions ("proxy to routed node")
# Never present here: /close, /close_all_children, /rewind, /retry, /trust,
# /restrict, /route/workstreams/new (it has an auto_approve field), /admin/*.
WRITE_ENDPOINTS: FrozenSet[Pair] = frozenset({
    ("POST", "/workstreams/{ws_id}/send"),
    ("DELETE", "/workstreams/{ws_id}/send"),
    ("POST", "/workstreams/{ws_id}/cancel"),
    ("POST", "/workstreams/{ws_id}/approve"),
    ("POST", "/route/workstreams/{ws_id}/send"),
    ("DELETE", "/route/workstreams/{ws_id}/send"),
    ("POST", "/route/workstreams/{ws_id}/cancel"),
    ("POST", "/route/workstreams/{ws_id}/approve"),
    ("POST", "/cluster/workstreams/new"),
})

MAX_MESSAGE = 20_000
MAX_FEEDBACK = 2_000
_SEND_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_NEW_SESSION_FIELDS = ("name", "initial_message", "persona", "model")


def check_write_body(path: str, body: Any) -> None:
    """Invariants of write bodies, checked before sending AND again by the
    request hook: /approve never carries ``always`` other than False, /cancel
    never carries ``force`` other than False, a new session never carries
    auto-approve settings."""
    if not isinstance(body, dict):
        raise TurnstoneError("Blocked by the method guard: a write call needs a JSON object body")
    if path.endswith("/approve"):
        if body.get("always") is not False:
            raise TurnstoneError("Blocked by the method guard: 'always' must be false in every approve call")
        if not isinstance(body.get("approved"), bool):
            raise TurnstoneError("Blocked by the method guard: 'approved' must be true or false")
    if path.endswith("/cancel") and body.get("force") is not False:
        raise TurnstoneError("Blocked by the method guard: 'force' must be false in every cancel call")
    if path.endswith("/workstreams/new"):
        extra = sorted(set(body) - set(_NEW_SESSION_FIELDS))
        if extra:
            raise TurnstoneError(f"Blocked by the method guard: new-session field(s) not allowed: {', '.join(extra)}")


FULL_ID = re.compile(r"^[0-9a-f]{32}$")
ID_OR_PREFIX = re.compile(r"^[0-9A-Za-z_-]{6,64}$")
MIN_PREFIX = 6


class TurnstoneError(Exception):
    """An API call failed or was refused. ``str(error)`` is safe to show."""

    def __init__(self, message: str, *, status: Optional[int] = None,
                 payload: Optional[dict] = None) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


def _clip(text: str, limit: int = 200) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "..."


class TurnstoneClient:
    """One method per API endpoint. Create it once and reuse it."""

    def __init__(self, settings: Settings, *, allow_write: Optional[bool] = None,
                 transport: Optional[httpx.BaseTransport] = None) -> None:
        if not settings.token:
            raise TurnstoneError(settings.token_problem or "No Turnstone API token configured (set TS_TOKEN_FILE).")
        self._settings = settings
        self._token = settings.token
        self._allow_write = settings.enable_write if allow_write is None else bool(allow_write)
        self.api_base = settings.api_base

        verify: Any = settings.verify
        if isinstance(verify, str):
            if not os.path.isfile(verify):
                raise TurnstoneError(f"TS_VERIFY points to a CA file that does not exist: {verify}")
            try:
                verify = ssl.create_default_context(cafile=verify)
            except (ssl.SSLError, OSError) as exc:
                raise TurnstoneError(f"TS_VERIFY CA file could not be loaded: {settings.verify} ({type(exc).__name__})") from None
        elif verify is False:
            log.warning("TLS certificate verification is DISABLED (TS_VERIFY=false) for %s", settings.url)

        self._http = httpx.Client(
            base_url=self.api_base,
            headers={"Authorization": "Bearer " + self._token, "Accept": "application/json"},
            timeout=settings.timeout,
            verify=verify,
            transport=transport,
            follow_redirects=False,
            event_hooks={"request": [self._last_line_guard, self._write_hook]},
        )

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "TurnstoneClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"TurnstoneClient(api_base={self.api_base!r}, allow_write={self._allow_write!r})"

    def _scrub(self, text: str) -> str:
        """Remove the token from any text that is about to leave this module."""
        text = str(text)
        if self._token and self._token in text:
            text = text.replace(self._token, "***")
        return re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer ***", text)

    def _last_line_guard(self, request: httpx.Request) -> None:
        """Independent second check, run by httpx right before sending."""
        path = request.url.path
        if not path.startswith("/v1/api/") or "/admin/" in path or path.endswith("/admin"):
            raise TurnstoneError(f"Blocked by the method guard: {request.method} {path}")
        if request.method != "GET" and not self._allow_write:
            raise TurnstoneError(f"Blocked by the method guard: {request.method} {path} (write calls are disabled)")

    def _check(self, method: str, template: str) -> None:
        pair = (method.upper(), template)
        if pair in READ_ENDPOINTS:
            return
        if pair in WRITE_ENDPOINTS:
            if not self._allow_write:
                raise TurnstoneError(
                    f"Blocked by the method guard: {pair[0]} {template} is a write call and writes are disabled (TS_ENABLE_WRITE)")
            return
        raise TurnstoneError(f"Blocked by the method guard: {pair[0]} {template} is not an allowed API call")

    def _request(self, method: str, template: str, *, ws_id: Optional[str] = None,
                 params: Optional[Dict[str, Any]] = None,
                 json: Optional[Dict[str, Any]] = None) -> Any:
        # 1. Guard first: nothing below runs for a call that is not allow-listed.
        self._check(method, template)
        method = method.upper()
        if method != "GET":
            check_write_body(template, json)
        if "{ws_id}" in template:
            if not ws_id or not FULL_ID.match(ws_id):
                raise TurnstoneError("Internal error: a full 32-character session id is required here")
            path = template.replace("{ws_id}", ws_id)
        else:
            path = template
        if params:
            params = {k: v for k, v in params.items() if v is not None and v != ""}

        # 2. Network.
        try:
            if json is None:
                response = self._http.request(method, path, params=params or None)
            else:
                response = self._http.request(method, path, params=params or None, json=json)
        except TurnstoneError:
            raise
        except httpx.TimeoutException as exc:
            raise TurnstoneError(
                f"Turnstone not reachable at {self._settings.url} (timeout after {self._settings.timeout:g}s, {type(exc).__name__}).") from None
        except httpx.HTTPError as exc:
            reason = self._scrub(_clip(f"{type(exc).__name__}: {exc}", 160))
            raise TurnstoneError(f"Turnstone not reachable at {self._settings.url} ({reason}).") from None

        # 3. Errors -> short readable messages.
        if response.status_code >= 400:
            raise self._error(method, path, ws_id, response)
        try:
            return response.json()
        except ValueError:
            raise TurnstoneError(
                f"Turnstone returned a non-JSON answer for {method} {path} (HTTP {response.status_code}).",
                status=response.status_code) from None

    def _error(self, method: str, path: str, ws_id: Optional[str], response: httpx.Response) -> TurnstoneError:
        status = response.status_code
        payload: dict = {}
        try:
            body = response.json()
            if isinstance(body, dict):
                payload = body
        except ValueError:
            pass
        server = payload.get("error") or payload.get("detail") or payload.get("message") or ""
        server = self._scrub(_clip(server)) if server else ""
        tail = f" (server: {server})" if server else ""
        if status == 401:
            msg = "Token missing or invalid (check TS_TOKEN_FILE)."
        elif status == 403:
            msg = f"Token lacks permission for {method} {path}.{tail}"
        elif status == 404:
            msg = f"Session {ws_id} not found.{tail}" if ws_id else f"Not found: {method} {path}.{tail}"
        elif status in (409, 423):
            msg = f"Session busy / state conflict: {server or 'HTTP %d' % status}."
        else:
            msg = f"Turnstone error HTTP {status} for {method} {path}.{tail}"
        return TurnstoneError(self._scrub(msg), status=status, payload=payload)

    # --------------------------------------------------------------- read calls

    def whoami(self) -> dict:
        return self._request("GET", "/auth/whoami")

    def models(self) -> dict:
        return self._request("GET", "/models")

    def personas(self) -> dict:
        return self._request("GET", "/personas")

    def cluster_overview(self) -> dict:
        return self._request("GET", "/cluster/overview")

    def cluster_nodes(self, limit: int = 100, offset: int = 0) -> dict:
        return self._request("GET", "/cluster/nodes", params={"limit": int(limit), "offset": int(offset)})

    def cluster_snapshot(self) -> dict:
        return self._request("GET", "/cluster/snapshot")

    def cluster_workstreams(self, *, state: Optional[str] = None, node: Optional[str] = None,
                            search: Optional[str] = None, page: int = 1, per_page: int = 100) -> dict:
        """Live sessions known to the cluster dashboard (rows use the key ``id``)."""
        per_page = max(1, min(int(per_page), 200))
        return self._request("GET", "/cluster/workstreams", params={
            "state": state, "node": node, "search": search, "page": int(page), "per_page": per_page})

    def saved_workstreams(self) -> dict:
        """All persisted sessions, newest first (rows use the key ``ws_id``)."""
        return self._request("GET", "/workstreams/saved")

    def ws_detail(self, ws_id: str, message_limit: int = 20) -> dict:
        """``/cluster/ws/{id}/detail``: persisted row + live block + message tail.

        Works for coordinators and node sessions, does not rehydrate anything and
        carries no reasoning. Needs the ``admin.cluster.inspect`` permission.
        """
        message_limit = max(1, min(int(message_limit), 200))
        return self._request("GET", "/cluster/ws/{ws_id}/detail", ws_id=ws_id,
                             params={"message_limit": message_limit})

    def live(self, ws_id: str) -> dict:
        """Is a node session loaded? (never rehydrates)"""
        return self._request("GET", "/route/workstreams/{ws_id}/live", ws_id=ws_id)

    def coordinator_detail(self, ws_id: str) -> dict:
        """Coordinators only. NOTE: the server rehydrates a cold coordinator."""
        return self._request("GET", "/workstreams/{ws_id}", ws_id=ws_id)

    def children(self, ws_id: str) -> dict:
        """Coordinators only: ``{"items": [...], "truncated": bool}``."""
        return self._request("GET", "/workstreams/{ws_id}/children", ws_id=ws_id)

    def tasks(self, ws_id: str) -> dict:
        """Coordinators only: ``{"version": 1, "tasks": [...]}``."""
        return self._request("GET", "/workstreams/{ws_id}/tasks", ws_id=ws_id)

    def history(self, ws_id: str, limit: int = 20) -> dict:
        """Coordinators only: tail of the conversation (max 500 rows).

        The items include the models' ``reasoning`` field - always pass the result
        through ``shaping`` before showing it. The API has no paging: ``limit``
        only makes the tail longer. NOTE: the server rehydrates a cold coordinator.
        """
        limit = max(1, min(int(limit), 500))
        return self._request("GET", "/workstreams/{ws_id}/history", ws_id=ws_id, params={"limit": limit})

    # ------------------------------------------------------------- id handling

    def list_ids(self) -> List[Dict[str, str]]:
        """All known session ids with a title: saved sessions + live sessions."""
        known: Dict[str, Dict[str, str]] = {}
        saved = self.saved_workstreams().get("workstreams") or []
        for row in saved:
            ws_id = str(row.get("ws_id") or "")
            if ws_id:
                known[ws_id] = {"ws_id": ws_id, "title": str(row.get("title") or row.get("name") or ""),
                                "kind": str(row.get("kind") or "")}
        try:
            live = self.cluster_workstreams(per_page=200).get("workstreams") or []
        except TurnstoneError:
            live = []
        for row in live:
            ws_id = str(row.get("id") or row.get("ws_id") or "")
            if ws_id and ws_id not in known:
                known[ws_id] = {"ws_id": ws_id, "title": str(row.get("title") or row.get("name") or ""),
                                "kind": str(row.get("kind") or "")}
        return list(known.values())

    def resolve_id(self, ws_id: str) -> str:
        """Full id, or a unique prefix (>= 6 characters) -> full id."""
        value = str(ws_id or "").strip().lower()
        if FULL_ID.match(value):
            return value
        if not ID_OR_PREFIX.match(value):
            raise TurnstoneError(
                f"Invalid session id {_clip(ws_id, 40)!r}: use the full id or a unique prefix of at least {MIN_PREFIX} characters.")
        matches = [row for row in self.list_ids() if row["ws_id"].lower().startswith(value)]
        if len(matches) == 1:
            return matches[0]["ws_id"]
        if not matches:
            raise TurnstoneError(f"No session id starts with {value!r}.")
        shown = "; ".join(f"{m['ws_id']} ({_clip(m['title'], 40) or 'untitled'})" for m in matches[:10])
        more = f" and {len(matches) - 10} more" if len(matches) > 10 else ""
        raise TurnstoneError(f"Session id prefix {value!r} is ambiguous ({len(matches)} matches): {shown}{more}.")

    # -------------------------------------------------------------- write calls
    # Mock-tested only during the build; live tests are done by the owner and the CTO.

    @staticmethod
    def _family(routed: bool) -> str:
        return "/route/workstreams/{ws_id}" if routed else "/workstreams/{ws_id}"

    def _write(self, method: str, template: str, body: Dict[str, Any],
               ws_id: Optional[str] = None) -> Any:
        check_write_body(template, body)
        return self._request(method, template, ws_id=ws_id, json=body)

    def send(self, ws_id: str, message: str, client_send_id: Optional[str] = None, *,
             routed: bool = False) -> dict:
        """Queue a user message. ``routed=True`` for node sessions."""
        if not isinstance(message, str) or not message.strip():
            raise TurnstoneError("The message is empty.")
        if len(message) > MAX_MESSAGE:
            raise TurnstoneError(f"The message is too long ({len(message):,} characters; the limit is {MAX_MESSAGE:,}).")
        body: Dict[str, Any] = {"message": message}
        if client_send_id is not None:
            if not _SEND_ID.match(str(client_send_id)):
                raise TurnstoneError("client_send_id must be 1-128 characters of A-Z a-z 0-9 _ -")
            body["client_send_id"] = str(client_send_id)
        return self._write("POST", self._family(routed) + "/send", body, ws_id)

    def unsend(self, ws_id: str, msg_id: str, *, routed: bool = False) -> dict:
        """Remove a message that is still queued."""
        if not isinstance(msg_id, str) or not msg_id.strip() or len(msg_id) > 128:
            raise TurnstoneError("msg_id is missing or too long.")
        return self._write("DELETE", self._family(routed) + "/send", {"msg_id": msg_id.strip()}, ws_id)

    def cancel(self, ws_id: str, *, routed: bool = False) -> dict:
        """Cooperative cancel of the running turn. ``force`` is always false; there
        is deliberately no parameter for it."""
        return self._write("POST", self._family(routed) + "/cancel", {"force": False}, ws_id)

    def decide(self, ws_id: str, approved: bool, feedback: Optional[str] = None,
               call_id: Optional[str] = None, cycle_id: Optional[str] = None, *, routed: bool = False) -> dict:
        """Approve (True) or deny (False) a pending approval cycle. ``always`` is
        hard-coded to false; there is deliberately no parameter for it."""
        if not isinstance(approved, bool):
            raise TurnstoneError("approved must be true or false.")
        body: Dict[str, Any] = {"approved": approved, "always": False}
        if feedback is not None and str(feedback).strip():
            if len(str(feedback)) > MAX_FEEDBACK:
                raise TurnstoneError(f"The feedback is too long (limit {MAX_FEEDBACK:,} characters).")
            body["feedback"] = str(feedback)
        if cycle_id:
            body["cycle_id"] = str(cycle_id)
        if call_id:
            body["call_id"] = str(call_id)
        return self._write("POST", self._family(routed) + "/approve", body, ws_id)

    def new_session(self, name: str, initial_message: str = "", persona: str = "",
                    model: str = "") -> dict:
        """Create a node session (``POST /cluster/workstreams/new``). The answer is
        ``{status, correlation_id, target_node}`` - the new id is not returned."""
        if not isinstance(name, str) or not name.strip():
            raise TurnstoneError("A session name is required.")
        if len(initial_message or "") > MAX_MESSAGE:
            raise TurnstoneError(f"The initial message is too long (limit {MAX_MESSAGE:,} characters).")
        body = {"name": name.strip(), "initial_message": initial_message or "",
                "persona": (persona or "").strip(), "model": (model or "").strip()}
        return self._write("POST", "/cluster/workstreams/new", body)

    def _write_hook(self, request: httpx.Request) -> None:
        """Second, independent body check for write calls (httpx request hook)."""
        if request.method == "GET":
            return
        try:
            body = json_module.loads(request.content.decode("utf-8") or "null")
        except (ValueError, UnicodeDecodeError):
            raise TurnstoneError(f"Blocked by the method guard: {request.method} {request.url.path} without a JSON body") from None
        check_write_body(request.url.path, body)
