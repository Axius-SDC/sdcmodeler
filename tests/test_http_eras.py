"""sdcmodeler mcp --http in both protocol eras: 2026-07-28 statelessly, 2025-11-25 by its handshake, one policy below."""
import base64
import json

import pytest

from sdcmodeler import http_server, mcp_server
from tests.conftest import DEFAULT_PROJECT, KEY
from tests.test_http import INIT, KEY_B, TREE, post, served  # noqa: F401  (served is a fixture)

MODERN = "2026-07-28"
META = {"io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {}}
SERVER_INFO = "io.modelcontextprotocol/serverInfo"


def modern(method, params=None, id=1, meta=META):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": {**(params or {}), "_meta": meta}}


def headers_for(body, **extra):
    out = {"MCP-Protocol-Version": MODERN, "Mcp-Method": body["method"]}
    name = (body.get("params") or {}).get("name")
    if body["method"] == "tools/call" and isinstance(name, str):
        out["Mcp-Name"] = name
    out.update(extra)
    return {k: v for k, v in out.items() if v is not None}


def send(client, body, key=KEY, **extra):
    return post(client, body, key=key, **headers_for(body, **extra))


def call(name, arguments, id=2):
    return modern("tools/call", {"name": name, "arguments": arguments}, id=id)


def legacy_call(name, arguments, id=2):
    return {"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def text_of(result):
    return json.loads(result["content"][0]["text"])


# ------------------------------------------------------------------------------------------- 2026-07-28 methods

def test_server_discover(served):
    client, _ = served()
    r = send(client, modern("server/discover"))
    assert r.status_code == 200 and "mcp-session-id" not in r.headers
    body = r.json()
    assert body["id"] == 1
    res = body["result"]
    assert res["resultType"] == "complete"
    assert res["supportedVersions"] == [MODERN, "2025-11-25", "2025-06-18"]
    assert res["capabilities"] == {"tools": {"listChanged": False}}
    assert "A key is configured" in res["instructions"]
    assert res["ttlMs"] > 0 and res["cacheScope"] == "public"
    assert res["_meta"][SERVER_INFO]["name"] == "sdcmodeler" and res["_meta"][SERVER_INFO]["version"]


def test_tools_list_in_both_eras_is_the_same_list(served):
    client, _ = served()
    new = send(client, modern("tools/list")).json()["result"]
    old = post(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]
    assert new["tools"] == old["tools"] and {t["name"] for t in new["tools"]} == set(mcp_server.TOOL_HANDLERS)
    assert new["resultType"] == "complete" and new["ttlMs"] == http_server.LIST_TTL_MS and new["cacheScope"] == "public"
    assert SERVER_INFO in new["_meta"]
    assert set(old) == {"tools"}   # the handshake era's answer is unchanged


def test_tools_call_in_both_eras(served, fake):
    client, _ = served()
    new = send(client, call("search_components", {"query": "x"})).json()["result"]
    old = post(client, legacy_call("search_components", {"query": "x"})).json()["result"]
    assert new["resultType"] == "complete" and SERVER_INFO in new["_meta"]
    assert text_of(new) == text_of(old) and "resultType" not in old and "_meta" not in old
    assert [c.headers["Authorization"] for c in fake.calls[-2:]] == [f"Token {KEY}"] * 2


def test_a_tool_error_is_a_complete_result_with_is_error(served):
    client, _ = served()
    r = send(client, call("build_model", {"title": "Vitals", "tree": TREE}))
    res = r.json()["result"]
    assert r.status_code == 200 and res["resultType"] == "complete" and res["isError"] is True


def test_an_unknown_tool_is_invalid_params_in_2026_and_unchanged_in_2025(served):
    client, _ = served()
    r = send(client, call("no_such_tool", {}))
    assert r.status_code == 200 and r.json()["error"]["code"] == -32602 and r.json()["id"] == 2
    r = post(client, legacy_call("no_such_tool", {}))
    assert r.status_code == 200 and r.json()["error"]["code"] == -32601


@pytest.mark.parametrize("method", ["initialize", "ping", "resources/list", "prompts/list", "tasks/get", "nope"])
def test_an_unknown_method_is_404_in_2026(served, method):
    client, _ = served()
    r = send(client, modern(method, {"protocolVersion": "2025-11-25"} if method == "initialize" else None))
    assert r.status_code == 404 and r.json()["error"]["code"] == -32601 and r.json()["id"] == 1


def test_the_handshake_era_still_works(served):
    client, _ = served()
    r = post(client, INIT, **{"MCP-Protocol-Version": "2025-11-25"})
    assert r.status_code == 200 and r.json()["result"]["protocolVersion"] == "2025-11-25"
    assert post(client, {"jsonrpc": "2.0", "id": 3, "method": "ping"}).json()["result"] == {}
    r = post(client, {"jsonrpc": "2.0", "id": 4, "method": "nope"})
    assert r.status_code == 200 and r.json()["error"]["code"] == -32601   # 404 is the new era's rule only
    r = post(client, {"jsonrpc": "2.0", "id": 5, "method": "server/discover"})
    assert r.status_code == 400 and r.json()["error"]["code"] == -32602


# ------------------------------------------------------------------------------------------- header checks

@pytest.mark.parametrize("extra", [
    {"MCP-Protocol-Version": None},
    {"MCP-Protocol-Version": "2025-11-25"},
    {"Mcp-Method": None},
    {"Mcp-Method": "tools/list"},
    {"Mcp-Name": None},
    {"Mcp-Name": "wallet"},
    {"Mcp-Name": "=?base64?not base64!?="},
    {"Mcp-Name": "=?base64?" + base64.b64encode(b"wallet").decode() + "?="},
])
def test_a_header_that_is_missing_or_does_not_match_the_body_is_refused(served, fake, extra):
    client, _ = served()
    r = send(client, call("search_components", {"query": "x"}), **extra)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32020 and r.json()["id"] == 2
    assert fake.calls == []


def test_a_base64_sentinel_name_is_decoded(served):
    client, _ = served()
    encoded = "=?base64?" + base64.b64encode(b"search_components").decode() + "?="
    r = send(client, call("search_components", {"query": "x"}), **{"Mcp-Name": encoded})
    assert r.status_code == 200 and r.json()["result"]["resultType"] == "complete"


def test_the_2026_header_without_meta_is_a_mismatch(served):
    client, _ = served()
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
             **{"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"})
    assert r.status_code == 400 and r.json()["error"]["code"] == -32020


def test_an_unsupported_version_lists_the_supported_ones(served):
    client, _ = served()
    meta = {**META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}
    r = send(client, modern("tools/list", meta=meta), **{"MCP-Protocol-Version": "1900-01-01"})
    err = r.json()["error"]
    assert r.status_code == 400 and err["code"] == -32022
    assert err["data"] == {"supported": [MODERN, "2025-11-25", "2025-06-18"], "requested": "1900-01-01"}
    r = post(client, INIT, **{"MCP-Protocol-Version": "1999-01-01"})   # the handshake era's header, unknown
    assert r.status_code == 400 and r.json()["error"]["code"] == -32022 and r.json()["id"] == 1


def test_missing_client_capabilities_are_invalid_params(served):
    client, _ = served()
    meta = {k: v for k, v in META.items() if k != "io.modelcontextprotocol/clientCapabilities"}
    r = send(client, modern("tools/list", meta=meta))
    assert r.status_code == 400 and r.json()["error"]["code"] == -32602


def test_the_key_is_checked_before_the_era(served):
    client, _ = served()
    r = send(client, modern("server/discover"), key=None)
    assert r.status_code == 401
    r = send(client, modern("server/discover"), key=None, Authorization="Token sdcs_short")
    assert r.status_code == 401


def test_origin_is_checked_in_the_new_era_and_its_headers_pass_preflight(served):
    client, _ = served(allow_origins=["https://app.example.com"])
    assert send(client, modern("tools/list"), Origin="https://evil.example").status_code == 403
    assert send(client, modern("tools/list"), Origin="https://app.example.com").status_code == 200
    pre = client.options("/mcp", headers={"Origin": "https://app.example.com", "Access-Control-Request-Method": "POST"})
    allowed = pre.headers["access-control-allow-headers"]
    assert "Mcp-Method" in allowed and "Mcp-Name" in allowed and "*" not in allowed


def test_no_session_and_no_stream(served):
    client, _ = served()
    r = send(client, modern("tools/list"), **{"Mcp-Session-Id": "abc"})
    assert r.status_code == 200 and "mcp-session-id" not in r.headers
    assert client.get("/mcp", headers={"MCP-Protocol-Version": MODERN}).status_code == 405
    assert client.delete("/mcp", headers={"Mcp-Session-Id": "abc"}).status_code == 405


def test_a_notification_runs_nothing(served, fake):
    client, _ = served()
    r = post(client, {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "search_components",
                                                                             "arguments": {"query": "x"}}})
    assert r.status_code == 202 and r.content == b"" and fake.calls == []


# ------------------------------------------------------------------------------------------- one policy

def test_an_estimate_from_either_era_binds_the_build_in_the_other_to_the_same_key(served, fake):
    client, _ = served()
    est = text_of(post(client, legacy_call("estimate_model", {"title": "Vitals", "tree": TREE})).json()["result"])
    build = {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "project": DEFAULT_PROJECT}
    refused = send(client, call("build_model", build), key=KEY_B).json()["result"]
    assert refused["isError"] and "needs the estimate_id" in refused["content"][0]["text"]
    assert not [c for c in fake.calls if c.url.path == "/api/v1/dmgen/assemble/"]
    built = send(client, call("build_model", build)).json()["result"]
    assert not built.get("isError") and text_of(built)["ct_id"] == "m1"

    est = text_of(send(client, call("estimate_model", {"title": "Vitals", "tree": TREE})).json()["result"])
    refused = post(client, legacy_call("build_model", {**build, "estimate_id": est["estimate_id"]}), key=KEY_B).json()
    assert refused["result"]["isError"] and "needs the estimate_id" in refused["result"]["content"][0]["text"]


def test_a_build_without_the_shown_estimate_is_refused_in_both_eras(served, fake):
    client, _ = served()
    args = {"title": "Vitals", "tree": TREE, "project": DEFAULT_PROJECT}
    for answer in (send(client, call("build_model", args)), post(client, legacy_call("build_model", args))):
        result = answer.json()["result"]
        assert result["isError"] and "`estimate_id` is required" in result["content"][0]["text"]
    assert not [c for c in fake.calls if c.url.path == "/api/v1/dmgen/assemble/"]


def test_a_build_without_a_confirmed_project_is_refused_in_both_eras(served, fake):
    client, _ = served()
    est = text_of(send(client, call("estimate_model", {"title": "Vitals", "tree": TREE})).json()["result"])
    args = {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE}
    for answer in (send(client, call("build_model", args)), post(client, legacy_call("build_model", args))):
        result = answer.json()["result"]
        assert result["isError"] and "Send project" in result["content"][0]["text"]
    assert not [c for c in fake.calls if c.url.path == "/api/v1/dmgen/assemble/"]


def test_a_server_open_to_a_network_reads_no_file_in_either_era(served, fake, tmp_path, monkeypatch):
    client, _ = served()
    monkeypatch.setattr(mcp_server, "_exposed", True)
    (tmp_path / "terms.ttl").write_text("<https://example.com/a> <https://example.com/b> <https://example.com/c> .")
    args = {"file": "terms.ttl", "name": "Terms", "project": DEFAULT_PROJECT}
    for answer in (send(client, call("upload_ontology", args)), post(client, legacy_call("upload_ontology", args))):
        result = answer.json()["result"]
        assert result["isError"] and "does not read files" in result["content"][0]["text"]
    assert fake.calls == []


@pytest.mark.parametrize("value, decoded", [
    ("plain", "plain"), (None, None), ("=?base64?" + base64.b64encode("ação".encode()).decode() + "?=", "ação"),
    ("=?base64?%%%?=", None), ("=?BASE64?eA==?=", "=?BASE64?eA==?="),
])
def test_decode_header(value, decoded):
    assert http_server.decode_header(value) == decoded
