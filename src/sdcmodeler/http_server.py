"""
``sdcmodeler mcp --http``: the same MCP server over Streamable HTTP, locked down by default (4.9.0), serving both
protocol eras: MCP 2026-07-28 statelessly, and the 2025-11-25 (or 2025-06-18) ``initialize`` handshake.

- It listens on 127.0.0.1. Listening on any other address needs ``--expose``; it then speaks plain HTTP, so put a
  TLS proxy in front of it.
- Every request carries its caller's SDCStudio API key (``Authorization: Token sdcstudio_build_...`` or ``Bearer ...``).
  The shape of every SDCStudio key is accepted: ``sdcstudio_build_``, ``sdcstudio_run_`` and the older ``sdcs_``
  (4.12.0). What a key may do is SDCStudio's answer, never read from the prefix: it refuses a run key on the REST API
  these tools call.
  The key is passed to SDCStudio for that request only; the environment's ``SDCSTUDIO_API_KEY`` is never used, and a
  build or translation follows only an estimate made with the same key.
- A request with an ``Origin`` header is served only when that origin is listed with ``--allow-origin``; any other
  (``null`` included) gets 403. CORS headers go only to a listed origin, never ``*``. On 127.0.0.1 the ``Host`` header
  must name the loopback address too, so a web page cannot reach the server through DNS rebinding.
- One endpoint, ``POST /mcp``, answering each request with one JSON object (no SSE stream: ``GET`` and ``DELETE`` get
  405). No session id is ever minted; an ``Mcp-Session-Id`` header is ignored.

Which era a request is in is read from that request alone (``check_era``): one that carries
``io.modelcontextprotocol/protocolVersion`` in its ``_meta``, or ``MCP-Protocol-Version: 2026-07-28``, follows
2026-07-28's rules (``server/discover``; the ``MCP-Protocol-Version``, ``Mcp-Method`` and ``Mcp-Name`` headers must match
the body; ``resultType`` and ``serverInfo`` on every result); any other is a 2025-11-25 request, as before. The era
decides only the protocol's shape. Every tool call goes through ``mcp_server._handle_request``, the same handlers and
the same estimate, key-limit and never-pay rules as stdio, so no rule can be skipped by choosing the other era. The
server asks a client for nothing (no elicitation, no tasks): a spending tool still takes the estimate_id that was shown.

Tools that write files (download_package, generate_app, add_supabase_kit, build_and_deliver) write on the machine
running this server, inside its ``--output-dir``. upload_ontology and replace_ontology read their file there, and
refuse when the server listens on a network address.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import socket
from collections import OrderedDict
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

from sdcmodeler import mcp_server
from sdcmodeler.client import SDCStudioClient

ENDPOINT = "/mcp"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
#: How long a run waits for its job before answering in_flight over HTTP: well under the 30 s an MCP client's HTTP
#: request may wait for its answer (the Python SDK's default), with the estimate and the build call before it.
DEFAULT_WAIT_SECONDS = 15.0
#: A request that stalls (a body never sent) frees its thread after this many seconds.
REQUEST_TIMEOUT_SECONDS = 30
#: Clients kept, one per key; the oldest is dropped first.
MAX_CLIENTS = 64
MAX_BODY_BYTES = 1_048_576
#: A named SDCStudio API key, the only kind accepted here: a build key, a run key, or one from before SDCStudio 4.34.0.
KEY_RE = re.compile(r"(?:sdcstudio_build_|sdcstudio_run_|sdcs_)[0-9a-f]{48}")
AUTH_RE = re.compile(r"(?i:token|bearer) (\S+)")
ORIGIN_RE = re.compile(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?|https?://\[[0-9A-Fa-f:.]+\](:\d{1,5})?")
ALLOWED_HEADERS = "Authorization, Content-Type, Accept, MCP-Protocol-Version, Mcp-Method, Mcp-Name"

#: The stateless revision; the handshake revisions stay mcp_server's (stdio negotiates only those).
MODERN = "2026-07-28"
LEGACY_VERSIONS = mcp_server.SUPPORTED_PROTOCOL_VERSIONS
SUPPORTED_VERSIONS = [MODERN, *reversed(LEGACY_VERSIONS)]
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
HEADER_MISMATCH, UNSUPPORTED_VERSION = -32020, -32022
#: Methods whose name or URI 2026-07-28 mirrors into Mcp-Name (only tools/call is served here).
NAMED = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
#: The 2026-07-28 methods served; anything else is 404 with -32601 (initialize and ping are gone in that revision).
MODERN_METHODS = frozenset({"server/discover", "tools/list", "tools/call"})
#: The tool list and instructions change only with an sdcmodeler release, and are the same for every key.
LIST_TTL_MS = 300_000
CACHE_SCOPE = "public"


class ConfigError(ValueError):
    """The server was asked to start in a way it refuses (a wildcard origin, a network address without --expose)."""


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_origins(origins: list[str]) -> frozenset[str]:
    """The allowed origins, exactly as a browser sends them (scheme://host[:port]); a wildcard or null is refused."""
    out = set()
    for origin in origins:
        if not ORIGIN_RE.fullmatch(origin or ""):
            raise ConfigError(f"--allow-origin takes an exact origin such as https://app.example.com, not {origin!r}.")
        out.add(origin.lower())
    return frozenset(out)


class Settings:
    def __init__(self, host: str, port: int, allow_origins: frozenset[str], expose: bool,
                 client_factory: Callable[[str], SDCStudioClient]):
        if not is_loopback(host) and not expose:
            raise ConfigError(f"Listening on {host} exposes the server to a network; pass --expose to mean it, "
                              "and put a TLS proxy in front (the server speaks plain HTTP).")
        self.host, self.port, self.allow_origins, self.expose = host, port, allow_origins, expose
        self.client_factory = client_factory
        self._clients: OrderedDict[str, SDCStudioClient] = OrderedDict()
        self._lock = threading.Lock()

    def client_for(self, key: str) -> tuple[str, SDCStudioClient]:
        """One client per key, each with its own connection pool and its own Authorization header."""
        key_id = hashlib.sha256(key.encode()).hexdigest()
        with self._lock:
            client = self._clients.get(key_id)
            if client is None:
                client = self._clients[key_id] = self.client_factory(key)
                while len(self._clients) > MAX_CLIENTS:
                    self._clients.popitem(last=False)
            else:
                self._clients.move_to_end(key_id)
            return key_id, client

    def host_allowed(self, host_header: str | None, port: int) -> bool:
        """On loopback, the Host header must name the loopback address (DNS rebinding); exposed, any Host passes."""
        if self.expose:
            return True
        if not host_header:
            return False
        host = urlsplit(f"//{host_header}").hostname or ""
        try:
            given_port = urlsplit(f"//{host_header}").port
        except ValueError:
            return False
        return is_loopback(host) and given_port in (None, port)


def _error_body(code: int, message: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}).encode()


# ---------------------------------------------------------------------------------------------- protocol eras

class RpcError(Exception):
    """A JSON-RPC error answered with its own HTTP status (400 for the 2026-07-28 transport's refusals)."""

    def __init__(self, code: int, message: str, status: int = 200, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.status, self.data = code, message, status, data


def server_info() -> dict:
    return {"name": mcp_server.SERVER_NAME, "version": mcp_server.SERVER_VERSION}


def _mismatch(name: str) -> RpcError:
    return RpcError(HEADER_MISMATCH, f"Header mismatch: {name} is missing or does not match the request body", 400)


def _unsupported(requested: Any) -> RpcError:
    return RpcError(UNSUPPORTED_VERSION, "Unsupported protocol version", 400,
                    {"supported": SUPPORTED_VERSIONS, "requested": str(requested)[:40]})


def decode_header(value: str | None) -> str | None:
    """A header value as sent, or decoded from the Base64 sentinel form ``=?base64?...?=``; None when undecodable."""
    if value is None or not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    try:
        return base64.b64decode(value[len("=?base64?"):-2], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def check_era(headers: Any, message: dict) -> tuple[str, dict]:
    """``(era, client capabilities)`` for one JSON-RPC request, read from that request alone, or raise RpcError.

    ``era`` is MODERN or "legacy". A legacy request's headers are not compared with its body (that revision does not
    ask it); no rule below the adapter keys on a header either way, only on the request's own key."""
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    header = headers.get("MCP-Protocol-Version")
    version = meta.get(VERSION_KEY)
    if version is None and header != MODERN:
        if message.get("method") == "server/discover":
            raise RpcError(-32602, f'server/discover needs _meta["{VERSION_KEY}"].', 400)
        if header is not None and header not in LEGACY_VERSIONS:
            raise _unsupported(header)
        return "legacy", {}
    if header is None or version is None or header != version:
        raise _mismatch("MCP-Protocol-Version")
    if version != MODERN:
        raise _unsupported(version)
    method = message.get("method")
    if headers.get("Mcp-Method") != method:
        raise _mismatch("Mcp-Method")
    if method in NAMED:
        name = params.get(NAMED[method])
        if not isinstance(name, str) or decode_header(headers.get("Mcp-Name")) != name:
            raise _mismatch("Mcp-Name")
    capabilities = meta.get(CAPABILITIES_KEY)
    if not isinstance(capabilities, dict):
        raise RpcError(-32602, f'The request needs _meta["{CAPABILITIES_KEY}"].', 400)
    return MODERN, capabilities


def _discover() -> dict:
    client = mcp_server.get_client()
    return {"supportedVersions": SUPPORTED_VERSIONS, "capabilities": {"tools": {"listChanged": False}},
            "instructions": mcp_server.instructions(client.base_url, bool(client.api_key)),
            "ttlMs": LIST_TTL_MS, "cacheScope": CACHE_SCOPE}


def dispatch_modern(message: dict, params: dict) -> dict:
    """One 2026-07-28 request: the method decided here, the work done by the same handlers as the handshake era."""
    method = message["method"]
    if method not in MODERN_METHODS:
        raise RpcError(-32601, f"Method not found: {method[:80]}", 404)
    if method == "server/discover":
        result = _discover()
    else:
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in mcp_server._tables(mcp_server.get_client())[1]:
                raise RpcError(-32602, f"Unknown tool: {str(name)[:80]}")
        response = mcp_server._handle_request(message)
        if response is None or "error" in response:   # never None for a request; an error passes through as it is
            err = (response or {}).get("error") or {"code": -32603, "message": "Internal error"}
            raise RpcError(err["code"], err["message"], data=err.get("data"))
        result = response["result"]
        if method == "tools/list":
            result = {**result, "ttlMs": LIST_TTL_MS, "cacheScope": CACHE_SCOPE}
    return {"resultType": "complete", **result, "_meta": {SERVER_INFO_KEY: server_info()}}


def make_handler(settings: Settings) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "sdcmodeler"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = REQUEST_TIMEOUT_SECONDS

        # ------------------------------------------------------------------ plumbing

        def log_message(self, format: str, *args: Any) -> None:   # the request line and status only, never headers
            sys.stderr.write(f"sdcmodeler mcp --http: {self.address_string()} {format % args}\n")

        def _send(self, status: int, body: bytes = b"", *, content_type: str = "application/json",
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            if not getattr(self, "_body_read", False) and (self.headers.get("Content-Length") not in (None, "0")
                                                           or self.headers.get("Transfer-Encoding")):
                # A refusal before the body was read: close, or the unread body would be taken for the next request.
                self.close_connection = True
                self.send_header("Connection", "close")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            origin = self.headers.get("Origin")
            if origin and origin.lower() in settings.allow_origins:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            if body:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _refuse(self, status: int, message: str, headers: dict[str, str] | None = None) -> None:
            self._send(status, _error_body(-32600 if status < 500 else -32603, message), headers=headers)

        def _gate(self) -> bool:
            """Path, Host and Origin, before anything else. True when the request may go on."""
            self._body_read = False   # one handler serves every request on a kept-alive connection
            if urlsplit(self.path).path != ENDPOINT:
                self._refuse(404, f"Not found: the MCP endpoint is {ENDPOINT}.")
                return False
            if not settings.host_allowed(self.headers.get("Host"), settings.port):
                self._refuse(403, "Forbidden: the Host header does not name this server.")
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin.lower() not in settings.allow_origins:
                self._refuse(403, "Forbidden: this Origin is not allowed (see --allow-origin).")
                return False
            return True

        # ------------------------------------------------------------------ methods

        def do_OPTIONS(self) -> None:   # a CORS preflight carries no key; only a listed origin gets an answer
            if not self._gate():
                return
            if self.headers.get("Origin") is None:
                self._send(204, headers={"Allow": "POST, OPTIONS"})
                return
            self._send(204, headers={"Access-Control-Allow-Methods": "POST, OPTIONS",
                                     "Access-Control-Allow-Headers": ALLOWED_HEADERS,
                                     "Access-Control-Max-Age": "600"})

        def do_GET(self) -> None:   # no SSE stream is offered
            if self._gate():
                self._refuse(405, "Method not allowed: this server answers POST only (no SSE stream).",
                             {"Allow": "POST, OPTIONS"})

        do_DELETE = do_PUT = do_PATCH = do_GET

        def do_POST(self) -> None:
            if not self._gate():
                return
            match = AUTH_RE.fullmatch(self.headers.get("Authorization") or "")
            if not match or not KEY_RE.fullmatch(match.group(1)):
                self._refuse(401, "Unauthorized: send your SDCStudio API key as Authorization: Token sdcstudio_build_... "
                                  "(an older sdcs_... key works too).",
                             {"WWW-Authenticate": 'Token realm="sdcmodeler", Bearer realm="sdcmodeler"'})
                return
            if self.headers.get("Transfer-Encoding"):
                self._refuse(411, "Length required: send the body with Content-Length, not chunked.")
                return
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type != "application/json":
                self._refuse(415, "Unsupported media type: send application/json.")
                return
            try:
                length = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                length = -1
            if length < 0:
                self._refuse(411, "Length required.")
                return
            if length > MAX_BODY_BYTES:
                self._refuse(413, f"The body is larger than {MAX_BODY_BYTES} bytes.")
                return
            raw = self.rfile.read(length)
            self._body_read = True
            try:
                message = json.loads(raw or b"null")
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._send(400, json.dumps(mcp_server._jsonrpc_error(None, -32700, f"Parse error: {exc}")).encode())
                return
            if not isinstance(message, dict):
                self._refuse(400, "The body must be one JSON-RPC message (an object; no batches).")
                return

            if "id" not in message or ("method" not in message and ("result" in message or "error" in message)):
                # A notification, or a response to us (this server asks for nothing): accepted, no body, and nothing
                # runs, so no tool can be reached without a request id and, in 2026-07-28, its checked headers.
                self._send(202)
                return
            req_id = message.get("id")
            req_id = req_id if isinstance(req_id, (str, int)) and not isinstance(req_id, bool) else None
            era = "legacy"
            if isinstance(message.get("method"), str):   # which era is this request in?
                try:
                    era, _capabilities = check_era(self.headers, message)
                except RpcError as exc:
                    self._send_error(req_id, exc)
                    return

            key_id, client = settings.client_for(match.group(1))
            client_token = mcp_server._request_client.set(client)
            key_token = mcp_server._request_key_id.set(key_id)
            status = 200
            try:
                if era == MODERN:
                    params = message.get("params") or {}
                    if not isinstance(params, dict):
                        raise RpcError(-32602, "Invalid params: params must be an object", 400)
                    response = mcp_server._jsonrpc_response(message["id"], dispatch_modern(message, params))
                else:
                    response = mcp_server._handle_request(message)
            except RpcError as exc:
                response, status = self._error(req_id, exc), exc.status
            except Exception as exc:   # never drop the connection unanswered: a caller would retry a spending call
                sys.stderr.write(f"sdcmodeler mcp --http: {type(exc).__name__} while serving a request\n")
                response = mcp_server._jsonrpc_error(message.get("id"), -32603,
                                                     "Internal error: the call did not complete. Check job_status or "
                                                     "the wallet before calling again; do not repeat a build blindly.")
            finally:
                mcp_server._request_client.reset(client_token)
                mcp_server._request_key_id.reset(key_token)
            if response is None:   # a notification's method sent with an id: nothing to answer
                self._send(202)
                return
            self._send(status, json.dumps(response, default=str).encode())

        @staticmethod
        def _error(req_id: Any, exc: RpcError) -> dict:
            return mcp_server._jsonrpc_error(req_id, exc.code, exc.message, exc.data)

        def _send_error(self, req_id: Any, exc: RpcError) -> None:
            self._send(exc.status, json.dumps(self._error(req_id, exc)).encode())

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that hangs up is not an error worth a traceback; anything else is reported in one line."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        sys.stderr.write(f"sdcmodeler mcp --http: error serving {client_address[0]}: {type(exc).__name__}\n")


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *, allow_origins: list[str] | None = None,
          expose: bool = False, base_url: str | None = None, wait_seconds: float = DEFAULT_WAIT_SECONDS,
          client_factory: Callable[[str], SDCStudioClient] | None = None) -> ThreadingHTTPServer:
    """Build the server (not yet serving). Raises ConfigError for a start it refuses."""
    settings = Settings(host, port, check_origins(allow_origins or []), expose,
                        client_factory or (lambda key: SDCStudioClient(base_url=base_url, api_key=key, billing=True)))
    mcp_server._http_mode = True
    mcp_server._exposed = not is_loopback(host)
    mcp_server._wait_timeout = float(wait_seconds)
    server_class = _Server
    if ":" in host.strip("[]"):
        server_class = type("_Server6", (_Server,), {"address_family": socket.AF_INET6})
    httpd = server_class((host.strip("[]"), port), make_handler(settings))
    settings.port = httpd.server_address[1]   # port 0 picks a free one
    return httpd
