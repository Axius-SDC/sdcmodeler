"""
A framework-free client for the SDCStudio API.

httpx and nothing else. Authentication is ``Authorization: Token sdcs_...``
(an API key from Settings, API Keys), read from ``SDCSTUDIO_API_KEY`` when not
given. The public catalog needs no key. Every money-spending call goes through
the server's wallet and key policy, which the client reports faithfully: a 402
is ``InsufficientCredits`` with the numbers in credits, a 403 with
``error_type`` ``key_scope`` or ``key_spend_limit`` is ``KeyPolicyRefused``, a
409 on assembly (a retired component) is ``AssemblyRefused``. The client never
funds a wallet: that is a person's act at the wallet page.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import httpx

from sdcmodeler import pricing

DEFAULT_BASE_URL = "https://sdcstudio.axius-sdc.com"
KEY_PREFIX_SHOWN = 12   # "sdcs_" and the first seven hex characters, as the key list shows them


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


def _short(body: Any, n: int = 200) -> str:
    text = body if isinstance(body, str) else json.dumps(body, default=str)
    return text[:n]


def _body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


class SDCStudioClient:
    """One SDCStudio, one key (or none), one httpx client."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        http: httpx.Client | None = None,
        timeout: float = 120.0,
    ):
        self.base_url = (base_url or os.environ.get("SDCSTUDIO_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("SDCSTUDIO_API_KEY")
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Token {self.api_key}"
        self._http = http or httpx.Client(base_url=self.base_url, headers=headers, timeout=timeout)
        if http is not None and self.api_key and "Authorization" not in http.headers:
            http.headers["Authorization"] = f"Token {self.api_key}"
        self._default_project_checked = False

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ plumbing

    def _raise(self, resp: httpx.Response) -> None:
        if resp.is_success:
            return
        body = _body(resp)
        if resp.status_code == 402:
            raise InsufficientCredits(resp.status_code, body)
        if resp.status_code == 403 and isinstance(body, dict) and body.get("error_type") in ("key_scope", "key_spend_limit"):
            raise KeyPolicyRefused(resp.status_code, body)
        raise SDCStudioError(resp.status_code, body)

    def _get(self, path: str, **params: Any) -> Any:
        resp = self._http.get(path, params={k: v for k, v in params.items() if v not in (None, "")})
        self._raise(resp)
        return _body(resp)

    def _post(self, path: str, payload: dict | None = None) -> Any:
        resp = self._http.post(path, json=payload or {})
        self._raise(resp)
        return _body(resp)

    def _fetch_bytes(self, path: str) -> tuple[bytes, str]:
        """GET a file route; follow the ``{"download_url"}`` pointer production answers for cloud storage, without the key."""
        resp = self._http.get(path)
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
        resp = self._http.patch("/api/v1/auth/modeler/update/", json={"project_ct_id": project_ct_id})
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

    def wallet(self) -> dict[str, Any]:
        """``balance_credits`` and the auto-reload settings. Credits, at 1,000 per dollar."""
        return self._get("/api/v1/wallet/")

    def key_policy(self) -> dict[str, Any] | None:
        """This key's own row from the key list (scopes, spend_limit_credits, spent_credits, expires_at), or None without a key."""
        if not self.api_key:
            return None
        prefix = self.api_key[:KEY_PREFIX_SHOWN]
        for row in self._get("/api/v1/auth/api-tokens/").get("tokens", []):
            if row.get("prefix") == prefix:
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
        resp = self._http.post("/api/v1/dmgen/assemble/estimate/", json=payload)
        if resp.status_code == 404:
            local["source"] = "local"
            return local
        self._raise(resp)
        server = _body(resp)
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
        resp = self._http.post("/api/v1/dmgen/assemble/", json=payload)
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
        resp = self._http.post(path, json=payload)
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
        resp = self._http.get(f"/api/v1/dmgen/dms/{segment(ct_id)}/{route}/")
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
