"""Nothing is spent beyond the estimate the person saw, and consent to a charge is an explicit true."""
import json

import pytest

from sdcmodeler import mcp_server
from tests.conftest import KEY
from tests.test_mcp_server import TREE, call

ASSEMBLED = {"ct_id": "m1", "published": True, "artifacts": {}}


def assembles(fake):
    return [c for c in fake.calls if c.url.path.endswith("/assemble/")]


def priced(fake, *totals, key_remaining=100000):
    """The server's estimate answers each total in turn (the last one from then on), with the tree's own estimate_id."""
    from sdcmodeler.pricing import estimate_tree
    queue = list(totals)

    def server_estimate(request):
        body = json.loads(request.content)
        local = estimate_tree(body["data"], body["title"])
        total = queue.pop(0) if len(queue) > 1 else queue[0]
        return {**local, "total_credits": total, "wallet": {"balance_credits": 100000, "can_pay": True},
                "key": {"remaining_credits": key_remaining, "within_limit": total <= key_remaining}}
    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server_estimate)


@pytest.fixture(autouse=True)
def server(fake, tmp_path):
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [{"prefix": KEY[:12], "scopes": ["read", "build", "spend"]}]})
    fake.on("POST", "/api/v1/dmgen/assemble/", body=ASSEMBLED)
    mcp_server.configure(fake.client(), output_dir=tmp_path)
    return fake


def test_a_draft_estimate_does_not_cover_a_published_build(server):
    priced(server, 600, 700)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE, "publish": False})
    assert est["total_credits"] == 600
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "publish": True})
    assert err and "publish true" in err
    assert assembles(server) == []


def test_a_draft_estimate_still_covers_its_draft_build(server):
    priced(server, 600)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE, "publish": False})
    built, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, "publish": False})
    assert err is None and json.loads(assembles(server)[-1].content)["publish"] is False


def test_a_later_publish_estimate_does_not_replace_the_draft_one(server):
    priced(server, 600, 700, 600)
    draft, _ = call("estimate_model", {"title": "Vitals", "tree": TREE, "publish": False})
    call("estimate_model", {"title": "Vitals", "tree": TREE, "publish": True})
    built, err = call("build_model", {"estimate_id": draft["estimate_id"], "title": "Vitals", "tree": TREE, "publish": False})
    assert err is None


def test_a_build_whose_price_changed_since_the_estimate_is_refused(server):
    priced(server, 700, 7000)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert "7000" in err and "700" in err and "new estimate" in err
    assert assembles(server) == []


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, [False]])
def test_publish_and_generate_are_booleans(server, value):
    priced(server, 700)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    for name in ("publish", "generate"):
        _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE, name: value})
        assert err and f"`{name}` must be a boolean" in err
    assert assembles(server) == []


def test_the_keys_limit_counts_what_its_runs_hold(server):
    """Without the server's key figures, the key's policy is read: spent and reserved both count."""
    from sdcmodeler.pricing import estimate_tree

    def older_estimate(request):
        body = json.loads(request.content)
        return {**estimate_tree(body["data"], body["title"]), "wallet": {"balance_credits": 100000}}
    server.on("POST", "/api/v1/dmgen/assemble/estimate/", body=older_estimate)
    server.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [{"prefix": KEY[:12], "scopes": ["read", "build", "spend"],
                                                                   "spend_limit_credits": 1000, "spent_credits": 100,
                                                                   "reserved_credits": 500}]})
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    assert est["key_remaining_credits"] == 400 and est["within_key_limit"] is False
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert "may still spend 400" in err
    assert assembles(server) == []


@pytest.mark.parametrize("tool", ["generate_app", "add_supabase_kit"])
@pytest.mark.parametrize("value", ["false", "no", "true", 1, [0], {"x": 1}])
def test_confirm_charge_is_exactly_true(server, tmp_path, tool, value):
    _, err = call(tool, {"ct_id": "m1", "confirm_charge": value})
    assert err and "confirm_charge true" in err
    assert not any("/generate_app/" in c.url.path or "/supabase_kit/" in c.url.path or "/download_app/" in c.url.path
                   for c in server.calls)


def test_confirm_charge_true_is_consent(server, tmp_path):
    server.on("POST", "/api/v1/dmgen/dms/m1/generate_app/", body={"success": True})
    server.on("GET", "/api/v1/dmgen/dms/m1/download_app/", body={"download_url": "https://storage.example/app.zip", "filename": "app.zip", "charged": True})
    server.on("GET", "https://storage.example/app.zip", body=b"PK")
    out, err = call("generate_app", {"ct_id": "m1", "confirm_charge": True})
    assert err is None and out["charged"] is True


def test_build_model_sends_the_total_the_person_saw(server):
    priced(server, 700)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    built, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert err is None and json.loads(assembles(server)[-1].content)["expected_total_credits"] == 700


@pytest.mark.parametrize("body,figures", [
    ({"error": "x", "error_type": "cost_above_expected", "total_credits": 7000, "expected_total_credits": 700}, True),
    ({"error": "x", "error_type": "cost_above_expected", "total_credits": "7000"}, False),
])
def test_a_server_refusal_above_the_shown_total_says_estimate_again(server, body, figures):
    priced(server, 700)
    server.on("POST", "/api/v1/dmgen/assemble/", status=409, body=body)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    _, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert "Nothing was built or charged" in err and "Estimate again" in err
    assert ("7000 credits, more than the 700" in err) is figures


def test_a_server_that_ignores_the_total_still_builds(server):
    """An older server drops the unknown field; the build goes ahead as before."""
    priced(server, 700)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": TREE})
    built, err = call("build_model", {"estimate_id": est["estimate_id"], "title": "Vitals", "tree": TREE})
    assert err is None and built["ct_id"] == "m1"
