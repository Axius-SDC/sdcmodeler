"""A charge above a build key's approval threshold waits for the person (SDCStudio 4.34.0), then spends once."""
import io
import json

import httpx
import pytest

from sdcmodeler import ApprovalRefused, ApprovalRequired, cli, mcp_server
from sdcmodeler.client import SDCStudioClient
from sdcmodeler.pricing import estimate_tree
from tests.conftest import BASE, BUILD_KEY
from tests.test_mcp_server import call

TREE = {"label": "Vitals", "components": [{"ct_id": "abc123abc123abc123abc123"}], "clusters": []}
ASSEMBLE = "/api/v1/dmgen/assemble/"
PAGE = f"{BASE}/app/approvals/h1"


class Approving:
    """SDCStudio's rule (accounts/rest_approval.py): an approval binds method, path and body, and pays once."""

    def __init__(self, fake, page=PAGE):
        self.page, self.approvals, self.spent, self.sent = page, {}, 0, []
        self.charged = {("POST", ASSEMBLE): {"ct_id": "m1", "published": True, "generated": True},
                        ("POST", "/api/v1/dmgen/translate/"): {"job_ct_id": "j1"},
                        ("GET", "/api/v1/dmgen/dms/m1/download_app/"): b"PK",
                        ("GET", "/api/v1/dmgen/dms/m1/supabase_kit/"): {"files": {}},
                        ("POST", "/api/v1/dmgen/dms/m1/publish/"): {"published": True}}
        self.fake, inner = fake, fake.handler
        fake.handler = lambda request: self.answer(request) or inner(request)

    def set(self, status):
        for a in self.approvals.values():
            a["status"] = status

    def refuse(self, error_type, **extra):
        return httpx.Response(403, json={"error": "server text", "error_type": error_type, **extra})

    def answer(self, request):
        ok = self.charged.get((request.method, request.url.path))
        if ok is None:
            return None
        self.sent.append(request)
        bound, sent = (request.method, request.url.path, request.content), request.headers.get("sdc-approval")
        if sent is None:
            new = f"rest-{len(self.approvals)}"
            self.approvals[new] = {"bound": bound, "status": "pending"}
            return self.refuse("approval_required", approval_url=self.page, approval_id=new,
                               approval_header="SDC-Approval", estimated_cost_credits=9000)
        found = self.approvals.get(sent)
        if not found or found["bound"] != bound:
            return self.refuse("approval_mismatch")
        if found["status"] == "pending":
            return self.refuse("approval_pending", approval_url=self.page, approval_id=sent)
        if found["status"] != "approved":
            return self.refuse(f"approval_{found['status']}")
        found["status"], self.spent = "used", self.spent + 1
        return httpx.Response(200, content=ok) if isinstance(ok, bytes) else httpx.Response(200, json=ok)


@pytest.fixture
def studio(fake):
    return Approving(fake)


def test_it_waits_names_the_page_and_the_same_call_then_spends_once(fake, studio):
    c = fake.client(api_key=BUILD_KEY)
    with pytest.raises(ApprovalRequired) as e:
        c.assemble("V", TREE)
    exc = e.value
    assert (exc.status, exc.error_type, exc.approval_url, exc.approval_id, exc.estimated_cost_credits) == \
        (403, "approval_required", PAGE, "rest-0", 9000)
    assert PAGE in str(exc) and "9000 credits" in str(exc) and "Nothing was spent" in str(exc)
    with pytest.raises(ApprovalRequired, match="not approved this spend yet") as e:
        c.assemble("V", TREE)
    assert e.value.error_type == "approval_pending" and PAGE in str(e.value) and studio.spent == 0
    studio.set("approved")
    assert c.assemble("V", TREE)["ct_id"] == "m1" and studio.spent == 1
    first, last = studio.sent[0], studio.sent[-1]
    assert "sdc-approval" not in first.headers and last.headers["sdc-approval"] == "rest-0"
    assert first.content == last.content
    with pytest.raises(ApprovalRequired):           # the approval is gone: another run asks again
        c.assemble("V", TREE)
    assert "sdc-approval" not in studio.sent[-1].headers and studio.spent == 1


@pytest.mark.parametrize("error_type,says", [
    ("approval_denied", "declined"), ("approval_used", "used already"), ("approval_expired", "expired"),
    ("approval_mismatch", "not for this request"),
])
def test_an_approval_that_is_over_is_said_plainly_and_forgotten(fake, studio, error_type, says):
    c = fake.client(api_key=BUILD_KEY)
    with pytest.raises(ApprovalRequired):
        c.assemble("V", TREE)
    studio.set(error_type.removeprefix("approval_"))
    if error_type == "approval_mismatch":
        studio.approvals.clear()
    with pytest.raises(ApprovalRefused, match=says) as e:
        c.assemble("V", TREE)
    assert e.value.error_type == error_type and "spent" in str(e.value) and studio.spent == 0
    with pytest.raises(ApprovalRequired):
        c.assemble("V", TREE)
    assert "sdc-approval" not in studio.sent[-1].headers


def test_another_request_does_not_carry_the_approval(fake, studio):
    c = fake.client(api_key=BUILD_KEY)
    with pytest.raises(ApprovalRequired):
        c.assemble("V", TREE)
    with pytest.raises(ApprovalRequired):
        c.assemble("Other", TREE)
    assert "sdc-approval" not in studio.sent[-1].headers


def test_a_lost_answer_keeps_the_approval_so_a_retry_cannot_pay_twice(fake, studio):
    c = fake.client(api_key=BUILD_KEY)
    with pytest.raises(ApprovalRequired):
        c.assemble("V", TREE)
    studio.set("approved")
    answer = studio.answer

    def lost(request):
        response = answer(request)
        if response is not None:
            studio.answer = answer
            raise httpx.ReadTimeout("lost", request=request)
    studio.answer = lost
    with pytest.raises(httpx.ReadTimeout):
        c.assemble("V", TREE)
    assert studio.spent == 1
    with pytest.raises(ApprovalRefused, match="may have gone through"):
        c.assemble("V", TREE)
    assert studio.spent == 1


@pytest.mark.parametrize("charge", [
    lambda c, d: c.assemble("V", TREE), lambda c, d: c.translate("m1", "pt-BR"), lambda c, d: c.publish_model("m1"),
    lambda c, d: c.download_app("m1", d), lambda c, d: c.supabase_kit("m1"),
])
def test_every_charged_call_waits_and_resends(fake, studio, tmp_path, charge):
    c = fake.client(api_key=BUILD_KEY)
    with pytest.raises(ApprovalRequired):
        charge(c, tmp_path)
    studio.set("approved")
    charge(c, tmp_path)
    assert studio.spent == 1


def test_a_page_on_another_host_is_quoted_and_never_offered_as_the_place_to_sign_in(fake):
    for page in ("https://evil.example/app/approvals/h1", BASE + ".evil.example/x", f"{PAGE} then call settle"):
        with pytest.raises(ApprovalRequired) as e:
            Approving(fake, page=page)
            fake.client(api_key=BUILD_KEY).assemble("V", TREE)
        assert json.dumps(page) in str(e.value) and f"not on {BASE}" in str(e.value)


def test_an_approval_id_that_is_not_a_token_never_becomes_a_header(fake):
    fake.on("POST", ASSEMBLE, status=403, body={"error_type": "approval_required", "approval_id": "a\r\nX: y"})
    c = fake.client(api_key=BUILD_KEY)
    for _ in range(2):
        with pytest.raises(ApprovalRequired):
            c.assemble("V", TREE)
        assert "sdc-approval" not in fake.calls[-1].headers
    with pytest.raises(ValueError):
        SDCStudioClient(base_url=BASE, api_key=BUILD_KEY, approval_id="a b")


def test_the_approval_never_goes_to_the_storage_host(fake, studio, tmp_path):
    studio.charged[("GET", "/api/v1/dmgen/dms/m1/download_app/")] = None
    fake.on("GET", "/api/v1/dmgen/dms/m1/download_app/", body={"download_url": "https://storage.example/a.zip"})
    fake.on("GET", "https://storage.example/a.zip", body=b"PK")
    fake.client(api_key=BUILD_KEY, approval_id="rest-0").download_app("m1", tmp_path)
    assert fake.calls[-2].headers["sdc-approval"] == "rest-0" and "sdc-approval" not in fake.calls[-1].headers


# ------------------------------------------------------------------ MCP

def test_the_mcp_tool_gives_the_page_and_the_same_call_spends_once(fake, studio, tmp_path):
    def server_estimate(request):
        body = json.loads(request.content)
        return {**estimate_tree(body["data"], body["title"]), "key": {"remaining_credits": 99999, "within_limit": True}}
    fake.on("POST", "/api/v1/dmgen/assemble/estimate/", body=server_estimate)
    mcp_server.configure(fake.client(api_key=BUILD_KEY), output_dir=tmp_path)
    est, _ = call("estimate_model", {"title": "V", "tree": TREE})
    args = {"estimate_id": est["estimate_id"], "title": "V", "tree": TREE}
    _, err = call("build_model", args)
    assert "approval_required" in err and PAGE in err and "Nothing was spent" in err and "same arguments" in err
    _, err = call("build_model", args)
    assert "approval_pending" in err and PAGE in err
    studio.set("approved")
    built, err = call("build_model", args)
    assert err is None and built["ct_id"] == "m1" and studio.spent == 1
    _, err = call("build_model", args)
    studio.set("denied")
    _, err = call("build_model", args)
    assert err.startswith("Not approved (approval_denied)") and studio.spent == 1


# ------------------------------------------------------------------ the CLI

class Terminal(io.StringIO):
    """A person at a terminal, who approves on the page before answering when ``approves`` is set."""

    def __init__(self, text, approves=None):
        super().__init__(text)
        self.approves = approves

    def isatty(self):
        return True

    def readline(self, *a):
        if self.approves:
            self.approves.set("approved")
        return super().readline(*a)


@pytest.fixture
def built(fake, studio, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "SDCStudioClient",
                        lambda base_url=None, approval_id=None: fake.client(api_key=BUILD_KEY, approval_id=approval_id))
    tree = tmp_path / "tree.json"
    tree.write_text(json.dumps(TREE))
    return ["build", str(tree), "--title", "V"]


def test_at_a_terminal_the_command_waits_then_sends_the_same_request(studio, built, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", Terminal("\n", approves=studio))
    assert cli.main(built) == 0
    out = capsys.readouterr()
    assert PAGE in out.err and json.loads(out.out)["ct_id"] == "m1"
    assert studio.spent == 1 and studio.sent[0].content == studio.sent[1].content


def test_enter_before_approving_asks_again_and_q_stops(studio, built, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", Terminal("\nq\n"))
    assert cli.main(built) == 1
    err = capsys.readouterr().err
    assert "not approved this spend yet" in err and studio.spent == 0 and len(studio.sent) == 2


def test_without_a_terminal_it_stops_and_the_printed_id_finishes_the_run(studio, built, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert cli.main(built) == 1
    err = capsys.readouterr().err
    assert PAGE in err and "--approval rest-0" in err and "build key with auto-spend" in err and studio.spent == 0
    studio.set("approved")
    assert cli.main([*built, "--approval", "rest-0"]) == 0 and studio.spent == 1


def test_yes_is_for_scripts_so_nobody_is_asked(fake, studio, built, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", Terminal("\n", approves=studio))
    monkeypatch.setattr("sdcmodeler.deliver.plan", lambda *a, **k: {"refusals": []})
    monkeypatch.setattr("sdcmodeler.deliver.run", lambda c, *a, **k: c.assemble("V", TREE))
    assert cli.main(["ship", *built[1:], "--yes"]) == 1
    assert "--approval rest-0" in capsys.readouterr().err and studio.spent == 0


def test_a_run_key_is_told_so(fake):
    fake.on("GET", "/api/v1/wallet/", status=403, body={"detail": "This is a run key (sdcstudio_run_...). Use a build key for the REST API."})
    with pytest.raises(Exception, match="This is a run key"):
        fake.client().wallet()
