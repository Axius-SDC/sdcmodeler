"""sdcmodeler mcp --http: Streamable HTTP, locked down by default (4.9.0). Every test runs a real server on a free port."""
import json
import threading

import httpx
import pytest

from sdcmodeler import http_server, mcp_server
from sdcmodeler.pricing import estimate_tree
from tests.conftest import BASE, BUILD_KEY, KEY, RUN_KEY

KEY_B = "sdcs_" + "b" * 48
TREE = {"label": "Vitals", "components": [{"ct_id": "abc123abc123abc123abc123"}], "clusters": []}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}


def tool(name, arguments, id=2):
    from tests.conftest import confirmed
    arguments = confirmed(name, arguments)
    return {"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


@pytest.fixture
def served(fake, tmp_path, monkeypatch):
    """A running server whose clients talk to the fake SDCStudio; the environment holds a key it must never use."""
    monkeypatch.setenv("SDCSTUDIO_API_KEY", "sdcs_" + "e" * 48)
    fake.on("GET", "/api/v1/catalog/components/", body={"count": 0, "results": []})

    def server_estimate(request):
        body = json.loads(request.content)
        local = estimate_tree(body["data"], body["title"])
        return {**local, "wallet": {"balance_credits": 10000, "can_pay": True},
                "key": {"remaining_credits": 5000, "within_limit": True}}

    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server_estimate)
    fake.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1", "published": True, "generated": True})
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": []})
    mcp_server._output_dir = tmp_path
    servers = []

    def start(**kwargs):
        httpd = http_server.serve("127.0.0.1", 0, client_factory=lambda key: fake.client(api_key=key), **kwargs)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        port = httpd.server_address[1]
        return httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10), port

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()
    mcp_server._http_mode = False
    mcp_server._wait_timeout = 900.0
    mcp_server._estimates.clear()


def post(client, body, key=KEY, **headers):
    if key is not None:
        headers.setdefault("Authorization", f"Token {key}")
    return client.post("/mcp", content=json.dumps(body), headers={"Content-Type": "application/json", **headers})


def result_of(response):
    r = response.json()["result"]
    return json.loads(r["content"][0]["text"]), r.get("isError")


def test_without_a_key_nothing_runs_and_the_environments_key_is_never_used(served, fake):
    client, _ = served()
    for headers in ({}, {"Authorization": "Token " + "a" * 40}, {"Authorization": "Basic x"}, {"Authorization": "Token"}):
        r = client.post("/mcp", content=json.dumps(INIT), headers={"Content-Type": "application/json", **headers})
        assert r.status_code == 401 and "WWW-Authenticate" in r.headers
    assert fake.calls == []
    with pytest.raises(RuntimeError, match="No API key"):
        mcp_server.get_client()


def test_a_key_initializes_and_calls_upstream_with_that_key(served, fake):
    client, _ = served()
    r = post(client, INIT)
    assert r.status_code == 200 and r.headers["content-type"] == "application/json"
    assert r.json()["result"]["protocolVersion"] == "2025-11-25" and "A key is configured" in r.json()["result"]["instructions"]
    r = post(client, tool("search_components", {"query": "x"}), key=KEY_B, **{"Authorization": f"Bearer {KEY_B}"})
    assert r.status_code == 200 and fake.calls[-1].headers["Authorization"] == f"Token {KEY_B}"
    post(client, tool("search_components", {"query": "x"}))
    assert fake.calls[-1].headers["Authorization"] == f"Token {KEY}"


def test_a_build_follows_only_an_estimate_made_with_the_same_key(served, fake):
    client, _ = served()
    est, _ = result_of(post(client, tool("estimate_model", {"title": "Vitals", "tree": TREE})))
    refused = post(client, tool("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE}),
                   key=KEY_B).json()["result"]
    assert refused["isError"] and "needs the estimate_id" in refused["content"][0]["text"]
    assert not [c for c in fake.calls if c.url.path == "/api/v1/dmgen/assemble/"]
    built, is_error = result_of(post(client, tool("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})))
    assert not is_error and built["ct_id"] == "m1"


def test_origin_is_checked_and_cors_goes_only_to_a_listed_origin(served):
    client, _ = served(allow_origins=["https://app.example.com"])
    for origin in ("https://evil.example", "null", "https://app.example.com.evil.example"):
        r = post(client, INIT, Origin=origin)
        assert r.status_code == 403 and "access-control-allow-origin" not in r.headers
    r = post(client, INIT, Origin="https://app.example.com")
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "https://app.example.com"
    assert r.headers["vary"] == "Origin"
    pre = client.options("/mcp", headers={"Origin": "https://app.example.com", "Access-Control-Request-Method": "POST"})
    assert pre.status_code == 204 and "Authorization" in pre.headers["access-control-allow-headers"]
    assert client.options("/mcp", headers={"Origin": "https://evil.example"}).status_code == 403
    assert all("*" not in v for r in (pre,) for v in r.headers.values() if v)


def test_no_origin_is_allowed_by_default(served):
    client, _ = served()
    assert post(client, INIT, Origin="http://localhost:3000").status_code == 403
    assert post(client, INIT).status_code == 200   # no Origin: a local client, not a browser


def test_a_host_that_is_not_loopback_is_refused(served):
    client, port = served()
    assert post(client, INIT, Host=f"evil.example:{port}").status_code == 403
    assert post(client, INIT, Host=f"localhost:{port}").status_code == 200
    assert post(client, INIT, Host="127.0.0.1:1").status_code == 403


def test_the_transport_rules(served):
    client, _ = served()
    assert client.get("/mcp").status_code == 405 and client.get("/mcp").headers["allow"] == "POST, OPTIONS"
    assert client.delete("/mcp").status_code == 405
    assert client.post("/other", content="{}", headers={"Authorization": f"Token {KEY}"}).status_code == 404
    note = post(client, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202 and note.content == b""
    assert post(client, INIT, **{"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert post(client, INIT, **{"MCP-Protocol-Version": "2025-06-18"}).status_code == 200
    assert post(client, [INIT]).status_code == 400   # no batches
    assert client.post("/mcp", content=json.dumps(INIT), headers={"Authorization": f"Token {KEY}", "Content-Type": "text/plain"}).status_code == 415
    big = {"jsonrpc": "2.0", "id": 1, "method": "x", "params": {"pad": "x" * (http_server.MAX_BODY_BYTES + 1)}}
    assert post(client, big).status_code == 413
    assert client.post("/mcp", content="{nope", headers={"Authorization": f"Token {KEY}", "Content-Type": "application/json"}).status_code == 400


def test_the_key_never_appears_in_a_response_or_the_log(served, capsys):
    client, _ = served()
    texts = [post(client, INIT).text, post(client, tool("search_components", {"query": "x"})).text,
             post(client, INIT, key=None, Authorization=f"Token {KEY}x").text]
    err = capsys.readouterr().err
    assert all(KEY not in t for t in texts) and KEY not in err and "POST /mcp" in err


def test_a_run_that_outlasts_the_wait_answers_in_flight(served, fake):
    from tests.test_deliver_server import REUSE_TREE, new_server
    new_server(fake, auto_spend=True)
    fake.on("POST", "/api/v1/dmgen/assemble/", status=202, body={"status": "processing", "job_ct_id": "j1"})
    fake.on("GET", "/api/v1/jobs/j1/", body={"ct_id": "j1", "status": "running", "step": "modeling"})
    client, _ = served(wait_seconds=0.5)
    out, is_error = result_of(post(client, tool("build_and_deliver", {"title": "Vitals", "tree": REUSE_TREE, "deliver": ["package"]})))
    assert not is_error and out["status"] == "in_flight" and out["job_ct_id"] == "j1" and "Do not build again" in out["next"]


def test_an_unexpected_failure_is_answered_never_dropped(served, fake):
    def boom(request):
        raise httpx.ReadTimeout("upstream stalled")
    fake.on("GET", "/api/v1/catalog/components/", body=boom)
    client, _ = served()
    r = post(client, tool("search_components", {"query": "x"}))
    assert r.status_code == 200 and r.json()["result"]["isError"] and "ReadTimeout" in r.text
    assert "upstream stalled" not in r.text
    # Outside a tool call, a failure is still answered: a JSON-RPC internal error, never a dropped connection.
    original = mcp_server._handle_request
    mcp_server._handle_request = lambda message: (_ for _ in ()).throw(RuntimeError("secret detail"))
    try:
        r = post(client, INIT)
    finally:
        mcp_server._handle_request = original
    assert r.status_code == 200 and r.json()["error"]["code"] == -32603 and "secret detail" not in r.text


def test_two_keys_at_once_each_reach_sdcstudio_with_their_own(served, fake):
    release = threading.Event()
    seen = []

    def search(request):
        seen.append(request.headers["Authorization"])
        if request.headers["Authorization"] == f"Token {KEY}":
            release.wait(5)   # key A is held while key B is served
        return {"count": 0, "results": []}

    fake.on("GET", "/api/v1/catalog/components/", body=search)
    client, port = served()
    other = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10)
    first = threading.Thread(target=lambda: post(client, tool("search_components", {"query": "a"})))
    first.start()
    while not seen:
        threading.Event().wait(0.01)
    assert post(other, tool("search_components", {"query": "b"}), key=KEY_B).status_code == 200
    release.set()
    first.join(5)
    assert seen == [f"Token {KEY}", f"Token {KEY_B}"]


def test_a_chunked_body_is_refused_and_the_connection_closed(served):
    import socket
    _, port = served()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        body = json.dumps(INIT).encode()
        sock.sendall(b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                     + f"Authorization: Token {KEY}\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
                     + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
        answer = b""
        while chunk := sock.recv(4096):
            answer += chunk
    assert answer.startswith(b"HTTP/1.1 411") and answer.count(b"HTTP/1.1") == 1 and b"Connection: close" in answer


def test_ipv6_loopback_listens():
    httpd = http_server.serve("::1", 0)
    try:
        assert httpd.server_address[0] == "::1"
    finally:
        httpd.server_close()
        mcp_server._http_mode = False


@pytest.mark.parametrize("kwargs, message", [
    ({"host": "0.0.0.0"}, "--expose"), ({"host": "192.168.1.10"}, "--expose"),
    ({"allow_origins": ["*"]}, "exact origin"), ({"allow_origins": ["null"]}, "exact origin"),
    ({"allow_origins": ["https://a.example/path"]}, "exact origin"),
])
def test_refused_starts(kwargs, message):
    with pytest.raises(http_server.ConfigError, match=message):
        http_server.serve(**{"host": "127.0.0.1", "port": 0, **kwargs})
    mcp_server._http_mode = False


def test_loopback_is_decided_by_address():
    assert all(http_server.is_loopback(h) for h in ("127.0.0.1", "127.5.0.1", "::1", "[::1]", "localhost"))
    assert not any(http_server.is_loopback(h) for h in ("0.0.0.0", "::", "10.0.0.1", "example.com", "localhost.evil.example"))


def test_the_cli_refuses_http_options_without_http_and_a_network_bind_without_expose():
    with pytest.raises(SystemExit):
        mcp_server.main(["--port", "9000"])
    with pytest.raises(SystemExit):
        mcp_server.main(["--http", "--host", "0.0.0.0", "--port", "0"])
    mcp_server._http_mode = False


@pytest.mark.parametrize("key", [KEY, BUILD_KEY, RUN_KEY])
@pytest.mark.parametrize("scheme", ["Token", "Bearer"])
def test_every_sdcstudio_key_type_is_accepted_and_passed_on(served, fake, key, scheme):
    client, _ = served()
    r = post(client, tool("search_components", {"query": "x"}), key=None, Authorization=f"{scheme} {key}")
    assert r.status_code == 200 and "isError" not in r.json()["result"]
    assert fake.calls[-1].headers["authorization"] == f"Token {key}"


@pytest.mark.parametrize("key", [
    "sdcstudio_dev_" + "a" * 48, "sdcstudio_" + "a" * 48, "sdcstudio_build_" + "a" * 47, "sdcstudio_run_" + "a" * 49,
    "sdcstudio_build_" + "A" * 48, "x" + BUILD_KEY, "a" * 40,
])
def test_any_other_key_shape_is_refused_and_the_answer_shows_the_new_one(served, fake, key):
    client, _ = served()
    r = post(client, INIT, key=key)
    assert r.status_code == 401 and "sdcstudio_build_" in r.json()["error"]["message"]
    assert fake.calls == []
