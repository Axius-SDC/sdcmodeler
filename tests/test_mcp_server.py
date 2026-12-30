import json

import pytest

from sdcmodeler import mcp_server
from tests.conftest import BASE, KEY

TREE = {"label": "Vitals", "components": [{"ct_id": "abc123abc123abc123abc123"}, {"label": "Pulse", "data_type": "XdCount"}], "clusters": []}


def rpc(method, params=None, id=1):
    return mcp_server._handle_request({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})


def call(name, arguments):
    from tests.conftest import confirmed
    arguments = confirmed(name, arguments)
    r = rpc("tools/call", {"name": name, "arguments": arguments})
    result = r["result"]
    text = result["content"][0]["text"]
    return (json.loads(text) if not result.get("isError") else None), (text if result.get("isError") else None)


@pytest.fixture(autouse=True)
def bound(fake, tmp_path):
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [{"prefix": KEY[:12], "scopes": ["read", "build", "spend"], "spend_limit_credits": 1000, "spent_credits": 300}]})
    # The server's estimate (4.17.0) for TREE: 500 + 200 (since 11/24), the key at 700 remaining.
    from sdcmodeler.pricing import estimate_tree

    def server_estimate(request):
        body = json.loads(request.content)
        local = estimate_tree(body["data"], body["title"])
        return {**local, "wallet": {"balance_credits": 10000, "can_pay": True},
                "key": {"remaining_credits": 700, "within_limit": local["total_credits"] <= 700}}

    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server_estimate)
    mcp_server.configure(fake.client(), output_dir=tmp_path)
    return fake


def test_initialize_and_tools_list():
    r = rpc("initialize", {"protocolVersion": "2025-06-18"})
    assert r["result"]["serverInfo"] == {"name": "sdcmodeler", "version": mcp_server.SERVER_VERSION}
    assert r["result"]["protocolVersion"] == "2025-06-18"
    assert "wallet" in r["result"]["instructions"]
    tools = rpc("tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["search_components", "list_models", "get_model", "estimate_model", "build_model", "build_and_deliver", "estimate_translation", "translate_model", "job_status", "download_package", "generate_app", "add_supabase_kit", "wallet",
                                          "list_ontologies", "upload_ontology", "replace_ontology", "attach_ontology"]


def test_build_needs_the_estimate_the_person_saw(bound):
    bound.on("POST", "/api/v1/dmgen/assemble/", status=202, body={"status": "processing", "task_id": "t", "data_source_ct_id": "ds1"})
    _, err = call("build_model", {"estimate_id": "nothing", "title": "Vitals", "tree": TREE})
    assert "estimate_model" in err
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    assert est["total_credits"] == 700 and est["within_key_limit"] is True and est["key_remaining_credits"] == 700
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals renamed", "tree": TREE})
    assert "exact title and tree" in err
    built, _ = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert built["mode"] == "mixed" and built["estimate"]["estimate_id"] == est["estimate_id"]
    assert built["estimate"]["source"] == "server"
    assert json.loads([c for c in bound.calls if c.url.path.endswith("/assemble/")][-1].content)["estimate_id"] == est["estimate_id"]


def test_build_stops_at_the_keys_limit(bound):
    def server_estimate(request):
        from sdcmodeler.pricing import estimate_tree
        body = json.loads(request.content)
        local = estimate_tree(body["data"], body["title"])
        return {**local, "wallet": {"balance_credits": 10000, "can_pay": True}, "key": {"remaining_credits": 500, "within_limit": False}}
    bound.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server_estimate)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    assert est["within_key_limit"] is False
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert "may still spend 500" in err and "needs 700" in err
    assert not any(c.url.path.endswith("/assemble/") for c in bound.calls)


def test_a_402_names_the_wallet_page_and_stops(bound):
    bound.on("POST", "/api/v1/dmgen/assemble/", status=402, body={"error": "x", "estimated_cost_credits": 600, "balance_credits": 20})
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert "600 credits" in err and f"{BASE}/app/settings?tab=wallet" in err


def test_generate_app_needs_confirmation_and_reports_the_charge(bound, tmp_path):
    _, err = call("generate_app", {"ct_id": "m1"})
    assert "1500 credits" in err and "confirm_charge" in err
    bound.on("POST", "/api/v1/dmgen/dms/m1/generate_app/", body={"success": True, "profile": "lightweight"})
    bound.on("GET", "/api/v1/dmgen/dms/m1/download_app/", body={"download_url": "https://storage.example/app.zip", "filename": "app.zip", "storage": "gcs", "charged": True})
    bound.on("GET", "https://storage.example/app.zip", body=b"PK")
    out, _ = call("generate_app", {"ct_id": "m1", "confirm_charge": True})
    assert out["charged"] is True and out["path"].endswith("app.zip") and (tmp_path / "app.zip").exists()


def test_add_supabase_kit_needs_confirmation_and_writes_into_the_project(bound, tmp_path):
    _, err = call("add_supabase_kit", {"ct_id": "m1"})
    assert "1500 credits" in err and "confirm_charge" in err
    _, err = call("add_supabase_kit", {"ct_id": "m1", "project_dir": "missing", "confirm_charge": True})
    assert "is not a directory" in err
    (tmp_path / "app").mkdir()
    bound.on("GET", "/api/v1/dmgen/dms/m1/supabase_kit/", body={
        "generator": "4.0.0", "models": [{"ctId": "m1", "title": "M1"}], "charged": True,
        "files": {"supabase/functions/_shared/sdc/models/dm-m1.ts": "x\n"},
        "base_migration": {"name": "sdc_base.sql", "sql": "-- base\n"},
        "migrations": [{"ctId": "m1", "name": "sdc_dm_m1.sql", "sql": "-- m1\n"}],
    })
    out, _ = call("add_supabase_kit", {"ct_id": "m1", "project_dir": "app", "confirm_charge": True})
    assert out["charged"] is True and out["project"] == str(tmp_path / "app")
    assert len(list((tmp_path / "app" / "supabase" / "migrations").glob("*_sdc_dm_m1.sql"))) == 1
    assert (tmp_path / "app" / "supabase" / "functions" / "_shared" / "sdc" / "models" / "index.ts").exists()


def test_malformed_input_is_answered_not_fatal():
    assert mcp_server._handle_request([])["error"]["code"] == -32600
    assert mcp_server._handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": "x"})["error"]["code"] == -32600
    assert mcp_server._handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": 7}})["error"]["code"] == -32602
    assert rpc("tools/call", {"name": "nope", "arguments": {}})["error"]["code"] == -32601
    assert rpc("nothing")["error"]["code"] == -32601
    assert mcp_server._handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    _, err = call("estimate_model", {"title": "t", "tree": "not an object"})
    assert "must be an object" in err


def test_job_status_takes_the_job_id(bound):
    bound.on("GET", "/api/v1/jobs/j1/", body={"ct_id": "j1", "status": "running", "step": "modeling", "cost_credits": 100})
    out, _ = call("job_status", {"job_ct_id": "j1"})
    assert out["step"] == "modeling"


def test_build_model_passes_the_flags_and_names_what_to_poll(bound):
    bound.on("POST", "/api/v1/dmgen/assemble/", status=202, body={"status": "processing", "job_ct_id": "j9", "data_source_ct_id": "ds"})
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE, "generate": False})
    built, _ = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "generate": False})
    sent = json.loads([c for c in bound.calls if c.url.path.endswith("/assemble/")][-1].content)
    assert sent["generate"] is False and "publish" not in sent
    assert built["requested"] == {"publish": True, "generate": False} and "j9" in built["next"]


def test_build_model_needs_an_estimate_made_with_the_same_generate(bound):
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "generate": False})
    assert "generate false" in err and "estimate_model" in err
    sent = [json.loads(c.content) for c in bound.calls if c.url.path.endswith("/assemble/estimate/")]
    assert all("generate" not in body for body in sent[:1]), "a default estimate leaves generate out"


def test_download_package_fetches_a_private_models_package_with_the_key(bound, tmp_path):
    bound.on("GET", "/api/v1/dmgen/dms/m1/download_package/", body={"download_url": "https://storage.example/dm-m1.zip", "filename": "dm-m1.zip"})
    bound.on("GET", "https://storage.example/dm-m1.zip", body=b"PK")
    out, _ = call("download_package", {"ct_id": "m1"})
    assert out == {"path": str(tmp_path / "dm-m1.zip"), "built_now": False} and (tmp_path / "dm-m1.zip").exists()
    assert "authorization" not in bound.calls[-1].headers, "the storage pointer is followed without the key"


def test_download_package_builds_a_missing_package_first_unless_told_not_to(bound, tmp_path):
    bound.on("GET", "/api/v1/dmgen/dms/m2/download_package/", status=404, body={"error": "No package"})
    _, err = call("download_package", {"ct_id": "m2", "generate": False})
    assert err and "404" in err

    def built(_request):
        bound.on("GET", "/api/v1/dmgen/dms/m2/download_package/", body=b"PK", headers={"content-disposition": 'attachment; filename="dm-m2.zip"'})
        return {"success": True}

    bound.on("POST", "/api/v1/dmgen/dms/m2/generate/", body=built)
    out, _ = call("download_package", {"ct_id": "m2"})
    assert out["built_now"] is True and (tmp_path / "dm-m2.zip").exists()


def test_a_problem_the_server_names_is_reported_and_nothing_is_built(bound):
    """4.3.1: the server's estimate names problems as {path, ct_id, reason}; build_model joined them as strings
    and failed with a TypeError, reported as a defect in this server instead of the problem."""
    def server_estimate(request):
        from sdcmodeler.pricing import estimate_tree
        body = json.loads(request.content)
        local = estimate_tree(body["data"], body["title"])
        return {**local, "problems": [{"path": "data.components[0]", "ct_id": "abc123abc123abc123abc123",
                                       "reason": "Component not found or not published"}],
                "wallet": {"balance_credits": 10000, "can_pay": True}, "key": {"remaining_credits": 700, "within_limit": True}}
    bound.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server_estimate)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert "Component not found or not published" in err and "abc123abc123abc123abc123" in err
    assert "defect" not in err
    assert not any(c.url.path.endswith("/assemble/") for c in bound.calls)


def test_a_draft_build_hands_the_person_the_bench_link(bound):
    bound.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1", "published": False, "bench_url": "/app/models/bench/m1"})
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE, "publish": False})
    built, _ = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "publish": False})
    assert built["bench_url"] == f"{BASE}/app/models/bench/m1" and built["bench_url"] in built["next"]


def test_a_draft_on_the_pipeline_path_says_the_job_result_carries_the_bench_link(bound):
    bound.on("POST", "/api/v1/dmgen/assemble/", status=202, body={"status": "processing", "job_ct_id": "j9", "data_source_ct_id": "ds"})
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE, "publish": False})
    built, _ = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "publish": False})
    assert "j9" in built["next"] and "bench_url" in built["next"]
    published, _ = call("build_model", {"estimate_id": call("estimate_model", {"title": "Vitals", "tree": TREE})[0]["estimate_id"],
                                        "title": "Vitals", "tree": TREE})
    assert "bench_url" not in published["next"], "a published build is not pointed at the Bench"
