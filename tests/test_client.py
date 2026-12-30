import json

import pytest

from sdcmodeler.client import AssemblyRefused, InsufficientCredits, KeyPolicyRefused, SDCStudioError
from tests.conftest import BASE, BUILD_KEY, KEY, RUN_KEY, body_of

TREE = {"label": "Vitals", "components": [{"ct_id": "abc123abc123abc123abc123"}], "clusters": []}


def test_search_sends_the_key_and_the_filters(fake):
    fake.on("GET", "/api/v1/catalog/components/", body={"count": 1, "results": [{"ct_id": "x", "label": "Blood Pressure"}]})
    c = fake.client()
    r = c.search_components("blood", type="xdquantity", page_size=10)
    assert r["results"][0]["label"] == "Blood Pressure"
    req = fake.calls[-1]
    assert req.headers["authorization"] == f"Token {KEY}"
    assert dict(req.url.params) == {"search": "blood", "type": "xdquantity", "page": "1", "page_size": "10"}


def test_the_catalog_works_without_a_key(fake):
    fake.on("GET", "/api/v1/catalog/dms/", body={"count": 0, "results": []})
    c = fake.client(api_key=None)
    assert c.list_models("x") == {"count": 0, "results": []}
    assert "authorization" not in fake.calls[-1].headers


def test_artifact_download_follows_the_storage_pointer_without_the_key(fake, tmp_path):
    fake.on("GET", "/api/v1/catalog/dm/m1/xsd/", body={"download_url": "https://storage.example/dm-m1.xsd", "filename": "dm-m1.xsd", "storage": "gcs"})
    fake.on("GET", "https://storage.example/dm-m1.xsd", body=b"<xs:schema/>")
    path = fake.client().download_artifact("m1", "xsd", tmp_path)
    assert path.name == "dm-m1.xsd" and path.read_bytes() == b"<xs:schema/>"
    storage_call = fake.calls[-1]
    assert storage_call.url.host == "storage.example" and "authorization" not in storage_call.headers


def test_artifact_download_streams_bytes_on_a_local_deployment(fake, tmp_path):
    fake.on("GET", "/api/v1/catalog/dm/m1/ttl/", body=b"@prefix x: <y> .", headers={"Content-Type": "text/turtle", "Content-Disposition": 'attachment; filename="dm-m1.ttl"'})
    path = fake.client().download_artifact("m1", "ttl", tmp_path)
    assert path.name == "dm-m1.ttl" and path.read_bytes().startswith(b"@prefix")


def test_assemble_reuse_is_sync_and_mixed_is_async(fake):
    fake.on("GET", "/api/v1/auth/modeler/", body={"project_ct_id": "p1"})
    fake.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1", "title": "Vitals", "artifacts": {"xsd": "/api/v1/catalog/dm/m1/xsd/"}})
    r = fake.client().assemble("Vitals", TREE, description="d")
    assert r["mode"] == "reuse" and r["ct_id"] == "m1"
    assert body_of(fake.calls[-1]) == {"title": "Vitals", "description": "d", "data": TREE}
    fake.client().assemble("Vitals", TREE)
    assert "description" not in body_of(fake.calls[-1]), "the server refuses a blank description; an empty one is left out"
    fake.on("POST", "/api/v1/dmgen/assemble/", status=202, body={"status": "processing", "task_id": "t", "data_source_ct_id": "ds1", "estimated_cost_credits": 600, "new_components": 1})
    r = fake.client().assemble("Vitals", TREE)
    assert r["mode"] == "mixed" and r["data_source_ct_id"] == "ds1"


def test_the_three_refusals_are_typed(fake):
    c = fake.client()
    fake.on("POST", "/api/v1/dmgen/assemble/", status=402, body={"error": "Insufficient credits. This needs 500 credits; you have 20.", "error_type": "insufficient_funds", "estimated_cost_credits": 500, "balance_credits": 20})
    with pytest.raises(InsufficientCredits) as e:
        c.assemble("V", TREE)
    assert (e.value.estimated_cost_credits, e.value.balance_credits) == (500, 20)
    fake.on("POST", "/api/v1/dmgen/assemble/", status=403, body={"error": "This API key lacks the 'spend' scope", "error_type": "key_scope", "scope": "spend"})
    with pytest.raises(KeyPolicyRefused) as e:
        c.assemble("V", TREE)
    assert e.value.error_type == "key_scope"
    fake.on("POST", "/api/v1/dmgen/assemble/", status=409, body={"error": "Component abc is retired; successor def"})
    with pytest.raises(AssemblyRefused, match="retired"):
        c.assemble("V", TREE)
    fake.on("POST", "/api/v1/dmgen/assemble/", status=500, body="boom")
    with pytest.raises(SDCStudioError) as e:
        c.assemble("V", TREE)
    assert e.value.status == 500


def test_estimate_is_the_servers_with_a_key_and_local_without(fake):
    server = {"estimate_id": "abc", "total_credits": 700, "mode": "mixed", "reuse": [], "mint": [], "problems": [],
              "wallet": {"balance_credits": 10, "can_pay": False}, "key": {"remaining_credits": 5000, "within_limit": True}}
    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server)
    e = fake.client().estimate(TREE, "Vitals")
    assert e["source"] == "server" and e["total_credits"] == 700 and body_of(fake.calls[-1]) == {"title": "Vitals", "data": TREE}
    e = fake.client(api_key=None).estimate(TREE, "Vitals")
    assert e["source"] == "local" and e["total_credits"] == 500
    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", status=404, body={"detail": "Not found."})
    assert fake.client().estimate(TREE, "Vitals")["source"] == "local", "a deployment older than 4.17.0"


def test_assemble_sends_the_estimate_id_and_a_stale_one_is_refused(fake):
    fake.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1"})
    fake.client().assemble("Vitals", TREE, estimate_id="abc123def456")
    assert body_of(fake.calls[-1])["estimate_id"] == "abc123def456"
    fake.on("POST", "/api/v1/dmgen/assemble/", status=409, body={"error": "estimate_id does not match", "error_type": "stale_estimate"})
    with pytest.raises(AssemblyRefused, match="does not match"):
        fake.client().assemble("Vitals", TREE, estimate_id="stale")


def test_job_status_and_jobs_use_the_job_resource(fake):
    fake.on("GET", "/api/v1/jobs/j1/", body={"ct_id": "j1", "status": "completed", "result": {"dm_ct_id": "m1"}})
    fake.on("GET", "/api/v1/jobs/", body={"count": 1, "results": [{"ct_id": "j1"}]})
    c = fake.client()
    assert c.job_status("j1")["status"] == "completed"
    assert c.jobs(kind="assemble")["count"] == 1 and dict(fake.calls[-1].url.params) == {"kind": "assemble"}


def test_key_policy_finds_this_keys_own_row(fake):
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [
        {"prefix": "sdcs_bbbbbbb", "scopes": ["read"], "spend_limit_credits": None},
        {"prefix": KEY[:12], "scopes": ["read", "build", "spend"], "spend_limit_credits": 5000, "spent_credits": 600},
    ]})
    assert fake.client().key_policy()["spend_limit_credits"] == 5000
    assert fake.client(api_key=None).key_policy() is None


def test_ensure_default_project_creates_one_when_the_modeler_has_none(fake):
    fake.on("GET", "/api/v1/auth/modeler/", body={"project_ct_id": None, "projects": []})
    fake.on("POST", "/api/v1/dmgen/projects/", status=201, body={"ct_id": "p1", "name": "Agent models"})
    fake.on("PATCH", "/api/v1/auth/modeler/update/", body={"project_ct_id": "p1"})
    assert fake.client().ensure_default_project() == "p1"
    assert body_of(fake.calls[-1]) == {"project_ct_id": "p1"}


def test_download_app_reports_the_servers_charge(fake, tmp_path):
    fake.on("GET", "/api/v1/dmgen/dms/m1/download_app/", body={"download_url": "https://storage.example/app.zip", "filename": "app.zip", "storage": "gcs", "charged": False})
    fake.on("GET", "https://storage.example/app.zip", body=b"PK")
    path, charged = fake.client().download_app("m1", tmp_path)
    assert path.name == "app.zip" and charged is False
    with pytest.raises(ValueError):
        fake.client().generate_app("m1", "huge")


def test_assemble_creates_the_default_project_once_when_the_modeler_has_none(fake):
    fake.on("GET", "/api/v1/auth/modeler/", body={"project_ct_id": None, "projects": []})
    fake.on("POST", "/api/v1/dmgen/projects/", status=201, body={"ct_id": "p1", "name": "Agent models"})
    fake.on("PATCH", "/api/v1/auth/modeler/update/", body={"project_ct_id": "p1"})
    fake.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1"})
    c = fake.client()
    c.assemble("A", TREE)
    c.assemble("B", TREE)
    assert [r.url.path for r in fake.calls] == [
        "/api/v1/auth/modeler/", "/api/v1/dmgen/projects/", "/api/v1/auth/modeler/update/",
        "/api/v1/dmgen/assemble/", "/api/v1/dmgen/assemble/",
    ]


def test_assemble_sends_the_flags_only_when_they_differ_from_the_default(fake):
    fake.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1", "published": True, "generated": True})
    c = fake.client()
    c.assemble("A", TREE)
    assert "publish" not in body_of(fake.calls[-1]) and "generate" not in body_of(fake.calls[-1])
    c.assemble("B", TREE, publish=False)
    assert body_of(fake.calls[-1])["publish"] is False and body_of(fake.calls[-1])["generate"] is False
    c.assemble("C", TREE, generate=False)
    assert "publish" not in body_of(fake.calls[-1]) and body_of(fake.calls[-1])["generate"] is False


def test_wait_for_job_polls_until_terminal(fake, monkeypatch):
    states = iter([{"status": "queued"}, {"status": "running", "step": "modeling"}, {"status": "completed", "result": {"published": True}}])
    fake.on("GET", "/api/v1/jobs/j1/", body=lambda request: next(states))
    monkeypatch.setattr("time.sleep", lambda s: None)
    job = fake.client().wait_for_job("j1", interval=0.01)
    assert job["status"] == "completed" and job["result"]["published"] is True
    fake.on("GET", "/api/v1/jobs/j2/", body={"status": "running"})
    with pytest.raises(TimeoutError) as exc:
        fake.client().wait_for_job("j2", timeout=0, interval=0.01)
    assert exc.value.job["status"] == "running"


def test_a_draft_estimate_sends_publish_false_and_a_published_one_leaves_it_out(fake):
    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body={"estimate_id": "x", "total_credits": 600, "problems": []})
    c = fake.client()
    c.estimate({"label": "R", "components": [], "clusters": []}, "R", publish=False)
    assert body_of(fake.calls[-1])["publish"] is False
    c.estimate({"label": "R", "components": [], "clusters": []}, "R")
    assert "publish" not in body_of(fake.calls[-1])


def test_an_estimate_without_the_package_sends_generate_false(fake):
    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body={"estimate_id": "x", "total_credits": 600, "problems": []})
    c = fake.client()
    c.estimate({"label": "R", "components": [], "clusters": []}, "R", generate=False)
    assert body_of(fake.calls[-1])["generate"] is False and "publish" not in body_of(fake.calls[-1])
    c.estimate({"label": "R", "components": [], "clusters": []}, "R", publish=False)
    assert body_of(fake.calls[-1])["generate"] is False and body_of(fake.calls[-1])["publish"] is False
    c.estimate({"label": "R", "components": [], "clusters": []}, "R")
    assert "generate" not in body_of(fake.calls[-1])


def test_a_drafts_bench_url_comes_back_as_a_full_url(fake):
    fake.on("GET", "/api/v1/auth/modeler/", body={"project_ct_id": "p1"})
    fake.on("POST", "/api/v1/dmgen/assemble/", body={"ct_id": "m1", "published": False, "bench_url": "/app/models/bench/m1"})
    assert fake.client().assemble("Vitals", TREE, publish=False)["bench_url"] == f"{BASE}/app/models/bench/m1"
    fake.on("GET", "/api/v1/jobs/j1/", body={"ct_id": "j1", "status": "completed",
                                             "result": {"dm_ct_id": "m1", "bench_url": "/app/models/bench/m1"}})
    assert fake.client().job_status("j1")["result"]["bench_url"] == f"{BASE}/app/models/bench/m1"


@pytest.mark.parametrize("key,shown,type_", [(BUILD_KEY, 23, "build"), (RUN_KEY, 21, "run"), (KEY, 12, None)])
def test_key_policy_matches_the_prefix_at_the_length_the_server_shows(fake, key, shown, type_):
    other = {"auto_spend": False, "type": None}
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [
        {"prefix": "", **other}, {"prefix": None, **other}, other,          # an empty prefix starts every key
        {"prefix": "sdcstudio_build_0000000", **other}, {"prefix": "sdcstudio_run_0000000", **other},
        {"prefix": key[:shown], "auto_spend": True, "type": type_},
    ]})
    row = fake.client(api_key=key).key_policy()
    assert row["prefix"] == key[:shown] and row["auto_spend"] is True and row["type"] == type_
    assert fake.client(api_key="sdcstudio_build_" + "9" * 48).key_policy() is None
