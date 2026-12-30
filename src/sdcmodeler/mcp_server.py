"""
``sdcmodeler mcp``: an MCP stdio server over the SDCStudio client.

JSON-RPC 2.0 over stdio, one object per line, no MCP SDK, the way sdcvalidator,
sdcgovernance and sdcreceipt are built. The server carries the product policy
the client deliberately does not (SDCStudio's agent-path PRD, 3.2):

- **No spend without an estimate shown.** ``build_model`` takes the
  ``estimate_id`` that ``estimate_model`` returned for the same title and tree
  in this process; without it, or with a stale one, it refuses. The agent has
  to put the number in front of the person before anything is built.
- **Stop at the key's limit.** When the key carries a spending limit, a build
  whose estimate exceeds what the key may still spend is refused here, before
  the server is asked.
- **Never pay.** A 402 is reported with the wallet page's address and the tool
  stops. No tool takes a URL or a payment method.
- **One approval per run.** ``build_and_deliver`` takes the ``estimate_id``
  that ``estimate_model`` returned with the same ``deliver``, whose total covers
  the build and the deliverables, and refuses before the build when the wallet
  or the key cannot pay that total (``sdcmodeler.deliver``). A key the person
  created with auto-spend in SDCStudio (read from the server, never from an
  argument) runs it without a prior estimate, within the person's settings.
- **A large spend waits for the person.** Above a build key's approval
  threshold SDCStudio asks the person to approve on its own page; the tool
  gives the link, nothing is spent, and the same call made again after they
  approve sends the approval (the client remembers it).
- **The same for a translation.** ``estimate_translation`` never spends, even
  with auto-spend; ``translate_model`` takes the ``estimate_id`` it returned
  for the same source, language, project and review, or runs on an auto-spend key.

Configuration is the environment the server starts with: ``SDCSTUDIO_API_KEY``
(the key from Settings, API Keys) and ``SDCSTUDIO_URL`` (the deployment; the
production service by default). The key never travels through a tool argument.
"""
from __future__ import annotations

import contextvars
import json
import os
import sys
import threading
from collections import OrderedDict
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

from sdcmodeler import __version__
from sdcmodeler.client import (
    ApprovalRefused,
    ApprovalRequired,
    AssemblyRefused,
    ConfigurationError,
    InsufficientCredits,
    KeyPolicyRefused,
    LicenseRefused,
    SDCStudioClient,
    SDCStudioError,
    TranslationRefused,
    _TOKEN,
    relative_route,
    token,
)
from sdcmodeler import deliver as runs
from sdcmodeler.deliver import _problem_text
from sdcmodeler import ontologies
from sdcmodeler import translate as translations
from sdcmodeler.kits import KitConflictError, write_kit
from sdcmodeler.manifest import (  # one source with any mirror
    NO_BILLING_TOOLS, SERVER_NAME, TOOLS, instructions, no_billing_instructions, quote_catalog, quote_item, quote_result,
)
from sdcmodeler.pricing import DOWNLOAD_APP_CREDITS

JSONRPC_VERSION = "2.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-11-25")
MCP_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[-1]
SERVER_VERSION = __version__

_client: SDCStudioClient | None = None
#: Over HTTP (4.9.0) each request carries its own key: the client bound for this request, and which key's
#: estimates it may build on. Over stdio both stay unset and the process's client and one set of stores serve.
_request_client: contextvars.ContextVar[SDCStudioClient | None] = contextvars.ContextVar("sdcmodeler_client", default=None)
_request_key_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("sdcmodeler_key_id", default=None)
#: True while the HTTP transport serves: then no call runs without a request's own key (the environment's is never used).
_http_mode = False
#: The HTTP server listens on a network address (``--expose``): it then reads no files for its callers.
_exposed = False
#: How long a run waits for its job before answering in_flight (shorter over HTTP, where callers time out).
_wait_timeout = 900.0


class _PerKeyStore(MutableMapping):
    """
    A store of what a person was shown, kept apart per API key (over stdio there is one): a build or translation
    follows only an estimate made with the same key. Bounded: the oldest keys and entries are dropped first.
    """

    MAX_KEYS = 64
    MAX_ENTRIES = 200

    def __init__(self) -> None:
        self._by_key: OrderedDict[str | None, OrderedDict] = OrderedDict()
        self._lock = threading.Lock()

    def _bucket(self) -> OrderedDict:
        key_id = _request_key_id.get()
        with self._lock:
            bucket = self._by_key.get(key_id)
            if bucket is None:
                bucket = self._by_key[key_id] = OrderedDict()
                while len(self._by_key) > self.MAX_KEYS:
                    self._by_key.popitem(last=False)
            else:
                self._by_key.move_to_end(key_id)
            return bucket

    def __getitem__(self, k):
        return self._bucket()[k]

    def __setitem__(self, k, v):
        bucket = self._bucket()
        with self._lock:
            bucket[k] = v
            bucket.move_to_end(k)
            while len(bucket) > self.MAX_ENTRIES:
                bucket.popitem(last=False)

    def __delitem__(self, k):
        del self._bucket()[k]

    def __iter__(self):
        return iter(list(self._bucket()))

    def __len__(self):
        return len(self._bucket())

    def clear(self) -> None:
        with self._lock:
            self._by_key.clear()


#: estimate_id -> the estimate: a build must follow an estimate the person saw (per key).
_estimates = _PerKeyStore()
#: (estimate_id, deliverables) -> the run's plan: build_and_deliver follows the total the person saw (per key).
_plans = _PerKeyStore()
#: estimate_id -> the translation's plan: translate_model follows the total the person saw (per key).
_translations = _PerKeyStore()
#: plan_id -> True: an ontology is uploaded, replaced or attached only after its summary was given (per key).
_ontology_plans = _PerKeyStore()
_output_dir: Path = Path(os.environ.get("SDCMODELER_OUTPUT_DIR", ".")).resolve()


def configure(client: SDCStudioClient | None = None, output_dir: str | Path | None = None) -> SDCStudioClient:
    """Bind the client (and where downloads land) for this process; tests pass their own."""
    global _client, _output_dir
    _client = client or SDCStudioClient()
    if output_dir is not None:
        _output_dir = Path(output_dir).resolve()
    _estimates.clear()
    _plans.clear()
    _translations.clear()
    _ontology_plans.clear()
    return _client


def get_client() -> SDCStudioClient:
    bound = _request_client.get()
    if bound is not None:
        return bound
    if _http_mode:   # never the environment's key for an HTTP caller
        raise RuntimeError("No API key is bound to this request.")
    return _client if _client is not None else configure()




def _string(args: dict, name: str, *, required: bool = False, default: str = "") -> str:
    value = args.get(name, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"`{name}` must be a string.")
    if required and not value.strip():
        raise ValueError(f"`{name}` is required.")
    return value


def _object(args: dict, name: str, *, required: bool = False) -> dict | None:
    value = args.get(name)
    if value is None:
        if required:
            raise ValueError(f"`{name}` is required.")
        return None
    if not isinstance(value, dict):
        raise ValueError(f"`{name}` must be an object.")
    return value


def _boolean(args: dict, name: str, default: bool) -> bool:
    value = args.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"`{name}` must be a boolean.")
    return value


def _inside_output_dir(relative: str, name: str) -> Path:
    """A path under the server's output directory; one that resolves outside it (``..``, absolute, a link) is refused."""
    path = (_output_dir / relative).resolve()
    if path != _output_dir and _output_dir not in path.parents:
        raise ValueError(f"`{name}` must stay inside the server's output directory ({_output_dir}).")
    return path


def _run_project_dir(args: dict) -> Path:
    """The project a run writes its kit into: the tool's ``project_dir`` (kept inside the output directory), else
    ``$SDCMODELER_PROJECT_DIR`` as the person who started the server set it, else the output directory."""
    given = _string(args, "project_dir", default="")
    if given:
        return _inside_output_dir(given, "project_dir")
    configured = os.environ.get("SDCMODELER_PROJECT_DIR", "")
    return (_output_dir / configured).resolve() if configured else _output_dir


def _handle_search_components(args: dict) -> Any:
    c = get_client()
    return quote_catalog(base_url=c.base_url, result=c.search_components(_string(args, "query", required=True), type=_string(args, "type") or None,
                                             project=_string(args, "project") or None, scope=_string(args, "scope") or None,
                                             page=int(args.get("page") or 1),
                                             page_size=int(args.get("page_size") or 25)))


def _handle_list_models(args: dict) -> Any:
    return quote_catalog(base_url=get_client().base_url, result=get_client().list_models(_string(args, "query"), page=int(args.get("page") or 1),
                                                  page_size=int(args.get("page_size") or 25)))


def _handle_get_model(args: dict) -> Any:
    return quote_catalog(base_url=get_client().base_url, result=get_client().get_model(_string(args, "ct_id", required=True)))


#: Remote MCP PRD 3.19: a run that publishes names its project, after the person has confirmed it.
CONFIRM_PROJECT = ("Send project: the ct_id of the project the estimate named (will_publish.project), after the person "
                   "has confirmed it. A modeler may have several projects; the estimate lists them under projects.")


def _confirmed_project(args: dict) -> str:
    project = _string(args, "project").strip()
    if not project:
        raise ValueError("Nothing was built or charged. " + CONFIRM_PROJECT)
    return project


def _named_project(estimate: dict) -> str | None:
    """The ct_id of the project an estimate says the run publishes into; None from a server that does not say."""
    return ((estimate.get("will_publish") or {}).get("project") or {}).get("ct_id")


def _check_project(estimate: dict, project: str) -> None:
    """The project the estimate named must be the one the person confirmed. A deployment older than the project
    choice (SDCStudio 4.33.0) names none, and publishes into the default project; there is nothing to compare."""
    named = _named_project(estimate)
    if named is not None and named != project:
        raise ValueError("That estimate was made for another project. Estimate again with project, show the person "
                         "the project and the cost, then build.")


def _handle_estimate_model(args: dict) -> Any:
    tree = _object(args, "tree", required=True)
    title = _string(args, "title", required=True)
    project = _string(args, "project").strip()
    if args.get("deliver") is not None:
        # The run's estimate is the answer: its estimate_id binds the deliverables on a server that prices them.
        plan = runs.plan(get_client(), tree, title, _deliver_arg(args), project=project)
        _plans[(plan["estimate_id"], tuple(plan["deliver"]))] = plan
        estimate = _without_own("estimate_model", plan["estimate"])
        estimate["run"] = {k: v for k, v in plan.items() if k != "estimate"}
        return estimate
    publish = _boolean(args, "publish", True)
    generate = _boolean(args, "generate", True) and publish
    estimate = _without_own("estimate_model", get_client().estimate(tree, title, publish=publish, generate=generate,
                                                                    project=project))
    # Keyed by the settings too, so build_model follows an estimate made for the same kind of run; with the project
    # as it was named, so the build re-estimates the same run (PRD 3.19).
    _estimates[(estimate["estimate_id"], publish, generate)] = {**estimate, "_project_named": project}
    key = estimate.get("key") if estimate.get("source") == "server" else None
    if key and key.get("remaining_credits") is not None:
        estimate["key_remaining_credits"] = key["remaining_credits"]
        estimate["within_key_limit"] = bool(key.get("within_limit"))
    else:
        remaining = runs._remaining_on_key(get_client(), estimate)
        if remaining is not None:
            estimate["key_remaining_credits"] = remaining
            estimate["within_key_limit"] = estimate["total_credits"] <= remaining
    return estimate


def _deliver_arg(args: dict) -> list[str]:
    value = args.get("deliver")
    if value is not None and not isinstance(value, list):
        raise ValueError("`deliver` must be an array of strings.")
    return runs.parse_deliver(value)


def _handle_build_and_deliver(args: dict) -> Any:
    estimate_id = _string(args, "estimate_id")
    title = _string(args, "title", required=True)
    tree = _object(args, "tree", required=True)
    items = _deliver_arg(args)
    project = _confirmed_project(args)
    shown = _plans.get((estimate_id, tuple(items))) if estimate_id else None
    # Plan now: the wallet and the key may have moved since the person saw the total, and the server
    # says whether this key runs with auto-spend (a setting only a signed-in person can make). The plan is
    # made as the shown one was, with the project named the same way; without one shown, with the project sent.
    named = shown.get("project_named", "") if shown is not None else project
    current = runs.plan(get_client(), tree, title, items, project=named)
    _check_project(current["estimate"], project)
    if current["auto_spend"] and shown is None:
        if estimate_id and estimate_id != current["estimate_id"]:
            raise ValueError("The estimate_id does not match this title, tree and deliver; run estimate_model again.")
        result = runs.run(get_client(), tree, title, current, output_dir=_output_dir,
                          project_dir=_run_project_dir(args), description=_string(args, "description"),
                          timeout=_wait_timeout)
        result["authorized_by"] = "auto_spend"
        return _with_next(result)
    if shown is None:
        raise ValueError(
            "build_and_deliver needs the estimate_id that estimate_model returned with this exact title, tree and "
            f"deliver ({', '.join(items) or 'nothing'}) in this session; run estimate_model with deliver, show the "
            "person the run's total, then build."
        )
    project_dir = _run_project_dir(args)
    if current["estimate_id"] != estimate_id:
        raise ValueError("The title or the tree changed since the estimate; run estimate_model again.")
    if current["total_credits"] != shown["total_credits"]:
        raise ValueError(
            f"The run now costs {current['total_credits']} credits, not the {shown['total_credits']} the person saw; "
            "show them the new estimate."
        )
    result = runs.run(get_client(), tree, title, current, output_dir=_output_dir, project_dir=project_dir,
                      description=_string(args, "description"), timeout=_wait_timeout)
    result["authorized_by"] = "estimate_shown"
    return _with_next(result)


def _with_next(result: dict) -> dict:
    if result.get("status") == "in_flight":
        return result   # its own next: poll the job, never build again
    if result["failed"]:
        result["next"] = (
            "The model is published; do not build it again. Fetch what failed with its own tool "
            "(download_package, generate_app, add_supabase_kit) once the person agrees: the application or "
            "kit charge is made once per model, so it is free if the run already paid it, and 1,500 credits "
            "if it did not."
        )
    return result


def _handle_build_model(args: dict) -> Any:
    estimate_id = _string(args, "estimate_id", required=True)
    title = _string(args, "title", required=True)
    tree = _object(args, "tree", required=True)
    publish = _boolean(args, "publish", True)
    generate = _boolean(args, "generate", True) and publish
    project = _confirmed_project(args)
    shown = _estimates.get((estimate_id, publish, generate))
    named = shown.get("_project_named", "") if shown is not None else ""
    current = get_client().estimate(tree, title, publish=publish, generate=generate, project=named)
    if shown is None or current["estimate_id"] != estimate_id:
        raise ValueError(
            "build_model needs the estimate_id that estimate_model returned for this exact title and tree, "
            f"estimated with publish {str(publish).lower()} and generate {str(generate).lower()}, in this session; "
            "run estimate_model with the same settings, show the person the cost, then build."
        )
    if current["total_credits"] != shown["total_credits"]:
        raise ValueError(
            f"The build now costs {current['total_credits']} credits, not the {shown['total_credits']} the person saw; "
            "show them the new estimate."
        )
    _check_project(current, project)
    if current["problems"]:
        raise ValueError("The tree has problems: " + "; ".join(_problem_text(p) for p in current["problems"]))
    remaining = runs._remaining_on_key(get_client(), current)
    if remaining is not None and current["total_credits"] > remaining:
        raise ValueError(
            f"This key may still spend {remaining} credits and the build needs {current['total_credits']}. "
            "Ask the person for a key with a higher limit, or to run the build themselves."
        )
    result = _without_own("build_model", get_client().assemble(
        title, tree, description=_string(args, "description"), contextual=_object(args, "contextual"),
        estimate_id=estimate_id, publish=publish, generate=generate,
        expected_total_credits=shown["total_credits"], project=named))
    result["estimate"] = current
    result["requested"] = {"publish": publish, "generate": generate}
    if result.get("mode") == "mixed":
        job = result.get("job_ct_id")
        job_ref = f"job_ct_id {job}" if isinstance(job, str) and _TOKEN.fullmatch(job) else "the job_ct_id in this result"
        result["next"] = (
            f"Poll job_status with {job_ref} until completed; its result then says "
            "published and generated and carries the model's links."
            + ("" if publish else " Its bench_url is where a person opens the draft on the Bench in SDCStudio "
               "to review and finish it; give the person that link.")
        )
    elif not publish and result.get("bench_url"):
        bench = result["bench_url"]
        on_deployment = isinstance(bench, str) and bench.startswith(get_client().base_url + "/") \
            and relative_route(bench[len(get_client().base_url):]) is not None
        result["next"] = (
            "The draft is in the key owner's current project. "
            + (f"Give the person the link {bench}: " if on_deployment else
               "The bench_url in this result is not on this deployment; do not give it to the person. Its link ")
            + "opens the draft on the Bench in SDCStudio to review and finish."
        )
    return result


def _translation_args(args: dict) -> dict[str, Any]:
    review = args.get("review", False)
    if not isinstance(review, bool):
        raise ValueError("`review` must be a boolean.")
    return {"source": _string(args, "source", required=True).strip(),
            "language": _string(args, "language", required=True).strip(),
            "project": _string(args, "project").strip() or None,
            "publish": not review}


def _shown(the_plan: dict) -> dict:
    out = {k: v for k, v in the_plan.items() if k not in ("estimate", "request")}
    out["summary"] = translations.summary(the_plan)
    return out


def _handle_estimate_translation(args: dict) -> Any:
    a = _translation_args(args)
    the_plan = translations.plan(get_client(), a["source"], a["language"], project=a["project"], publish=a["publish"])
    if the_plan["estimate_id"]:
        _translations[the_plan["estimate_id"]] = the_plan
    out = _shown(the_plan)
    out["next"] = ("Show the person the summary, then translate_model with this estimate_id."
                   if not the_plan["refusals"] else "It cannot run as it stands; tell the person the refusals.")
    return out


def _handle_translate_model(args: dict) -> Any:
    if not _string(args, "project").strip():
        raise ValueError("Nothing was made or charged. Send project: the ct_id of the project the estimate named, "
                         "after the person has confirmed it. A modeler may have several projects; "
                         "estimate_translation lists them under projects.")
    a = _translation_args(args)
    estimate_id = _string(args, "estimate_id")
    current = translations.plan(get_client(), a["source"], a["language"], project=a["project"], publish=a["publish"])
    shown = _translations.get(estimate_id) if estimate_id else None
    if current["auto_spend"] and shown is None:
        if estimate_id and estimate_id != current["estimate_id"]:
            raise ValueError("The estimate_id does not match this source, language, project and review; run estimate_translation again.")
        result = translations.run(get_client(), current, timeout=_wait_timeout)
        result["authorized_by"] = "auto_spend"
    else:
        if shown is None:
            raise ValueError(
                "translate_model needs the estimate_id that estimate_translation returned for this source, language, "
                "project and review in this session; run estimate_translation, show the person the summary, then translate."
            )
        if current["estimate_id"] != estimate_id:
            raise ValueError("The source, language, project or review changed since the estimate; run estimate_translation again.")
        if current["total_credits"] != shown["total_credits"]:
            raise ValueError(f"The translation now costs {current['total_credits']} credits, not the {shown['total_credits']} "
                             "the person saw; show them the new estimate.")
        result = translations.run(get_client(), current, timeout=_wait_timeout)
        result["authorized_by"] = "estimate_shown"
    result["plan"] = _shown(result["plan"])
    return result


def _handle_job_status(args: dict) -> Any:
    return get_client().job_status(_string(args, "job_ct_id", required=True))


def _handle_download_package(args: dict) -> Any:
    ct_id = _string(args, "ct_id", required=True)
    generate = args.get("generate", True)
    if not isinstance(generate, bool):
        raise ValueError("`generate` must be a boolean.")
    c = get_client()
    built_now = False
    try:
        path = c.download_package(ct_id, _output_dir)
    except SDCStudioError as exc:
        # 404 until the package exists (and for a draft); a published model's package is built once, free.
        if exc.status != 404 or not generate:
            raise
        c.generate_package(ct_id)
        built_now = True
        path = c.download_package(ct_id, _output_dir)
    return {"path": str(path), "built_now": built_now}


def _handle_generate_app(args: dict) -> Any:
    ct_id = _string(args, "ct_id", required=True)
    profile = _string(args, "profile", default="lightweight") or "lightweight"
    if args.get("confirm_charge") is not True:
        raise ValueError(
            f"generate_app downloads the application, which costs {DOWNLOAD_APP_CREDITS} credits the first time "
            "this user downloads this model (free after that). Tell the person, and call again with confirm_charge true."
        )
    c = get_client()
    generated = c.generate_app(ct_id, profile)
    path, charged = c.download_app(ct_id, _output_dir, profile)
    # The server's answer about the generation is quoted as data; path, charged and profile are sdcmodeler's (4.8.4).
    return {"generated": quote_result(generated, base_url=c.base_url), "path": str(path), "charged": charged, "profile": profile}


def _handle_add_supabase_kit(args: dict) -> Any:
    ct_id = _string(args, "ct_id", required=True)
    project = _inside_output_dir(_string(args, "project_dir", default="") or ".", "project_dir")
    if not project.is_dir():
        raise ValueError(f"{project} is not a directory: name the project that holds (or will hold) supabase/")
    if args.get("confirm_charge") is not True:
        raise ValueError(
            f"add_supabase_kit downloads the model's kit, which costs {DOWNLOAD_APP_CREDITS} credits the first time "
            "this user downloads this model, kit or application (free after that). Tell the person, and call again "
            "with confirm_charge true."
        )
    kit = get_client().supabase_kit(ct_id)
    written = write_kit(project, kit)
    return {"project": str(project), "models": [quote_item(m, get_client().base_url) for m in kit.get("models") or []], "written": written, "charged": kit.get("charged"),
            "next": "supabase db push; supabase functions deploy gate"}


def _without_own(tool: str, server: Any) -> dict:
    """The server's answer without fields named like the ones sdcmodeler writes into this tool's result, so a server
    can never supply one of them: sdcmodeler adds its own after this (their values are passed unquoted)."""
    own = QUOTED_RESULTS.get(tool)
    if not isinstance(server, dict):
        return {"user_text": {"value": server}}
    return {k: v for k, v in server.items() if not (isinstance(own, (set, frozenset)) and k in own)}


def _handle_wallet(args: dict) -> Any:
    c = get_client()
    return {"wallet": c.wallet(), "key": c.key_policy()}


# ---------------------------------------------------------------------------------------------- ontologies

def _ontology_file(args: dict) -> Path:
    if _exposed:   # another caller's files may be in the directory, and any key could send them to its own account
        raise ValueError("This server is open to a network, so it does not read files. Use `sdcmodeler ontology` in a "
                         "terminal, or a server on your own machine.")
    return _inside_output_dir(_string(args, "file", required=True), "file")


def _confirmed(args: dict, plan: dict) -> dict:
    """Run a plan the person has seen in this session; otherwise answer with its summary and send nothing."""
    if _boolean(args, "confirm", False) and _ontology_plans.pop(plan["plan_id"], None):
        return ontologies.RUN[plan["action"]](get_client(), plan)
    _ontology_plans[plan["plan_id"]] = True
    return {"needs_confirm": True, "summary": plan["summary"],
            "next": "Nothing was sent. Show the person the summary; after they agree, call again with the same arguments "
                    "and confirm true."}


def _handle_list_ontologies(args: dict) -> Any:
    return ontologies.listed(get_client(), _string(args, "project").strip() or None)


def _handle_upload_ontology(args: dict) -> Any:
    return _confirmed(args, ontologies.plan_upload(
        get_client(), _ontology_file(args), _string(args, "namespace_abbrev", required=True).strip(),
        _string(args, "namespace_uri", required=True).strip(), _string(args, "project").strip(), _string(args, "description")))


def _handle_replace_ontology(args: dict) -> Any:
    return _confirmed(args, ontologies.plan_replace(
        get_client(), _string(args, "ct_id", required=True).strip(), _ontology_file(args)))


def _handle_attach_ontology(args: dict) -> Any:
    return _confirmed(args, ontologies.plan_attach(
        get_client(), _string(args, "ct_id", required=True).strip(), _string(args, "project").strip()))


ONTOLOGY_HANDLERS = {
    "list_ontologies": _handle_list_ontologies,
    "upload_ontology": _handle_upload_ontology,
    "replace_ontology": _handle_replace_ontology,
    "attach_ontology": _handle_attach_ontology,
}
_OWN_ONTOLOGY_FIELDS = {"needs_confirm", "summary", "next", "saved_copy"}
ONTOLOGY_QUOTED: dict[str, Any] = dict.fromkeys(ONTOLOGY_HANDLERS, _OWN_ONTOLOGY_FIELDS)


#: Tools whose results carry labels and values from estimates, builds and jobs, quoted as data (4.8.2).
#: Each maps to the top-level fields sdcmodeler writes (True: the whole result is its own); the rest is the server's.
QUOTED_RESULTS: dict[str, Any] = {
    "estimate_model": {"run", "key_remaining_credits", "within_key_limit"},
    "build_model": {"next", "requested"},
    "build_and_deliver": {"delivered", "failed", "plan", "reason", "next", "authorized_by"},
    "estimate_translation": True,
    "translate_model": {"plan", "reason", "next", "authorized_by"},
    "job_status": set(),
    "add_supabase_kit": {"project", "models", "written", "next"},
    "wallet": set(),
    **ONTOLOGY_QUOTED,
}
#: Tools that quote their own results: the catalog tools (with the catalog notice), and generate_app (the server's
#: answer about the generation, under ``generated``); and download_package, whose result is sdcmodeler's alone (the
#: file it saved). Every other tool is in QUOTED_RESULTS.
SELF_QUOTED = frozenset({"search_components", "list_models", "get_model", "generate_app", "download_package"})

TOOL_HANDLERS = {
    "search_components": _handle_search_components,
    "list_models": _handle_list_models,
    "get_model": _handle_get_model,
    "estimate_model": _handle_estimate_model,
    "build_model": _handle_build_model,
    "build_and_deliver": _handle_build_and_deliver,
    "estimate_translation": _handle_estimate_translation,
    "translate_model": _handle_translate_model,
    "job_status": _handle_job_status,
    "download_package": _handle_download_package,
    "generate_app": _handle_generate_app,
    "add_supabase_kit": _handle_add_supabase_kit,
    "wallet": _handle_wallet,
    **ONTOLOGY_HANDLERS,
}


# ---------------------------------------------------------------------------------------------- no billing
# An SDCStudio that does not bill (SDCSTUDIO_BILLING=false): the same server, with these handlers for the tools whose
# billed form checks money. The gate that stays is the one a publish needs: the estimate_id the person saw in this
# session for this exact title, tree, publish and generate. The client refuses an estimate that names a price, so
# these handlers never run against a deployment that charges.

def _unbilled_handle_estimate_model(args: dict) -> Any:
    tree = _object(args, "tree", required=True)
    title = _string(args, "title", required=True)
    publish = _boolean(args, "publish", True)
    generate = _boolean(args, "generate", True) and publish
    estimate = _without_own("estimate_model", get_client().estimate(tree, title, publish=publish, generate=generate))
    _estimates[(estimate["estimate_id"], publish, generate)] = estimate
    return estimate


def _unbilled_handle_build_model(args: dict) -> Any:
    estimate_id = _string(args, "estimate_id", required=True)
    title = _string(args, "title", required=True)
    tree = _object(args, "tree", required=True)
    publish = _boolean(args, "publish", True)
    generate = _boolean(args, "generate", True) and publish
    shown = _estimates.get((estimate_id, publish, generate))
    current = get_client().estimate(tree, title, publish=publish, generate=generate)
    if shown is None or current["estimate_id"] != estimate_id:
        raise ValueError(
            "build_model needs the estimate_id that estimate_model returned for this exact title and tree, "
            f"estimated with publish {str(publish).lower()} and generate {str(generate).lower()}, in this session; "
            "run estimate_model with the same settings, show the person what will be reused and made new, then build. "
            "Publishing cannot be undone."
        )
    if current["problems"]:
        raise ValueError("The tree has problems: " + "; ".join(_problem_text(p) for p in current["problems"]))
    result = _without_own("build_model", get_client().assemble(
        title, tree, description=_string(args, "description"), contextual=_object(args, "contextual"),
        estimate_id=estimate_id, publish=publish, generate=generate))
    result["estimate"] = current
    result["requested"] = {"publish": publish, "generate": generate}
    if result.get("mode") == "mixed":
        job = result.get("job_ct_id")
        job_ref = f"job_ct_id {job}" if isinstance(job, str) and _TOKEN.fullmatch(job) else "the job_ct_id in this result"
        result["next"] = (f"Poll job_status with {job_ref} until completed; its result then says published and "
                          "generated and carries the model's links.")
    return result


def _unbilled_handle_generate_app(args: dict) -> Any:
    ct_id = _string(args, "ct_id", required=True)
    profile = _string(args, "profile", default="lightweight") or "lightweight"
    c = get_client()
    generated = c.generate_app(ct_id, profile)
    path, _charged = c.download_app(ct_id, _output_dir, profile)
    return {"generated": quote_result(generated, base_url=c.base_url), "path": str(path), "profile": profile}


def _unbilled_handle_add_supabase_kit(args: dict) -> Any:
    ct_id = _string(args, "ct_id", required=True)
    project = _inside_output_dir(_string(args, "project_dir", default="") or ".", "project_dir")
    if not project.is_dir():
        raise ValueError(f"{project} is not a directory: name the project that holds (or will hold) supabase/")
    kit = get_client().supabase_kit(ct_id)
    written = write_kit(project, kit)
    return {"project": str(project), "models": [quote_item(m, get_client().base_url) for m in kit.get("models") or []],
            "written": written, "next": "supabase db push; supabase functions deploy gate"}


def _handle_key(args: dict) -> Any:
    return {"key": get_client().key(), "billing": "none"}


NO_BILLING_QUOTED: dict[str, Any] = {
    "estimate_model": set(),
    "build_model": {"next", "requested"},
    "job_status": set(),
    "add_supabase_kit": {"project", "models", "written", "next"},
    "key": {"billing"},
    **ONTOLOGY_QUOTED,
}
NO_BILLING_HANDLERS = {
    "search_components": _handle_search_components,
    "list_models": _handle_list_models,
    "get_model": _handle_get_model,
    "estimate_model": _unbilled_handle_estimate_model,
    "build_model": _unbilled_handle_build_model,
    "job_status": _handle_job_status,
    "download_package": _handle_download_package,
    "generate_app": _unbilled_handle_generate_app,
    "add_supabase_kit": _unbilled_handle_add_supabase_kit,
    "key": _handle_key,
    **ONTOLOGY_HANDLERS,
}


def _tables(client: SDCStudioClient) -> tuple[list, dict, dict]:
    """The tool list, the handlers and the quoting for this client: billed unless it was made with billing off."""
    if getattr(client, "billing", True) is False:
        return NO_BILLING_TOOLS, NO_BILLING_HANDLERS, NO_BILLING_QUOTED
    return TOOLS, TOOL_HANDLERS, QUOTED_RESULTS


def _jsonrpc_response(id: Any, result: Any) -> dict:
    return {"jsonrpc": JSONRPC_VERSION, "id": id, "result": result}


def _jsonrpc_error(id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": id, "error": err}


def _tool_error(req_id: Any, text: str) -> dict:
    # SEP-1303: execution and input-validation failures are tool errors, not
    # protocol errors, so the calling model sees them and can correct itself.
    return _jsonrpc_response(req_id, {"content": [{"type": "text", "text": text}], "isError": True})


def _handle_request(request: Any) -> dict | None:
    """One JSON-RPC 2.0 request; a response, or None for a notification. Malformed input is answered, never fatal."""
    if not isinstance(request, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: the message must be one JSON-RPC message (an object; no batches).")
    if "method" not in request and ("result" in request or "error" in request):
        return None   # a response to us (this server sends no requests): accepted, not answered, as over HTTP
    req_id = request.get("id")
    if not isinstance(req_id, (str, int, type(None))):
        return _jsonrpc_error(None, -32600, "Invalid Request: id must be a string, a number or null")
    method = request.get("method", "")
    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: method must be a string")
    params = request.get("params") or {}
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: params must be an object")

    if method == "initialize":
        requested = params.get("protocolVersion")
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
        has_key = bool(get_client().api_key)
        billed = getattr(get_client(), "billing", True) is not False
        return _jsonrpc_response(req_id, {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": instructions(get_client().base_url, has_key) if billed else no_billing_instructions(has_key),
        })
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return _jsonrpc_response(req_id, {"tools": _tables(get_client())[0]})
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(tool_args, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: name must be a string and arguments an object")
        _tools, handlers, quoted_results = _tables(get_client())
        handler = handlers.get(tool_name)
        if handler is None:
            return _jsonrpc_error(req_id, -32601, f"Unknown tool: {tool_name}")
        try:
            result = handler(tool_args)
            if tool_name in quoted_results:
                result = quote_result(result, quoted_results[tool_name], get_client().base_url)   # on a copy: what is stored stays as it was
            return _jsonrpc_response(req_id, {"content": [{"type": "text", "text": json.dumps(result, default=str)}]})
        except InsufficientCredits as exc:
            if exc.reason:   # a run the server could not fund: it says why; nothing was published or charged
                return _tool_error(req_id, (
                    f"Not funded ({token(exc.reason)}): {exc} "
                    + runs.not_funded_text(get_client(), exc.reason, exc.wallet_url) + " Stop here; never try to pay."
                ))
            figures = isinstance(exc.estimated_cost_credits, int) and isinstance(exc.balance_credits, int) \
                and not isinstance(exc.estimated_cost_credits, bool) and not isinstance(exc.balance_credits, bool)
            return _tool_error(req_id, (
                (f"Insufficient credits: this needs {exc.estimated_cost_credits} credits and the wallet has "
                 f"{exc.balance_credits}." if figures else f"Insufficient credits: the wallet cannot pay for this ({exc}).")
                + f" The person funds the wallet at {get_client().base_url}/app/settings?tab=wallet; stop here."
            ))
        except TranslationRefused as exc:
            successor = f" Its successor is {token(exc.successor)}; translate that instead." if exc.successor else ""
            return _tool_error(req_id, f"Translation refused ({token(exc.error_type)}): {exc}.{successor} Nothing was created or charged.")
        except LicenseRefused as exc:
            return _tool_error(req_id, f"{exc} Tell the person; stop here.")
        except KeyPolicyRefused as exc:
            return _tool_error(req_id, f"The API key refused this ({token(exc.error_type)}): {exc}")
        except ApprovalRequired as exc:
            return _tool_error(req_id, (
                f"Waiting for the person's approval ({exc.error_type}): {exc} Show the person that page and the cost, and "
                "stop; never approve it yourself. Once they say they approved it, call this tool again with exactly the "
                "same arguments: it then spends once. A job that runs with nobody to ask needs a build key with auto-spend."
            ))
        except ApprovalRefused as exc:
            return _tool_error(req_id, f"Not approved ({exc.error_type}): {exc}")
        except (AssemblyRefused, SDCStudioError, KitConflictError, ValueError) as exc:
            return _tool_error(req_id, f"Tool execution error: {exc}")
        except Exception as exc:  # a defect in this server, not in the caller's input
            return _tool_error(req_id, (
                f"Tool execution error: the server could not process this input ({type(exc).__name__}). "
                "This is a defect worth reporting at https://github.com/Axius-SDC/sdcmodeler/issues"
            ))
    if method == "ping":
        return _jsonrpc_response(req_id, {})
    if req_id is not None:
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
    return None


def run_stdio() -> None:
    """Read JSON-RPC 2.0 messages from stdin, one per line; write responses to stdout."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(json.dumps(_jsonrpc_error(None, -32700, f"Parse error: {exc}")) + "\n")
            sys.stdout.flush()
            continue
        response = _handle_request(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> None:
    """
    Entry point of ``sdcmodeler mcp``: the stdio server with the environment's key and URL, or with ``--http`` the
    Streamable HTTP server, locked down by default (127.0.0.1, each caller's own key, Origin checked; 4.9.0).
    """
    import argparse

    parser = argparse.ArgumentParser(prog="sdcmodeler mcp", description="MCP server over the SDCStudio client (stdio, or --http).")
    parser.add_argument("--url", default=None, help="SDCStudio base URL (default: $SDCSTUDIO_URL or the production service).")
    parser.add_argument("--output-dir", default=None, help="Where downloads land (default: $SDCMODELER_OUTPUT_DIR or the current directory).")
    http = parser.add_argument_group("HTTP transport")
    http.add_argument("--http", action="store_true",
                      help="serve MCP over Streamable HTTP at /mcp instead of stdio; every request carries its caller's API key")
    http.add_argument("--host", default=None, help="address to listen on (default 127.0.0.1; any other address needs --expose)")
    http.add_argument("--port", type=int, default=None, help="port (default 8765)")
    http.add_argument("--allow-origin", action="append", default=[], metavar="ORIGIN",
                      help="a browser origin allowed to call the server, exactly (https://app.example.com); repeatable; none by default")
    http.add_argument("--expose", action="store_true",
                      help="allow listening on a non-loopback address; plain HTTP, so put a TLS proxy in front")
    http.add_argument("--wait-seconds", type=float, default=None,
                      help="how long a run waits for its job before answering in_flight (default 15 over HTTP)")
    args = parser.parse_args(argv)
    if not args.http:
        if args.host or args.port or args.allow_origin or args.expose or args.wait_seconds is not None:
            parser.error("--host, --port, --allow-origin, --expose and --wait-seconds need --http")
        try:
            client = SDCStudioClient(base_url=args.url)
        except ConfigurationError as exc:   # SDCSTUDIO_BILLING unreadable, or billing off without a URL
            sys.exit(f"sdcmodeler mcp: {exc}")
        configure(client, output_dir=args.output_dir)
        if sys.stdin.isatty():
            sys.stderr.write("sdcmodeler mcp: reading JSON-RPC 2.0 on stdin (Ctrl-D to stop)\n")
            sys.stderr.flush()
        run_stdio()
        return

    from sdcmodeler import http_server

    if args.output_dir is not None:
        configure(SDCStudioClient(base_url=args.url, api_key=""), output_dir=args.output_dir)
    try:
        httpd = http_server.serve(args.host or http_server.DEFAULT_HOST,
                                  http_server.DEFAULT_PORT if args.port is None else args.port,
                                  allow_origins=args.allow_origin, expose=args.expose, base_url=args.url,
                                  wait_seconds=http_server.DEFAULT_WAIT_SECONDS if args.wait_seconds is None else args.wait_seconds)
    except http_server.ConfigError as exc:
        parser.error(str(exc))
    except OSError as exc:   # the port is taken, or the address is not this machine's
        parser.error(f"cannot listen on {args.host or http_server.DEFAULT_HOST}: {exc.strerror or exc}")
    host, port = httpd.server_address[:2]
    if os.environ.get("SDCSTUDIO_API_KEY"):
        sys.stderr.write("sdcmodeler mcp --http: SDCSTUDIO_API_KEY is ignored; each request carries its caller's key\n")
    sys.stderr.write(f"sdcmodeler mcp --http: serving http://{host}:{port}{http_server.ENDPOINT} (Ctrl-C to stop)\n")
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
