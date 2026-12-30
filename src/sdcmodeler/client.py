"""
A framework-free client for the SDCStudio API.

httpx and nothing else. Authentication is ``Authorization: Token
sdcstudio_build_...`` (a build key from Settings, API Keys; an older ``sdcs_``
key works too), read from ``SDCSTUDIO_API_KEY`` when not given. The public
catalog needs no key. Every money-spending call goes through
the server's wallet and key policy, which the client reports faithfully: a 402
is ``InsufficientCredits`` with the numbers in credits, a 403 with
``error_type`` ``key_scope`` or ``key_spend_limit`` is ``KeyPolicyRefused``, a
409 on assembly (a retired component) is ``AssemblyRefused``. The client never
funds a wallet: that is a person's act at the wallet page.

A charge above a build key's approval threshold waits for the person (SDCStudio
4.34.0): it is ``ApprovalRequired``, with the page to approve it on, and nothing
was spent. Once they approve, the same call sends the approval and spends once.

An SDCStudio that does not bill (``SDCSTUDIO_BILLING=false``, or ``billing=False``):
``SDCSTUDIO_URL`` is then required, with no default, so the key never leaves for
another service; estimates carry counts and never a price, and an estimate that
names a price is refused rather than trusted; ``key()`` replaces ``wallet()``.
``SDCSTUDIO_CA_BUNDLE`` verifies a deployment's own certificates, billing or not.
A 403 whose ``error_type`` is ``license_expired`` or ``license_invalid`` is
``LicenseRefused``: the deployment's license refused the request.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from sdcmodeler import pricing

DEFAULT_BASE_URL = "https://sdcstudio.axius-sdc.com"
#: The request header that carries an approval back to SDCStudio (fixed here, never taken from an answer).
APPROVAL_HEADER = "SDC-Approval"


def quoted(value: Any, limit: int = 300) -> str:
    """Server or modeler text inside our sentence, as a JSON string literal cut to ``limit`` characters (4.8.2)."""
    text = str(value)
    return json.dumps(text[:limit] + ("..." if len(text) > limit else ""), ensure_ascii=False)


#: The fields of an error body that say what went wrong, in the order they are read.
SERVER_TEXT_FIELDS = ("error", "detail", "reason", "message")


def server_text(body: Any) -> str:
    """
    What a server body says, quoted once (4.8.4): a plain string, or the ``error``, ``detail``, ``reason`` or
    ``message`` of an object (a value that is not a string as its JSON text), as one JSON string literal; any other
    body as its JSON text, quoted.
    """
    if isinstance(body, dict):
        for key in SERVER_TEXT_FIELDS:
            value = body.get(key)
            if value not in (None, "", [], {}):
                return quoted(value if isinstance(value, str) else _short(value, 1000))
    return quoted(body if isinstance(body, str) else _short(body, 1000))


_TOKEN = re.compile(r"[A-Za-z0-9_.:@+-]{1,128}")
_RELATIVE_ROUTE = re.compile(r"/(?!/)[^\s\"<>\\]{0,500}")


def token(value: Any) -> str:
    """A server code (a reason, an error type, a ct_id) inside our sentence: as it is when it is a token, else quoted (4.8.5)."""
    text = str(value)
    return text if _TOKEN.fullmatch(text) else quoted(text)


def relative_route(value: Any) -> str | None:
    """A route the server gave, when it is a path on the deployment (no host, no whitespace); else None (4.8.5)."""
    return value if isinstance(value, str) and _RELATIVE_ROUTE.fullmatch(value) else None


def _server_said(body: Any, fallback: str) -> str:
    """What the server said, quoted (it can name a title or a component), or our fixed ``fallback`` (4.8.3)."""
    if isinstance(body, dict) and any(body.get(k) not in (None, "", [], {}) for k in SERVER_TEXT_FIELDS):
        return server_text(body)
    return fallback


#: A path segment sdcmodeler puts into a route: an id or a token, never a separator or a dot segment.
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def segment(value: Any, name: str = "ct_id") -> str:
    """``value`` as one path segment of a route, after checking it is an id; anything else raises ValueError."""
    if not isinstance(value, str) or not _SEGMENT.fullmatch(value):
        raise ValueError(f"`{name}` is not an SDCStudio id: {quoted(value, 80)}")
    return value



def _safe_name(name: Any) -> bool:
    """Whether ``name`` is one plain file name: no directory part, not hidden, nothing a file system reads specially."""
    return (isinstance(name, str) and 0 < len(name) <= 255 and name not in (".", "..") and not name.startswith(".")
            and not any(c in name for c in '/\\\0:') and all(c.isprintable() for c in name))


def _save(dest_dir: str | Path, name: Any, fallback: str, content: bytes) -> Path:
    """Write ``content`` into ``dest_dir`` as ``name``, or as ``fallback`` when the server's name is not one plain file
    name. The file is opened without following a link, and the final path must lie inside ``dest_dir``."""
    chosen = name if _safe_name(name) else fallback
    if not _safe_name(chosen):
        raise ValueError(f"Cannot name the file to save: {chosen!r}")
    dest = Path(dest_dir); dest.mkdir(parents=True, exist_ok=True)
    path = dest / chosen
    if path.resolve().parent != dest.resolve():
        raise ValueError(f"{chosen} would be written outside {dest}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with open(fd, "wb") as f:
        f.write(content)
    return path


class SDCStudioError(Exception):
    """An SDCStudio response the client could not use; ``status`` and ``body`` carry what the server said."""

    def __init__(self, status: int, body: Any, message: str = ""):
        self.status = status
        self.body = body
        super().__init__(message or f"SDCStudio answered {status}: {server_text(body)}")


class ConfigurationError(ValueError):
    """The client's settings contradict each other or name no deployment."""


#: ``SDCSTUDIO_BILLING``: unset or one of these means the deployment bills; ``false`` (or ``0``, ``no``) means it
#: does not. Anything else is refused, so a typo never turns the money checks off.
BILLING_ON = frozenset({"", "true", "1", "yes"})
BILLING_OFF = frozenset({"false", "0", "no"})


def billing_setting(value: str | None) -> bool:
    """The value of ``SDCSTUDIO_BILLING`` as a bool; ``ConfigurationError`` for anything not recognised."""
    text = (value or "").strip().lower()
    if text in BILLING_ON:
        return True
    if text in BILLING_OFF:
        return False
    raise ConfigurationError(f"SDCSTUDIO_BILLING must be true or false, not {quoted(value, 40)}.")


class InsufficientCredits(SDCStudioError):
    """
    402: the wallet cannot pay. ``estimated_cost_credits`` and ``balance_credits`` are what to tell the person.

    Since SDCStudio's build-and-deliver release a run that cannot be funded also says why (``reason``:
    auto_reload_off, no_card, auto_reload_unconfirmed, ceiling, declined, reload_failed,
    organization_wallet, insufficient_funds), the ``shortfall_credits``, and the wallet page
    (``wallet_url``, relative to the deployment). Nothing was published and nothing charged.
    """

    def __init__(self, status: int, body: Any):
        b = body if isinstance(body, dict) else {}
        self.estimated_cost_credits = b.get("estimated_cost_credits")
        self.balance_credits = b.get("balance_credits")
        self.reason = b.get("reason")
        self.shortfall_credits = b.get("shortfall_credits")
        self.wallet_url = b.get("wallet_url")
        super().__init__(status, body, _server_said(b, "Insufficient credits."))


class KeyPolicyRefused(SDCStudioError):
    """403 with ``error_type`` ``key_scope`` or ``key_spend_limit``: the key, not the wallet, said no."""

    def __init__(self, status: int, body: Any):
        b = body if isinstance(body, dict) else {}
        self.error_type = b.get("error_type", "")
        super().__init__(status, body, _server_said(b, "The API key may not make this call."))


#: 403 answers about an approval: the first two wait for the person, the others end that approval.
APPROVAL_WAITING = frozenset({"approval_required", "approval_pending"})
APPROVAL_ENDED = {
    "approval_denied": "The person declined this spend in SDCStudio. Nothing was spent. Do not ask again unless they say so.",
    "approval_used": ("That approval was used already; each one spends once. An earlier send of this request may have "
                      "gone through: check the jobs, the model or the wallet before sending it again. This one spent nothing."),
    "approval_mismatch": ("The approval is not for this request with this key at this cost. Nothing was spent. "
                          "Sending the request without it asks the person for a new approval."),
    "approval_expired": ("The approval has expired. Nothing was spent. Sending the request without it asks the person "
                         "for a new approval."),
}


class ApprovalRequired(SDCStudioError):
    """
    403 ``approval_required`` (the charge is above what the build key may spend without approval) or
    ``approval_pending`` (asked, not approved yet); SDCStudio 4.34.0. Nothing was spent.

    ``approval_url`` is the page where the person, signed in, approves; ``approval_id`` the approval;
    ``estimated_cost_credits`` the cost (None while pending). Make the same call again on the same client once they
    have approved: it sends the approval by itself. In another process, pass ``approval_id`` to ``SDCStudioClient``.
    """

    def __init__(self, status: int, body: Any, base_url: str = ""):
        b = body if isinstance(body, dict) else {}
        self.error_type = b.get("error_type", "")
        self.approval_url = b.get("approval_url")
        self.approval_id = b.get("approval_id")
        self.estimated_cost_credits = b.get("estimated_cost_credits")
        cost = self.estimated_cost_credits
        if self.error_type == "approval_pending":
            what = "The person has not approved this spend yet."
        else:
            what = ((f"This costs {cost} credits, more" if type(cost) is int else "This costs more")
                    + " than this key may spend without the person's approval.")
        url = self.approval_url
        if isinstance(url, str) and url.startswith(base_url + "/") and relative_route(url[len(base_url):]):
            where = f"The person approves it at {url} (signed in to SDCStudio)."
        elif url:   # never offered as a link: sdcmodeler is not talking to that host
            where = (f"SDCStudio gave the approval page as {quoted(url)}, which is not on {base_url}; the person checks "
                     "that address before signing in there.")
        else:
            where = "The person approves it signed in to SDCStudio."
        super().__init__(status, body, f"{what} Nothing was spent. {where}")


class ApprovalRefused(SDCStudioError):
    """403: the approval sent with the request cannot pay for it. ``error_type`` is ``approval_denied``,
    ``approval_used``, ``approval_mismatch`` or ``approval_expired``. The client forgets that approval."""

    def __init__(self, status: int, body: Any):
        self.error_type = body["error_type"]
        super().__init__(status, body, APPROVAL_ENDED[self.error_type])


class AssemblyRefused(SDCStudioError):
    """409 on assembly: a retired component in the tree; the message names it."""


class TranslationRefused(SDCStudioError):
    """
    400 with ``error_type`` ``language`` (not a valid BCP 47 tag; SDCStudio 4.28.1), or 409 on translation
    (SDCStudio 4.28.0): ``error_type`` ``stale_estimate`` (the source, language, project or
    publish changed since the estimate), ``retired`` (with the ``successor`` to translate instead, or None) or
    ``same_language`` (the source is already in that language). Nothing was created or charged.
    """

    def __init__(self, status: int, body: Any):
        b = body if isinstance(body, dict) else {}
        self.error_type = b.get("error_type", "")
        self.successor = b.get("successor")
        super().__init__(status, body, _server_said(b, "Translation refused."))


class LicenseRefused(SDCStudioError):
    """The deployment's license refused the request (403, ``error_type`` ``license_expired`` or ``license_invalid``).
    Its administrator renews or replaces the license; nothing a client sends changes it."""

    ERROR_TYPES = ("license_expired", "license_invalid")

    def __init__(self, status: int, body: Any):
        self.error_type = body.get("error_type") if isinstance(body, dict) else None
        super().__init__(status, body, (
            f"The deployment's license stopped this request ({token(self.error_type)}): "
            f"{_server_said(body, 'refused')} The deployment's administrator renews or replaces the license."
        ))


def unbilled_local_estimate(tree: dict[str, Any], title: str = "") -> dict[str, Any]:
    """The local estimate with every price taken out, for a deployment that does not bill and a call without a key:
    what would be reused and minted, the problems, the counts, the share reused and the estimate_id (of the title and
    the tree, as such a deployment computes it)."""
    est = pricing.estimate_tree(tree, title)
    mint, reuse = est.get("mint", []), est.get("reuse", [])
    mint_clusters = sum(1 for m in mint if isinstance(m, dict) and m.get("data_type") == "Cluster")
    reused_leaves = sum(1 for r in reuse if not (isinstance(r, dict) and (r.get("cluster") or r.get("type") == "Cluster")))
    new_leaves = len(mint) - mint_clusters
    total = reused_leaves + new_leaves
    return {
        "estimate_id": est["estimate_id"],
        "title": title,
        "mode": est.get("mode") or ("mixed" if new_leaves else "reuse"),
        "reuse": reuse,
        "mint": mint,
        "problems": est.get("problems", []),
        "counts": {"reused": len(reuse), "mint_components": new_leaves, "mint_clusters": mint_clusters},
        "reuse_share": round(reused_leaves / total, 3) if total else None,
        "billing": "none",
        "key": None,
        "source": "local",
    }


def _short(body: Any, n: int = 200) -> str:
    text = body if isinstance(body, str) else json.dumps(body, default=str)
    return text[:n]


def _body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


class SDCStudioClient:
    """
    One SDCStudio, one key (or none), one httpx client.

    ``approval_id``: an approval the person gave to a request another process made (``ApprovalRequired.approval_id``);
    it is sent with this client's requests, and SDCStudio spends it only on the exact request it was asked for. Make a
    client for that one request: another charge above the threshold is answered ``approval_mismatch`` once.
    ``on_approval`` (an attribute, unset by default): called with the ``ApprovalRequired`` when a request waits for the
    person; return True once they have approved to send the same request again, anything else to raise.
    """

    #: Approvals remembered, one per waiting request; the oldest is dropped first.
    MAX_APPROVALS = 200

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        http: httpx.Client | None = None,
        timeout: float = 120.0,
        approval_id: str | None = None,
        billing: bool | None = None,
        ca_bundle: str | None = None,
    ):
        if approval_id is not None and not (isinstance(approval_id, str) and _TOKEN.fullmatch(approval_id)):
            raise ValueError(f"`approval_id` is not an SDCStudio approval id: {quoted(approval_id, 80)}")
        #: False for a deployment that does not bill (``SDCSTUDIO_BILLING=false``): no prices, no wallet.
        self.billing = billing_setting(os.environ.get("SDCSTUDIO_BILLING")) if billing is None else bool(billing)
        url = base_url or os.environ.get("SDCSTUDIO_URL")
        if not url and not self.billing:
            raise ConfigurationError(
                "Set SDCSTUDIO_URL to the deployment's address (for example https://sdcstudio.example.internal). "
                "With billing off there is no default: the key is never sent to another service."
            )
        self.base_url = (url or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("SDCSTUDIO_API_KEY")
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Token {self.api_key}"
        bundle = ca_bundle or os.environ.get("SDCSTUDIO_CA_BUNDLE")
        verify: Any = True
        if bundle:   # the deployment's own certificate authority
            import ssl
            verify = ssl.create_default_context(cafile=bundle)
        self._http = http or httpx.Client(base_url=self.base_url, headers=headers, timeout=timeout, verify=verify)
        if http is not None and self.api_key and "Authorization" not in http.headers:
            http.headers["Authorization"] = f"Token {self.api_key}"
        self._default_project_checked = False
        self.on_approval: Callable[[ApprovalRequired], bool] | None = None
        self._approval_id = approval_id
        self._approvals: OrderedDict[str, str] = OrderedDict()   # request -> the approval asked for it
        self._approvals_lock = threading.Lock()                  # over HTTP one client serves several threads

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ plumbing

    def _raise(self, resp: httpx.Response) -> None:
        if resp.is_success:
            return
        body = _body(resp)
        if resp.status_code == 403 and isinstance(body, dict) and body.get("error_type") in LicenseRefused.ERROR_TYPES:
            raise LicenseRefused(resp.status_code, body)
        if resp.status_code == 402:
            raise InsufficientCredits(resp.status_code, body)
        if resp.status_code == 403 and isinstance(body, dict) and body.get("error_type") in ("key_scope", "key_spend_limit"):
            raise KeyPolicyRefused(resp.status_code, body)
        error_type = self._approval_answer(resp)
        if error_type in APPROVAL_WAITING:
            raise ApprovalRequired(resp.status_code, body, self.base_url)
        if error_type:
            raise ApprovalRefused(resp.status_code, body)
        raise SDCStudioError(resp.status_code, body)

    @staticmethod
    def _approval_answer(resp: httpx.Response) -> str | None:
        """The ``error_type`` of a 403 about an approval, else None."""
        body = _body(resp) if resp.status_code == 403 else None
        error_type = body.get("error_type") if isinstance(body, dict) else None
        known = isinstance(error_type, str) and (error_type in APPROVAL_WAITING or error_type in APPROVAL_ENDED)
        return error_type if known else None

    def _request(self, method: str, path: str, *, json_body: Any = None, params: dict[str, Any] | None = None) -> httpx.Response:
        """
        Every call to SDCStudio. A request that waits for the person's approval is remembered by what SDCStudio binds
        the approval to (method, path and body), so the same request sent again carries ``SDC-Approval``. The approval is
        forgotten once the request succeeds or SDCStudio says it is over; it is kept through any other failure, so a
        request whose answer was lost cannot be paid for twice.
        """
        request = hashlib.sha256(json.dumps([method, path, json_body], sort_keys=True, separators=(",", ":"),
                                            default=str).encode()).hexdigest()
        while True:
            with self._approvals_lock:
                approval_id = self._approvals.get(request) or self._approval_id
            resp = self._http.request(method, path, json=json_body, params=params,
                                      headers={APPROVAL_HEADER: approval_id} if approval_id else None)
            answer = self._approval_answer(resp)
            if answer in APPROVAL_WAITING:
                self._remember_approval(request, _body(resp).get("approval_id"))
                if self.on_approval and self.on_approval(ApprovalRequired(403, _body(resp), self.base_url)) is True:
                    continue
            elif answer or resp.is_success:
                with self._approvals_lock:
                    self._approvals.pop(request, None)
                    if answer and approval_id == self._approval_id:
                        self._approval_id = None
            return resp

    def _remember_approval(self, request: str, approval_id: Any) -> None:
        if not isinstance(approval_id, str) or not _TOKEN.fullmatch(approval_id):
            return
        with self._approvals_lock:
            self._approvals[request] = approval_id
            self._approvals.move_to_end(request)
            while len(self._approvals) > self.MAX_APPROVALS:
                self._approvals.popitem(last=False)

    def _get(self, path: str, **params: Any) -> Any:
        resp = self._request("GET", path, params={k: v for k, v in params.items() if v not in (None, "")})
        self._raise(resp)
        return _body(resp)

    def _post(self, path: str, payload: dict | None = None) -> Any:
        resp = self._request("POST", path, json_body=payload or {})
        self._raise(resp)
        return _body(resp)

    def _fetch_bytes(self, path: str) -> tuple[bytes, str]:
        """GET a file route; follow the ``{"download_url"}`` pointer production answers for cloud storage, without the key."""
        resp = self._request("GET", path)
        self._raise(resp)
        if resp.headers.get("content-type", "").startswith("application/json"):
            data = _body(resp)
            if isinstance(data, dict) and data.get("download_url"):
                request = self._http.build_request("GET", data["download_url"])
                request.headers.pop("authorization", None)
                stored = self._http.send(request, follow_redirects=True)
                stored.raise_for_status()
                return stored.content, data.get("filename") or Path(str(data["download_url"])).name
            raise SDCStudioError(resp.status_code, data, "Expected a file, got JSON without a download_url.")
        disposition = resp.headers.get("content-disposition", "")
        name = disposition.split("filename=")[-1].strip('"; ') if "filename=" in disposition else Path(path.rstrip("/")).name
        return resp.content, name

    # ------------------------------------------------------------------ catalog (public)

    def search_components(self, query: str = "", *, type: str | None = None, project: str | None = None,
                          scope: str | None = None, page: int = 1, page_size: int = 50) -> dict[str, Any]:
        """
        Published components: ``{"count", "results": [{ct_id, label, description, component_type, project_name, reuse_ref, ...}]}``.

        ``scope`` (SDCStudio's build-and-deliver release): ``mine`` lists the caller's own published
        components first, private included, then the public catalog, each result marked ``scope``;
        ``public`` lists the public catalog only. Left out, the server decides: ``mine`` with a key,
        ``public`` without. ``mine`` needs a key; older deployments ignore the parameter.
        """
        if scope not in (None, "", "mine", "public"):
            raise ValueError("scope must be 'mine' or 'public'")
        if scope == "mine" and not self.api_key:
            raise ValueError("scope 'mine' needs an API key (SDCSTUDIO_API_KEY)")
        return self._get("/api/v1/catalog/components/", search=query, type=type, project=project, scope=scope,
                         page=page, page_size=page_size)

    def list_models(self, query: str = "", *, page: int = 1, page_size: int = 50) -> dict[str, Any]:
        """Published models in the public catalog."""
        return self._get("/api/v1/catalog/dms/", search=query, page=page, page_size=page_size)

    def get_model(self, ct_id: str) -> dict[str, Any]:
        """One published model: title, description, project, its components, and ``artifacts`` (type to route)."""
        return self._get(f"/api/v1/catalog/dm/{segment(ct_id)}/")

    def download_artifact(self, ct_id: str, kind: str, dest_dir: str | Path) -> Path:
        """Save one artifact of a published model (``xsd``, ``xml``, ``json``, ``jsonld``, ``html``, ``ttl``, ``shacl``, ``gql``, ``zip``) and return its path."""
        content, name = self._fetch_bytes(f"/api/v1/catalog/dm/{segment(ct_id)}/{segment(kind, 'kind')}/")
        return _save(dest_dir, name, f"dm-{ct_id}.{kind}", content)

    # ------------------------------------------------------------------ the modeler (key)

    def modeler(self) -> dict[str, Any]:
        """The key's Modeler: ``project_ct_id`` (the default project), ``projects``, preferences."""
        return self._get("/api/v1/auth/modeler/")

    def set_default_project(self, project_ct_id: str) -> dict[str, Any]:
        resp = self._request("PATCH", "/api/v1/auth/modeler/update/", json_body={"project_ct_id": project_ct_id})
        self._raise(resp)
        return _body(resp)

    def create_project(self, name: str, description: str = "") -> dict[str, Any]:
        return self._post("/api/v1/dmgen/projects/", {"name": name, "description": description})

    def ensure_default_project(self, name: str = "Agent models") -> str:
        """The Modeler's default project id, creating one when there is none (the PRD's 3.1.4, done client-side)."""
        m = self.modeler()
        if m.get("project_ct_id"):
            return m["project_ct_id"]
        project = self.create_project(name, "Models assembled by an agent through sdcmodeler.")
        self.set_default_project(project["ct_id"])
        return project["ct_id"]

    def project(self, ct_id: str) -> dict[str, Any]:
        """One project the key's user can see: its name, ``is_public`` and ``my_role`` in its team."""
        return self._get(f"/api/v1/dmgen/projects/{segment(ct_id, 'project')}/")

    def projects_you_are_in(self) -> list[dict[str, Any]]:
        """The projects the user owns or is on the team of; never public projects of other people."""
        body = self._get("/api/v1/dmgen/projects/", scope="owned_or_team", page_size=100)
        rows = body.get("results") if isinstance(body, dict) else body
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    # ------------------------------------------------------------------ ontologies (key; free)

    def ontologies(self, *, held: str | None = None, project: str | None = None, page: int = 1) -> dict[str, Any]:
        """One page of ontologies: ``held="me"`` for the user's own, ``project`` for those attached to one."""
        return self._get("/api/v1/dmgen/ontologies/", held=held, project=project, page=page)

    def ontology(self, ct_id: str) -> dict[str, Any]:
        return self._get(f"/api/v1/dmgen/ontologies/{segment(ct_id)}/")

    def download_ontology(self, ct_id: str) -> tuple[bytes, str]:
        """The stored file and its name."""
        return self._fetch_bytes(f"/api/v1/dmgen/ontologies/{segment(ct_id)}/file/")

    def upload_ontology(self, fields: dict[str, str], filename: str, content: bytes, media_type: str) -> dict[str, Any]:
        """Store an ontology (``sdcmodeler.ontologies`` checks and plans it first). ``is_public`` is refused here:
        making an ontology public is a person's act in SDCStudio."""
        if "is_public" in fields:
            raise ValueError("sdcmodeler uploads private ontologies only.")
        return self._send_file("/api/v1/dmgen/ontologies/", fields, filename, content, media_type)

    def replace_ontology_file(self, ct_id: str, filename: str, content: bytes, media_type: str) -> dict[str, Any]:
        return self._send_file(f"/api/v1/dmgen/ontologies/{segment(ct_id)}/replace-file/", {}, filename, content, media_type)

    def attach_ontology(self, ct_id: str, project: str) -> dict[str, Any]:
        return self._post(f"/api/v1/dmgen/ontologies/{segment(ct_id)}/projects/", {"project": segment(project, "project")})

    def _send_file(self, path: str, fields: dict[str, str], filename: str, content: bytes, media_type: str) -> Any:
        """A multipart request. It is free, so it never waits for an approval and never carries one."""
        resp = self._http.post(path, data=fields, files={"file": (filename, content, media_type)})
        self._raise(resp)
        return _body(resp)

    def wallet(self) -> dict[str, Any]:
        """``balance_credits`` and the auto-reload settings. Credits, at 1,000 per dollar."""
        if not self.billing:
            raise SDCStudioError(404, {"error": "This SDCStudio does not bill: there is no wallet."},
                                 "This SDCStudio does not bill: there is no wallet. key() shows this key's policy.")
        return self._get("/api/v1/wallet/")

    def key(self) -> dict[str, Any] | None:
        """This key's policy (``key_policy()``), the counterpart of ``wallet()`` on a deployment that does not bill."""
        return self.key_policy()

    def _refuse_when_not_billing(self, what: str) -> None:
        if not self.billing:
            raise ConfigurationError(f"{what} is not offered by an SDCStudio that does not bill (SDCSTUDIO_BILLING=false).")

    def key_policy(self) -> dict[str, Any] | None:
        """
        This key's own row from the key list (type, scopes, spend_limit_credits, spent_credits, auto_spend, expires_at),
        or None without a key. ``type`` is ``build``, ``run``, or None for a key from before SDCStudio 4.34.0. The row is
        the one whose ``prefix``, at whatever length the server shows it, starts this key.
        """
        if not self.api_key:
            return None
        for row in self._get("/api/v1/auth/api-tokens/").get("tokens", []):
            prefix = row.get("prefix")
            if isinstance(prefix, str) and prefix and self.api_key.startswith(prefix):
                return row
        return None

    # ------------------------------------------------------------------ building

    def estimate(self, tree: dict[str, Any], title: str = "", *, allow_retired: bool = False,
                 deliver: list[str] | None = None, publish: bool = True, generate: bool = True,
                 project: str = "") -> dict[str, Any]:
        """
        What the assembly would reuse, mint and cost.

        With a key, the server's estimate (``POST /api/v1/dmgen/assemble/estimate/``,
        SDCStudio 4.17.0): every leaf resolved as ``assemble/`` resolves it, problems
        named, the wallet's and the key's position, and the same ``estimate_id`` the
        local computation produces. Without a key, or against a deployment older
        than 4.17.0, the local estimate (``sdcmodeler.pricing``), marked
        ``"source": "local"``.

        ``deliver`` (a normalized list, see ``sdcmodeler.deliver.parse_deliver``) prices the run's
        deliverables too and joins the ``estimate_id``. A deployment with the build-and-deliver release
        answers ``deliver_credits``, ``build_credits``, ``will_publish``, ``funding`` and ``auto_spend``;
        an older one ignores ``deliver`` and answers the build alone, without those fields.

        ``publish`` False prices a draft build: no publication charges (SDCStudio 4.28.0). ``generate`` False
        is a published build without a package. Each is sent only when False, and the server's
        ``estimate_id`` covers both (SDCStudio 4.30.13), so ``assemble`` must be called with the same
        ``publish`` and ``generate``. A default run's ``estimate_id`` is unchanged.
        """
        if not self.billing:
            return self._unbilled_estimate(tree, title, allow_retired=allow_retired, deliver=deliver,
                                           publish=publish, generate=generate, project=project)
        local = pricing.estimate_tree(tree, title, deliver, publish, generate, project)
        if not self.api_key:
            local["source"] = "local"
            return local
        payload: dict[str, Any] = {"title": title, "data": tree}
        if allow_retired:
            payload["allow_retired"] = True
        if deliver:
            payload["deliver"] = list(deliver)
        if project:
            payload["project"] = project
        if not publish:
            payload["publish"] = False
        if not generate or not publish:
            payload["generate"] = False
        resp = self._request("POST", "/api/v1/dmgen/assemble/estimate/", json_body=payload)
        if resp.status_code == 404:
            local["source"] = "local"
            return local
        self._raise(resp)
        server = _body(resp)
        server["source"] = "server"
        return server

    def _unbilled_estimate(self, tree: dict[str, Any], title: str, *, allow_retired: bool, deliver: list[str] | None,
                           publish: bool, generate: bool, project: str) -> dict[str, Any]:
        """The estimate of a deployment that does not bill: counts, problems, the share reused, the estimate_id.

        Its ``estimate_id`` covers the title and the tree only, which is what such a deployment computes (it has no
        project choice and no deliverables). An answer that names a price is refused: the setting says this deployment
        does not bill, so a price means the setting is wrong, and the money checks stay on.
        """
        if deliver:
            raise ConfigurationError("Deliverables in one run are not offered by an SDCStudio that does not bill; "
                                     "build, then fetch the package or application.")
        if project:
            raise ConfigurationError("An SDCStudio that does not bill builds into the key owner's default project; "
                                     "it takes no project.")
        if not self.api_key:
            return unbilled_local_estimate(tree, title)
        payload: dict[str, Any] = {"title": title, "data": tree}
        if allow_retired:
            payload["allow_retired"] = True
        if not publish:
            payload["publish"] = False
        if not generate or not publish:
            payload["generate"] = False
        resp = self._request("POST", "/api/v1/dmgen/assemble/estimate/", json_body=payload)
        if resp.status_code == 404:
            return unbilled_local_estimate(tree, title)
        self._raise(resp)
        server = _body(resp)
        if not isinstance(server, dict) or server.get("billing") != "none" or any(
                k in server for k in ("total_credits", "mint_credits", "publish_credits", "wallet")):
            raise ConfigurationError(
                f"{self.base_url} answered with a price, but SDCSTUDIO_BILLING=false says it does not bill. Nothing was "
                "built. Unset SDCSTUDIO_BILLING to use this SDCStudio with its money checks."
            )
        server["source"] = "server"
        return server

    def assemble(self, title: str, tree: dict[str, Any], *, description: str = "",
                 contextual: dict | None = None, allow_retired: bool = False,
                 estimate_id: str | None = None, publish: bool = True, generate: bool = True,
                 deliver: list[str] | None = None, expected_total_credits: int | None = None,
                 project: str = "") -> dict[str, Any]:
        """
        POST ``/api/v1/dmgen/assemble/``.

        Every leaf existing: the server assembles, and with ``publish`` (default)
        publishes and with ``generate`` (default) builds the package, in one call;
        200 with the model, ``published``, ``generated`` and ``model_url``
        (``mode`` ``"reuse"``). Some leaves new: 202 with ``job_ct_id`` (SDCStudio
        4.17.0) to poll with ``job_status`` (``mode`` ``"mixed"``); when the
        pipeline completes, the job publishes bottom-up and generates as the flags
        asked (4.17.2) and its result says ``published`` and ``generated``.
        ``estimate_id`` is the id of the estimate the person saw; the server
        refuses a build whose tree no longer matches it (409 ``stale_estimate``,
        raised as ``AssemblyRefused``).

        ``deliver`` (build-and-deliver release): the server funds and holds the whole run first, then
        delivers each item once the model is published; the 200 body (reuse) or the job's result (mixed)
        carries ``delivered`` (``[{item, status: ready|failed, download, error?}]``) and
        ``deliver_charged_credits``. Pass the same list the estimate was made with.

        ``expected_total_credits`` is the total the person saw (SDCStudio 4.30.9): the server refuses a run that
        would cost more before anything is funded (409 ``cost_above_expected``, raised as ``AssemblyRefused``).
        An older server ignores it.
        """
        if not self.billing and (deliver or project or expected_total_credits is not None):
            raise ConfigurationError("An SDCStudio that does not bill takes no deliverables, project or total: "
                                     "it builds into the key owner's default project and charges nothing.")
        # assemble/ needs the Modeler's default project and answers 400 without one;
        # the PRD's "default project created on first use" (3.1.4) is done here,
        # once per client, until the server does it.
        if not self._default_project_checked:
            self.ensure_default_project()
            self._default_project_checked = True
        # The server refuses a blank description ("may not be blank") but accepts its
        # absence, so an empty one is left out.
        payload: dict[str, Any] = {"title": title, "data": tree}
        if description:
            payload["description"] = description
        if contextual:
            payload["contextual"] = contextual
        if allow_retired:
            payload["allow_retired"] = True
        if estimate_id:
            payload["estimate_id"] = estimate_id
        if deliver:
            payload["deliver"] = list(deliver)
        if project:   # the ct_id the estimate was made with (SDCStudio 4.33.0; remote MCP PRD 3.19)
            payload["project"] = project
        if expected_total_credits is not None:
            payload["expected_total_credits"] = int(expected_total_credits)
        if not publish:
            payload["publish"] = False
        if not generate or not publish:
            payload["generate"] = False
        resp = self._request("POST", "/api/v1/dmgen/assemble/", json_body=payload)
        if resp.status_code == 409:
            body = _body(resp)
            if isinstance(body, dict) and body.get("error_type") == "cost_above_expected":
                total, expected = body.get("total_credits"), body.get("expected_total_credits")
                figures = (f" at {total} credits, more than the {expected} the person saw"
                           if isinstance(total, int) and isinstance(expected, int) else " above the total the person saw")
                raise AssemblyRefused(409, body, (
                    f"Nothing was built or charged: the server prices this run{figures}. "
                    "Estimate again and show the person the new total before building."))
            raise AssemblyRefused(409, body, _server_said(body, "Assembly refused."))
        self._raise(resp)
        data = _body(resp)
        data = dict(data) if isinstance(data, dict) else {"result": data}
        data["mode"] = "mixed" if resp.status_code == 202 else "reuse"
        self._absolute_bench_url(data)
        return data

    def _absolute_bench_url(self, data: Any) -> None:
        """SDCStudio gives ``bench_url`` (the page that opens a draft on the Bench) as a path; make it a full URL."""
        if isinstance(data, dict):
            url = data.get("bench_url")
            if isinstance(url, str) and url.startswith("/"):
                data["bench_url"] = self.base_url + url

    # ------------------------------------------------------------------ translating (SDCStudio 4.28.0)

    @staticmethod
    def _translate_payload(source: str, language: str, project: str | None, publish: bool) -> dict[str, Any]:
        # publish goes out explicitly, true or false: publication is permanent and charged, so the
        # server's default is never relied on. Estimate and translation send the same body, so the id matches.
        payload: dict[str, Any] = {"source": source, "language": language, "publish": bool(publish)}
        if project:
            payload["project"] = project
        return payload

    def _translate_post(self, path: str, payload: dict[str, Any]) -> Any:
        resp = self._request("POST", path, json_body=payload)
        if resp.status_code == 404 and not isinstance(_body(resp), dict):
            raise SDCStudioError(404, _body(resp), "This deployment does not translate (needs SDCStudio 4.28.0).")
        body = _body(resp)
        if resp.status_code == 409 or (resp.status_code == 400 and isinstance(body, dict)
                                        and body.get("error_type") == "language"):
            raise TranslationRefused(resp.status_code, body)
        self._raise(resp)
        return _body(resp)

    def translate_estimate(self, source: str, language: str, *, project: str | None = None,
                           publish: bool = True) -> dict[str, Any]:
        """
        What translating a published model or component into ``language`` would reuse, copy and cost. Spends nothing.

        ``POST /api/v1/dmgen/translate/estimate/``: ``estimate_id`` (binding source, language, project and
        publish), ``source`` ({ct_id, kind: model|component, type, label, lang}), ``project``, ``reuse``
        (existing translations, free, each marked ``published``), ``copy``, ``unanchored`` (enumeration values
        without a definition IRI), ``model_credits``, ``draft_credits``, ``publish_credits``, ``total_credits``,
        ``funding``, ``auto_spend``, ``within_key_limit`` and ``problems``. ``project`` defaults, on the server,
        to the caller's default project. Needs a key; there is no local estimate.
        """
        self._refuse_when_not_billing("Translation")
        if not self.api_key:
            raise ValueError("Translating needs an API key (SDCSTUDIO_API_KEY).")
        return self._translate_post("/api/v1/dmgen/translate/estimate/",
                                    self._translate_payload(source, language, project, publish))

    def translate_languages(self, q: str = "") -> Any:
        """Language tags from the IANA registry matching ``q`` by name or tag (SDCStudio 4.28.1). Free."""
        return self._get("/api/v1/dmgen/translate/languages/", q=q)

    def translate(self, source: str, language: str, *, project: str | None = None, publish: bool = True,
                  estimate_id: str | None = None) -> dict[str, Any]:
        """
        Translate a published model or component (``POST /api/v1/dmgen/translate/``). The server funds and holds
        the whole run first (a 402 is ``InsufficientCredits`` with its ``reason``) and answers 202 with
        ``job_ct_id``; poll it with ``job_status`` or ``wait_for_job``. ``publish=False`` makes drafts only, for
        review. A 409 is ``TranslationRefused``. Pass the ``estimate_id`` the person saw, with the same arguments.
        """
        self._refuse_when_not_billing("Translation")
        payload = self._translate_payload(source, language, project, publish)
        if estimate_id:
            payload["estimate_id"] = estimate_id
        return self._translate_post("/api/v1/dmgen/translate/", payload)

    def job_status(self, job_ct_id: str) -> dict[str, Any]:
        """
        The job resource (SDCStudio 4.17.0): ``status`` (queued, running, completed,
        failed), ``step``, ``cost_credits``, ``result`` with the model's links on
        completion (``bench_url`` made a full URL), ``error`` on failure.
        """
        job = self._get(f"/api/v1/jobs/{segment(job_ct_id, 'job_ct_id')}/")
        if isinstance(job, dict):
            self._absolute_bench_url(job.get("result"))
        return job

    def wait_for_job(self, job_ct_id: str, *, timeout: float = 900.0, interval: float = 3.0,
                     max_interval: float = 20.0) -> dict[str, Any]:
        """
        Poll the job until it is ``completed`` or ``failed`` (or ``timeout`` seconds pass).

        Backs off from ``interval`` to ``max_interval``. Returns the last job
        record; raises ``TimeoutError`` with it attached when time runs out.
        """
        import time

        deadline = time.monotonic() + timeout
        wait = interval
        while True:
            job = self.job_status(job_ct_id)
            if job.get("status") in ("completed", "failed"):
                return job
            if time.monotonic() >= deadline:
                err = TimeoutError(f"Job {job_ct_id} still {job.get('status')} after {timeout:.0f}s")
                err.job = job  # type: ignore[attr-defined]
                raise err
            time.sleep(wait)
            wait = min(max_interval, wait * 1.5)

    def jobs(self, *, kind: str | None = None, data_source_ct_id: str | None = None) -> dict[str, Any]:
        """The caller's jobs, newest first; narrowed by ``kind`` or ``data_source_ct_id``."""
        return self._get("/api/v1/jobs/", kind=kind, data_source=data_source_ct_id)

    def pipeline_status(self, data_source_ct_id: str) -> dict[str, Any]:
        """The pipeline's own status for a data source, for deployments older than 4.17.0."""
        return self._get(f"/api/v1/uploader/api/data-sources/{segment(data_source_ct_id, 'data_source_ct_id')}/workflow_status/")

    def publish_model(self, ct_id: str) -> dict[str, Any]:
        return self._post(f"/api/v1/dmgen/dms/{segment(ct_id)}/publish/")

    def generate_package(self, ct_id: str, *, as_job: bool = False) -> dict[str, Any]:
        """Build the published model's package (free). ``as_job`` answers a job to poll instead of waiting (4.17.0)."""
        return self._post(f"/api/v1/dmgen/dms/{segment(ct_id)}/generate/", {"async": True} if as_job else {})

    def download_package(self, ct_id: str, dest_dir: str | Path) -> Path:
        content, name = self._fetch_bytes(f"/api/v1/dmgen/dms/{segment(ct_id)}/download_package/")
        return _save(dest_dir, name, f"package-{ct_id}.zip", content)

    def generate_app(self, ct_id: str, profile: str = "lightweight", *, as_job: bool = False) -> dict[str, Any]:
        """Generate the application (free). ``profile`` is ``lightweight`` or ``enterprise``; ``as_job`` answers a job to poll (4.17.0)."""
        if profile not in ("lightweight", "enterprise"):
            raise ValueError("profile must be 'lightweight' or 'enterprise'")
        payload: dict[str, Any] = {"profile": profile}
        if as_job:
            payload["async"] = True
        return self._post(f"/api/v1/dmgen/dms/{segment(ct_id)}/generate_app/", payload)

    def supabase_kit(self, ct_id: str) -> dict[str, Any]:
        """
        The published model's governed data kit for Supabase, as data (SDCStudio 4.26.0): its files by path,
        the base migration and the model's, unversioned, and ``charged``. ``sdcmodeler.kits.write_kit`` writes
        it into a project. Charged as the application is: the first download of a model by a user, kit or
        application, costs 1,500 credits; later ones are free.
        """
        return self._get(f"/api/v1/dmgen/dms/{segment(ct_id)}/supabase_kit/")

    def download_app(self, ct_id: str, dest_dir: str | Path, profile: str = "lightweight") -> tuple[Path, bool | None]:
        """
        Save the generated application and return ``(path, charged)``.

        The first download of a model by a user costs 1,500 credits; later
        downloads of the same model are free (SDCStudio 4.16.0). ``charged`` is
        what the server reported, or None when it streamed the file without saying.
        """
        route = "download_app" if profile == "lightweight" else "download_enterprise_app"
        resp = self._request("GET", f"/api/v1/dmgen/dms/{segment(ct_id)}/{route}/")
        self._raise(resp)
        charged: bool | None = None
        if resp.headers.get("content-type", "").startswith("application/json"):
            data = _body(resp)
            charged = data.get("charged") if isinstance(data, dict) else None
            request = self._http.build_request("GET", data["download_url"])
            request.headers.pop("authorization", None)
            stored = self._http.send(request, follow_redirects=True)
            stored.raise_for_status()
            content, name, fallback = stored.content, data.get("filename"), f"app-{ct_id}.zip"
        else:
            content, name, fallback = resp.content, None, f"app-{ct_id}-{profile}.zip"
        return _save(dest_dir, name, fallback, content), charged
