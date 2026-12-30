"""An SDCStudio that does not bill (SDCSTUDIO_BILLING=false): the client and the MCP server against a fake one.

With the guards that keep the billed server exactly as it was and keep every price out of the no-billing one.
"""
import json
from pathlib import Path

import httpx
import pytest

from sdcmodeler import mcp_server as server
from sdcmodeler.client import (
    ConfigurationError,
    LicenseRefused,
    SDCStudioClient,
    SDCStudioError,
    billing_setting,
    unbilled_local_estimate,
)
from sdcmodeler.manifest import (
    NO_BILLING_TOOLS,
    TOOLS,
    instructions,
    manifest_hash,
    no_billing_instructions,
)

URL = "https://install.example.internal"
KEY = "sdcs_" + "a" * 48
TREE = {"label": "Root", "components": [{"ct_id": "c1"}, {"label": "Pulse", "data_type": "XdCount"}], "clusters": []}
MONEY = ("credit", "wallet", "price", "charge", "cost", "fund", "402", "spend", "$")


class FakeInstall:
    """Answers the routes the no-billing mode uses, the way an SDCStudio that does not bill does, and records posts."""

    def __init__(self):
        self.posts = []
        self.license = None
        self.priced = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if self.license:
            return httpx.Response(403, json={"error": "License expired.", "error_type": self.license})
        if request.method == "POST":
            self.posts.append((path, json.loads(request.content or b"{}")))
        if path == "/api/v1/dmgen/assemble/estimate/":
            body = json.loads(request.content)
            est = unbilled_local_estimate(body["data"], body["title"])
            est.pop("source")
            est["key"] = {"scopes": ["build", "read"], "expires_at": None}
            if self.priced:   # a deployment that bills, reached with the setting wrong
                est.pop("billing")
                est["total_credits"] = 700
            if any(c.get("ct_id") == "missing" for c in body["data"].get("components", [])):
                est["problems"] = [{"path": "data.components[0]", "ct_id": "missing",
                                    "reason": "Component not found or not published"}]
            return httpx.Response(200, json=est)
        if path == "/api/v1/dmgen/assemble/":
            return httpx.Response(202, json={"status": "processing", "job_ct_id": "job1", "job_url": "/api/v1/jobs/job1/",
                                             "new_components": 1, "billing": "none"})
        if path == "/api/v1/auth/modeler/":
            return httpx.Response(200, json={"project_ct_id": "p-default", "projects": []})
        if path == "/api/v1/auth/api-tokens/":
            return httpx.Response(200, json={"tokens": [{"prefix": KEY[:12], "name": "agent", "scopes": ["read", "build"],
                                                         "expires_at": None, "status": "active"}], "max_active": 25})
        if path == "/api/v1/jobs/job1/":
            return httpx.Response(200, json={"ct_id": "job1", "status": "completed", "result": {"dm_ct_id": "dm1"}})
        return httpx.Response(404, json={"error": "not here"})


@pytest.fixture
def install(monkeypatch, tmp_path):
    monkeypatch.delenv("SDCSTUDIO_BILLING", raising=False)
    fake = FakeInstall()
    http = httpx.Client(base_url=URL, transport=httpx.MockTransport(fake), headers={"Authorization": f"Token {KEY}"})
    client = SDCStudioClient(URL, KEY, http=http, billing=False)
    server.configure(client, output_dir=tmp_path)
    yield fake, client
    server._client = None


def call(name, arguments=None, req_id=1):
    response = server._handle_request({"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                                       "params": {"name": name, "arguments": arguments or {}}})
    return response["result"]


def payload(result):
    return json.loads(result["content"][0]["text"])


def tools_listed():
    return server._handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]


# ---------------------------------------------------------------- the setting

@pytest.mark.parametrize("value, billing", [(None, True), ("", True), ("true", True), ("TRUE", True), ("1", True),
                                            ("false", False), (" False ", False), ("0", False), ("no", False)])
def test_the_setting(value, billing):
    assert billing_setting(value) is billing


@pytest.mark.parametrize("value", ["off", "flase", "none", "2"])
def test_an_unrecognised_setting_is_refused_never_read_as_off(value):
    with pytest.raises(ConfigurationError):
        billing_setting(value)


def test_with_billing_off_the_url_is_required(monkeypatch):
    monkeypatch.delenv("SDCSTUDIO_URL", raising=False)
    monkeypatch.setenv("SDCSTUDIO_BILLING", "false")
    with pytest.raises(ConfigurationError, match="SDCSTUDIO_URL"):
        SDCStudioClient(api_key=KEY)


def test_billing_on_keeps_the_default_url(monkeypatch):
    monkeypatch.delenv("SDCSTUDIO_URL", raising=False)
    monkeypatch.delenv("SDCSTUDIO_BILLING", raising=False)
    c = SDCStudioClient(api_key=KEY)
    assert c.billing is True and c.base_url == "https://sdcstudio.axius-sdc.com"


def test_the_environment_turns_it_off(monkeypatch):
    monkeypatch.setenv("SDCSTUDIO_BILLING", "false")
    monkeypatch.setenv("SDCSTUDIO_URL", URL)
    assert SDCStudioClient(api_key=KEY).billing is False


def test_the_ca_bundle_is_used(monkeypatch, tmp_path):
    import ssl

    import certifi  # httpx depends on it
    bundle = tmp_path / "ca.pem"
    bundle.write_text(Path(certifi.where()).read_text())
    monkeypatch.setenv("SDCSTUDIO_CA_BUNDLE", str(bundle))
    seen = {}
    real = ssl.create_default_context

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", spy)
    SDCStudioClient(URL, KEY, billing=False)
    assert seen.get("cafile") == str(bundle)


# ---------------------------------------------------------------- the client

def test_the_local_estimate_has_no_price_and_the_title_and_tree_id():
    from sdcmodeler.pricing import estimate_tree
    est = unbilled_local_estimate(TREE, "Vitals")
    assert est["estimate_id"] == estimate_tree(TREE, "Vitals")["estimate_id"]
    assert est["billing"] == "none" and est["counts"] == {"reused": 1, "mint_components": 1, "mint_clusters": 0}
    assert est["reuse_share"] == 0.5 and est["mode"] == "mixed"
    assert not [k for k in est if "credit" in k or "cost" in k]


def test_without_a_key_the_estimate_is_local(monkeypatch):
    monkeypatch.delenv("SDCSTUDIO_API_KEY", raising=False)
    c = SDCStudioClient(URL, "", billing=False,
                        http=httpx.Client(base_url=URL, transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    assert c.estimate(TREE, "Vitals")["source"] == "local"


def test_the_server_estimate_and_the_key(install):
    _fake, client = install
    est = client.estimate(TREE, "Vitals")
    assert est["source"] == "server" and est["billing"] == "none"
    assert client.key()["scopes"] == ["read", "build"]
    with pytest.raises(SDCStudioError, match="does not bill"):
        client.wallet()


def test_a_priced_answer_is_refused_and_the_money_checks_stay(install):
    fake, client = install
    fake.priced = True
    with pytest.raises(ConfigurationError, match="answered with a price"):
        client.estimate(TREE, "Vitals")


def test_a_draft_estimate_has_the_same_id_as_the_install_computes(install):
    fake, client = install
    est = client.estimate(TREE, "Vitals", publish=False)
    assert est["estimate_id"] == unbilled_local_estimate(TREE, "Vitals")["estimate_id"]
    assert fake.posts[-1][1]["publish"] is False


@pytest.mark.parametrize("kwargs", [{"deliver": ["package"]}, {"project": "p2"}])
def test_what_the_install_does_not_offer_is_refused(install, kwargs):
    _fake, client = install
    with pytest.raises(ConfigurationError):
        client.estimate(TREE, "Vitals", **kwargs)


def test_translation_and_runs_are_refused(install):
    from sdcmodeler import deliver as runs
    _fake, client = install
    with pytest.raises(ConfigurationError):
        client.translate_estimate("dm1", "pt-BR")
    with pytest.raises(ConfigurationError):
        runs.plan(client, TREE, "Vitals", ["package"])


def test_a_license_stop_is_its_own_error(install):
    fake, client = install
    for kind in ("license_expired", "license_invalid"):
        fake.license = kind
        with pytest.raises(LicenseRefused) as exc:
            client.estimate(TREE, "Vitals")
        assert exc.value.error_type == kind


# ---------------------------------------------------------------- the MCP server

def test_initialize_mentions_no_wallet_and_says_nothing_is_charged(install):
    r = server._handle_request({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})["result"]
    assert r["serverInfo"]["name"] == "sdcmodeler"
    assert r["instructions"] == no_billing_instructions(True)
    assert "wallet" not in r["instructions"] and "does not bill" in r["instructions"]


def test_the_tool_table_has_key_not_wallet_and_no_charge_switches(install):
    tools = {t["name"]: t for t in tools_listed()}
    assert "key" in tools and "wallet" not in tools
    assert not {"build_and_deliver", "estimate_translation", "translate_model"} & set(tools)
    for name in ("generate_app", "add_supabase_kit"):
        assert "confirm_charge" not in tools[name]["inputSchema"]["properties"]
    assert "project" not in tools["build_model"]["inputSchema"]["properties"]
    assert "project" not in tools["build_model"]["inputSchema"]["required"]
    assert not {"deliver", "project"} & set(tools["estimate_model"]["inputSchema"]["properties"])


def test_no_money_words_in_anything_the_no_billing_server_says():
    text = json.dumps(NO_BILLING_TOOLS).lower() + no_billing_instructions(True).lower() + no_billing_instructions(False).lower()
    assert not [w for w in MONEY if w in text]


def test_the_billed_server_is_unchanged(monkeypatch):
    """With the setting unset the tools, the instructions and the manifest are those of the billed server."""
    monkeypatch.delenv("SDCSTUDIO_BILLING", raising=False)
    server.configure(SDCStudioClient("https://sdcstudio.test.local", KEY))
    try:
        assert tools_listed() is TOOLS
        r = server._handle_request({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})["result"]
        assert r["instructions"] == instructions("https://sdcstudio.test.local", True)
        assert manifest_hash() == "sha256:cd815de37bf90093f5c8c30d2b8ea41917ca40e0f10503b3789b879aa9bbe02a"
    finally:
        server._client = None


def test_the_http_server_always_bills(monkeypatch):
    """The hosted server never takes the setting from its environment."""
    from sdcmodeler import http_server
    monkeypatch.setenv("SDCSTUDIO_BILLING", "false")
    source = Path(http_server.__file__).read_text()
    assert "billing=True" in source


def test_build_needs_the_estimate_shown_in_this_session(install):
    fake, _client = install
    refused = call("build_model", {"estimate_id": "ffffffffffff", "title": "Vitals", "tree": TREE})
    assert refused.get("isError") and "estimate_id" in refused["content"][0]["text"]
    assert not [p for p, _ in fake.posts if p == "/api/v1/dmgen/assemble/"]

    est = payload(call("estimate_model", {"title": "Vitals", "tree": TREE}))
    assert est["billing"] == "none" and est["counts"]["mint_components"] == 1
    built = payload(call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE}))
    assert built["mode"] == "mixed" and built["job_ct_id"] == "job1" and "next" in built
    posted = [b for p, b in fake.posts if p == "/api/v1/dmgen/assemble/"]
    assert len(posted) == 1 and posted[0]["estimate_id"] == est["estimate_id"]
    assert not {"project", "deliver", "expected_total_credits"} & set(posted[0])
    assert payload(call("job_status", {"job_ct_id": "job1"}))["status"] == "completed"


def test_a_build_of_another_kind_than_the_estimate_is_refused(install):
    fake, _client = install
    est = payload(call("estimate_model", {"title": "Vitals", "tree": TREE}))
    r = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "publish": False})
    assert r.get("isError")
    assert not [p for p, _ in fake.posts if p == "/api/v1/dmgen/assemble/"]


def test_server_problems_are_reported_and_nothing_is_built(install):
    fake, _client = install
    tree = {"label": "Root", "components": [{"ct_id": "missing"}], "clusters": []}
    est = payload(call("estimate_model", {"title": "T", "tree": tree}))
    r = call("build_model", {"estimate_id": est["estimate_id"], "title": "T", "tree": tree})
    assert r.get("isError") and "Component not found or not published" in r["content"][0]["text"]
    assert not [p for p, _ in fake.posts if p == "/api/v1/dmgen/assemble/"]


def test_the_key_tool(install):
    r = payload(call("key"))
    assert r["billing"] == "none" and r["key"]["scopes"] == ["read", "build"]
    assert r["key"]["user_text"]["name"] == "agent"   # a key's name is a person's words


def test_billed_tools_are_not_reachable(install):
    for name in ("wallet", "build_and_deliver", "translate_model", "estimate_translation"):
        response = server._handle_request({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                           "params": {"name": name, "arguments": {}}})
        assert response["error"]["code"] == -32601


def test_a_license_stop_reaches_the_agent_and_says_stop(install):
    fake, _client = install
    fake.license = "license_expired"
    r = call("estimate_model", {"title": "T", "tree": TREE})
    text = r["content"][0]["text"]
    assert r.get("isError") and "license stopped" in text and "stop here" in text.lower()
