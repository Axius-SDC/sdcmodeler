"""
``sdcmodeler mcp --http``: the same MCP server over Streamable HTTP (MCP 2025-11-25), locked down by default (4.9.0).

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
- One endpoint, ``POST /mcp``, answering each request with one JSON object (no SSE stream: ``GET`` gets 405).

Tools that write files (download_package, generate_app, add_supabase_kit, build_and_deliver) write on the machine
running this server, inside its ``--output-dir``. upload_ontology and replace_ontology read their file there, and
refuse when the server listens on a network address.
"""
from __future__ import annotations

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
ALLOWED_HEADERS = "Authorization, Content-Type, Accept, MCP-Protocol-Version"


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
            version = self.headers.get("MCP-Protocol-Version")
            if version is not None and version not in mcp_server.SUPPORTED_PROTOCOL_VERSIONS:
                self._refuse(400, f"Unsupported MCP-Protocol-Version {version[:40]!r}; this server speaks "
                                  + ", ".join(mcp_server.SUPPORTED_PROTOCOL_VERSIONS) + ".")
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

            key_id, client = settings.client_for(match.group(1))
            client_token = mcp_server._request_client.set(client)
            key_token = mcp_server._request_key_id.set(key_id)
            try:
                response = mcp_server._handle_request(message)
            except Exception as exc:   # never drop the connection unanswered: a caller would retry a spending call
                sys.stderr.write(f"sdcmodeler mcp --http: {type(exc).__name__} while serving a request\n")
                response = mcp_server._jsonrpc_error(message.get("id"), -32603,
                                                     "Internal error: the call did not complete. Check job_status or "
                                                     "the wallet before calling again; do not repeat a build blindly.")
            finally:
                mcp_server._request_client.reset(client_token)
                mcp_server._request_key_id.reset(key_token)
            if response is None or ("method" not in message and ("result" in message or "error" in message)):
                self._send(202)   # a notification, or a response to us: accepted, no body
                return
            self._send(200, json.dumps(response, default=str).encode())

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
