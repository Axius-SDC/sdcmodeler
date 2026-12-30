"""The person confirms the project a build or translation publishes into (remote MCP PRD 3.19)."""
import json

from sdcmodeler import manifest, mcp_server
from tests.test_deliver_server import REUSE_TREE, assembled, new_server


def call(name, arguments):
    r = mcp_server._handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments}})
    text = r["result"]["content"][0]["text"]
    return (None, text) if r["result"].get("isError") else (json.loads(text), None)


def estimates(fake):
    return [json.loads(c.content) for c in fake.calls if c.url.path.endswith("/assemble/estimate/")]


def test_the_publishing_tools_require_the_project_and_the_estimates_offer_it():
    tools = {t["name"]: t["inputSchema"] for t in manifest.TOOLS}
    for name in ("build_model", "build_and_deliver", "translate_model"):
        assert "project" in tools[name]["required"] and "project" in tools[name]["properties"], name
    for name in ("estimate_model", "estimate_translation"):
        assert "project" in tools[name]["properties"] and "project" not in tools[name]["required"], name


def test_a_build_without_the_project_is_refused_before_any_call(fake, tmp_path):
    mcp_server.configure(new_server(fake).client(), output_dir=tmp_path)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": REUSE_TREE})
    before = len(fake.calls)
    _, err = call("build_model", {"title": "Vitals", "tree": REUSE_TREE, "estimate_id": est["estimate_id"]})
    assert "project" in err and len(fake.calls) == before and not assembled(fake)


def test_a_build_into_another_project_than_the_estimate_named_is_refused(fake, tmp_path):
    mcp_server.configure(new_server(fake).client(), output_dir=tmp_path)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": REUSE_TREE})
    _, err = call("build_model", {"title": "Vitals", "tree": REUSE_TREE, "estimate_id": est["estimate_id"],
                                  "project": "p-other"})
    assert "another project" in err and not assembled(fake)


def test_a_named_project_is_sent_bound_and_built_into(fake, tmp_path):
    mcp_server.configure(new_server(fake).client(), output_dir=tmp_path)
    plain, _ = call("estimate_model", {"title": "Vitals", "tree": REUSE_TREE})
    named, _ = call("estimate_model", {"title": "Vitals", "tree": REUSE_TREE, "project": "p-testing"})
    assert named["estimate_id"] != plain["estimate_id"] and estimates(fake)[-1]["project"] == "p-testing"
    built, err = call("build_model", {"title": "Vitals", "tree": REUSE_TREE, "estimate_id": named["estimate_id"],
                                      "project": "p-testing"})
    assert err is None, err
    assert json.loads(assembled(fake)[-1].content)["project"] == "p-testing"


def test_the_default_project_confirmed_builds_as_before(fake, tmp_path):
    mcp_server.configure(new_server(fake).client(), output_dir=tmp_path)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": REUSE_TREE})
    built, err = call("build_model", {"title": "Vitals", "tree": REUSE_TREE, "estimate_id": est["estimate_id"],
                                      "project": "p-default"})
    assert err is None, err
    assert "project" not in json.loads(assembled(fake)[-1].content)   # the run the person saw: the default


def test_build_and_deliver_checks_the_project_too(fake, tmp_path):
    mcp_server.configure(new_server(fake).client(), output_dir=tmp_path)
    est, _ = call("estimate_model", {"title": "Vitals", "tree": REUSE_TREE, "deliver": ["package"]})
    _, err = call("build_and_deliver", {"title": "Vitals", "tree": REUSE_TREE, "deliver": ["package"],
                                        "estimate_id": est["estimate_id"]})
    assert "project" in err
    _, err = call("build_and_deliver", {"title": "Vitals", "tree": REUSE_TREE, "deliver": ["package"],
                                        "estimate_id": est["estimate_id"], "project": "p-other"})
    assert "another project" in err and not assembled(fake)


def test_a_translation_without_the_project_is_refused(fake, tmp_path):
    mcp_server.configure(new_server(fake).client(), output_dir=tmp_path)
    _, err = call("translate_model", {"source": "abc", "language": "pt-BR"})
    assert "project" in err and not [c for c in fake.calls if c.url.path.endswith("/translate/")]


def test_the_descriptions_spell_out_gql_and_drop_the_private_default():
    text = json.dumps(manifest.TOOLS)
    assert "not GraphQL" in text and "private default project" not in text
