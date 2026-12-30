"""
Private ontologies in SDCStudio: upload, replace, list and attach (4.15.0).

An upload or a replacement is planned first: the file, the namespace and the project are checked on this machine,
and the plan's ``summary`` says who will be able to read the ontology. Nothing is sent to be stored until the caller
runs the plan, after the person has seen it. An ontology is always uploaded private; making one public is a person's
act in SDCStudio. All of it is free.

The file is not parsed here (httpx is the only dependency); SDCStudio parses it and refuses one that is not valid.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from sdcmodeler.client import SDCStudioClient, SDCStudioError, _safe_name, quoted, segment

#: What SDCStudio accepts, with the media type sent for each.
MEDIA_TYPES = {".ttl": "text/turtle", ".nt": "application/n-triples"}
MAX_BYTES = 10 * 1024 * 1024
MAX_ABBREV = 15
MAX_NAMESPACE = 1024
#: Domains reserved for examples: nobody controls an address there, and a link to one is permanent.
EXAMPLE_DOMAINS = ("example.org", "example.com", "example.net")
#: The first columns of OntoDraft's column map, which names databases, tables and columns.
COLUMN_MAP = ("database", "schema", "table", "column")
#: How a Turtle or N-Triples file starts, after comments: a directive, an address, a blank node, a list.
_RDF_START = re.compile(r"@(prefix|base|version)\b|(prefix|base|version)\s|[<\[(]|_:|[A-Za-z][\w.-]*:|:", re.I)
_NAMESPACE = re.compile(r"[^\s<>\"{}|\\^`\x00-\x20]+")
_ABBREV = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
#: The most pages of a list that are read when looking for an ontology you already hold.
MAX_PAGES = 50
LEADS = ("owner", "admin")


class OntologyRefused(ValueError):
    """Nothing was sent to be stored: a check failed, or the person has to answer first."""


class OutcomeUnknown(OntologyRefused):
    """The request was sent and no answer came back, so SDCStudio may or may not have done it."""


@dataclass(frozen=True)
class OntologyFile:
    path: Path
    data: bytes
    sha256: str

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def media_type(self) -> str:
        return MEDIA_TYPES[self.path.suffix.lower()]


# ------------------------------------------------------------------------------------------------ checks, no network

def read_file(path: str | Path) -> OntologyFile:
    """The file, after the checks that keep a wrong one on this machine."""
    path = Path(path)
    if path.suffix.lower() not in MEDIA_TYPES:
        raise OntologyRefused(f"{quoted(path.name)} is not a .ttl (Turtle) or .nt (N-Triples) file. Nothing was sent.")
    if not path.is_file():
        raise OntologyRefused(f"There is no file {quoted(str(path))}. Nothing was sent.")
    with open(path, "rb") as f:
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise OntologyRefused(f"{quoted(path.name)} is larger than 10 MB, the most SDCStudio takes. Nothing was sent.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise OntologyRefused(f"{quoted(path.name)} is not UTF-8 text. Nothing was sent.") from None
    lines = (line.strip() for line in text.splitlines())
    first = next((line for line in lines if line and not line.startswith("#")), "")
    if not first:
        raise OntologyRefused(f"{quoted(path.name)} is empty. Nothing was sent.")
    cells = tuple(c.strip().strip('"').lower() for c in re.split(r"[,;\t]", first))
    if cells[:4] == COLUMN_MAP:
        raise OntologyRefused(
            f"{quoted(path.name)} is a column map, which names your databases, tables and columns. It is private and is "
            "not an ontology. Nothing was sent.")
    if not _RDF_START.match(first):
        raise OntologyRefused(f"{quoted(path.name)} does not start like Turtle or N-Triples. Nothing was sent.")
    return OntologyFile(path, data, hashlib.sha256(data).hexdigest())


def check_namespace(namespace: str) -> str:
    try:
        parts = urlsplit(namespace)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        parts, host = None, ""
    if (parts is None or parts.scheme.lower() not in ("http", "https") or not host
            or len(namespace) > MAX_NAMESPACE or not _NAMESPACE.fullmatch(namespace)):
        raise OntologyRefused(
            f"The namespace {quoted(namespace)} must be an http or https address, such as "
            "https://yourdomain/terms#. Nothing was sent.")
    if any(host == d or host.endswith("." + d) for d in EXAMPLE_DOMAINS):
        raise OntologyRefused(
            f"The namespace {quoted(namespace)} is under a domain reserved for examples. Published components keep their "
            "links for good, so use a domain you control, or a service such as w3id.org. Nothing was sent.")
    return namespace


def check_abbrev(abbrev: str) -> str:
    if len(abbrev) > MAX_ABBREV or not _ABBREV.fullmatch(abbrev):
        raise OntologyRefused(
            f"The abbreviation {quoted(abbrev, 60)} must start with a letter and have at most {MAX_ABBREV} letters, digits, "
            "dots, hyphens or underscores. Nothing was sent.")
    return abbrev


# ------------------------------------------------------------------------------------------------ reading SDCStudio

def listed(client: SDCStudioClient, project: str | None = None) -> dict[str, Any]:
    """The ontologies you hold, or with ``project`` those attached to it."""
    rows = [_row(o) for o in _all(client, project=project)] if project else [_row(o) for o in _all(client, held="me")]
    return {"count": len(rows), "results": rows}


def _all(client: SDCStudioClient, **params: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        body = client.ontologies(page=page, **params)
        results = body.get("results") if isinstance(body, dict) else body
        if not isinstance(results, list):
            raise SDCStudioError(200, body, "SDCStudio's list of ontologies could not be read.")
        rows += [r for r in results if isinstance(r, dict)]
        if not isinstance(body, dict) or not body.get("next"):
            return rows
    raise SDCStudioError(200, {}, f"SDCStudio lists more than {MAX_PAGES} pages of ontologies; not all were read.")


def _row(o: dict[str, Any]) -> dict[str, Any]:
    """What a person needs of one ontology. No email address: SDCStudio gives the holder's and the uploader's."""
    holder = o.get("holder") if isinstance(o.get("holder"), dict) else {}
    kept = ("ct_id", "namespace_abbrev", "namespace_uri", "description", "is_public", "can_manage", "status",
            "uploaded_at", "file_replaced_at")
    row = {k: o.get(k) for k in kept}
    organization = holder.get("type") == "organization"
    row["held_by"] = "you" if holder.get("is_me") else "organization" if organization else "another-user"
    if organization:
        row["organization"] = holder.get("name")
    row["projects"] = _projects_of(o)
    return row


def _projects_of(o: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"ct_id": p.get("ct_id"), "name": p.get("name")} for p in o.get("projects") or [] if isinstance(p, dict)]


def _project(client: SDCStudioClient, ct_id: str) -> dict[str, Any]:
    """The project an ontology is to be attached to. Without one, or one the person does not lead, say which they can name."""
    if not ct_id:
        raise OntologyRefused("Name the project: it decides who can read the ontology. " + _choices(client))
    try:
        project = client.project(ct_id)
    except SDCStudioError as exc:
        if exc.status != 404:
            raise
        raise OntologyRefused(f"You have no project {quoted(ct_id, 80)}. " + _choices(client)) from None
    if "my_role" in project and project["my_role"] not in LEADS:
        raise OntologyRefused(
            f"Only an owner or admin of the project {quoted(project.get('name'))} can attach an ontology to it. "
            + _choices(client))
    return project


def _choices(client: SDCStudioClient) -> str:
    rows = client.projects_you_are_in()
    mine = [p for p in rows if p.get("my_role", "owner") in LEADS]
    if not mine:
        return "You own or administer no project; create one in SDCStudio first. Nothing was sent."
    names = ", ".join(f"{quoted(p.get('name'), 110)} ({p.get('ct_id')})" for p in mine[:20])
    return f"Your projects: {names}{', and more' if len(mine) > 20 else ''}. Nothing was sent."


# ------------------------------------------------------------------------------------------------ plans

def _plan(action: str, request: dict[str, Any], summary: list[str], **more: Any) -> dict[str, Any]:
    """``plan_id`` covers what will be sent and all the person was told, so a change in either needs a new answer."""
    text = " ".join(summary)
    canonical = json.dumps([action, request, text], sort_keys=True, ensure_ascii=False)
    return {"action": action, "plan_id": hashlib.sha256(canonical.encode()).hexdigest()[:32], "request": request,
            "summary": text, **more}


def _size(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


def plan_upload(client: SDCStudioClient, path: str | Path, abbrev: str, namespace: str, project: str,
                description: str = "") -> dict[str, Any]:
    file = read_file(path)
    check_abbrev(abbrev)
    check_namespace(namespace)
    target = _project(client, project)
    if target.get("is_public"):
        # The ontology stays private there; what a public project publishes shows its terms' addresses to everyone.
        public = (" The project is public: the ontology stays private, and anyone can see the addresses of the terms "
                  "that components published there link to.")
    else:
        public = ""
    for held in _all(client, held="me"):
        same = "namespace" if held.get("namespace_uri") == namespace else (
            "abbreviation" if held.get("namespace_abbrev") == abbrev else None)
        if same:
            raise OntologyRefused(
                f"You already have an ontology with this {same}: {quoted(held.get('namespace_abbrev'))} "
                f"({quoted(held.get('namespace_uri'))}), {held.get('ct_id')}. To give it a new file, replace it; to use it in "
                "another project, attach it. Nothing was sent.")
    summary = [
        f"Upload {quoted(file.name)} ({_size(len(file.data))}) as the private ontology {quoted(abbrev)}, namespace "
        f"{quoted(namespace)}, and attach it to the project {quoted(target.get('name'))}. Everyone on that project's team "
        f"will be able to read it.{public} Free."]
    if namespace.encode() not in file.data:
        summary.append("Warning: this namespace is not in the file. Its terms are probably at another address, and "
                       "SDCStudio would then show the wrong namespace for them.")
    elif namespace[-1] not in "#/_":   # OBO ontologies use addresses such as .../obo/BFO_
        summary.append("Note: a namespace usually ends in # or /. Check that this is the whole start of the terms' addresses.")
    request = {"sha256": file.sha256, "file": file.name, "namespace_abbrev": abbrev, "namespace_uri": namespace,
               "project": project, "description": description}
    return _plan("upload", request, summary, file=file, project={"ct_id": project, "name": target.get("name")})


def upload(client: SDCStudioClient, plan: dict[str, Any]) -> dict[str, Any]:
    request = plan["request"]
    fields = {k: request[k] for k in ("namespace_abbrev", "namespace_uri", "project", "description") if request[k]}
    made = _sent(lambda: client.upload_ontology(fields, plan["file"].name, plan["file"].data, plan["file"].media_type),
                 "uploaded", "List your ontologies before you try again.")
    return _outcome(made, "uploaded")


def plan_replace(client: SDCStudioClient, ct_id: str, path: str | Path) -> dict[str, Any]:
    file = read_file(path)
    current = client.ontology(segment(ct_id))
    name = quoted(current.get("namespace_abbrev"))
    if not current.get("can_manage"):
        raise OntologyRefused(f"Only its holder can replace the file of {name}. Nothing was sent.")
    if current.get("is_public"):
        raise OntologyRefused(f"{name} is public, so every project uses it. Replace its file in SDCStudio. Nothing was sent.")
    projects = _projects_of(current)
    used = (f"Every project that uses it gets the new file at once: {', '.join(quoted(p['name'], 110) for p in projects)}."
            if projects else "No project uses it now.")
    summary = [
        f"Replace the file of the ontology {name}, namespace {quoted(current.get('namespace_uri'))}, with "
        f"{quoted(file.name)} ({_size(len(file.data))}). {used} SDCStudio does not keep the present file, so a copy is saved "
        "beside the new one first. Published components keep their links, and SDCStudio does not say which terms the new "
        "file no longer has. Free."]
    if str(current.get("namespace_uri")).encode() not in file.data:
        summary.append("Warning: the ontology's namespace is not in the new file. It may be the wrong file.")
    # The hash of the file it replaces is not known yet; its dates tell whether someone replaced it since.
    request = {"sha256": file.sha256, "file": file.name, "ct_id": ct_id, "projects": projects,
               "file_replaced_at": current.get("file_replaced_at")}
    return _plan("replace", request, summary, file=file, ontology=_row(current))


def replace(client: SDCStudioClient, plan: dict[str, Any]) -> dict[str, Any]:
    """Save the present file, then replace it. When it cannot be saved, nothing is replaced."""
    ct_id, file = plan["request"]["ct_id"], plan["file"]
    present, name = client.download_ontology(ct_id)
    if hashlib.sha256(present).hexdigest() == file.sha256:
        return {"status": "unchanged", "ct_id": ct_id,
                "next": "SDCStudio already has exactly this file, so nothing was sent."}
    try:
        saved = _save_copy(file.path.parent, name, present)
    except OSError as exc:
        raise OntologyRefused(f"The present file could not be saved in {quoted(str(file.path.parent))} "
                              f"({type(exc).__name__}), so nothing was replaced.") from None
    try:
        made = _sent(lambda: client.replace_ontology_file(ct_id, file.name, file.data, file.media_type),
                     "replaced", f"Look at it in SDCStudio before you try again. The earlier file is in {saved}.")
    except SDCStudioError as exc:
        raise SDCStudioError(exc.status, exc.body, f"{exc} The file it had is saved in {saved}.") from exc
    return {**_outcome(made, "replaced"), "saved_copy": str(saved)}


def plan_attach(client: SDCStudioClient, ct_id: str, project: str) -> dict[str, Any]:
    target = _project(client, project)
    current = client.ontology(segment(ct_id))
    name = quoted(current.get("namespace_abbrev"))
    if current.get("is_public"):
        raise OntologyRefused(f"{name} is public, so every project already uses it. Nothing was sent.")
    if any(p["ct_id"] == project for p in _projects_of(current)):
        raise OntologyRefused(f"The project {quoted(target.get('name'))} already uses {name}. Nothing was sent.")
    summary = [f"Attach the ontology {name} to the project {quoted(target.get('name'))}. Everyone on that project's team will "
               "be able to read it. Free."]
    return _plan("attach", {"ct_id": ct_id, "project": project}, summary,
                 project={"ct_id": project, "name": target.get("name")})


def attach(client: SDCStudioClient, plan: dict[str, Any]) -> dict[str, Any]:
    made = _sent(lambda: client.attach_ontology(plan["request"]["ct_id"], plan["request"]["project"]),
                 "attached", "Attaching it again is safe.")
    return _outcome(made, "attached")


RUN: dict[str, Callable[[SDCStudioClient, dict[str, Any]], dict[str, Any]]] = {
    "upload": upload, "replace": replace, "attach": attach}


def _sent(send: Callable[[], Any], done: str, then: str) -> Any:
    try:
        return send()
    except httpx.TransportError as exc:
        raise OutcomeUnknown(f"SDCStudio did not answer ({type(exc).__name__}), so the ontology may or may not have been {done}. "
                             f"{then}") from None


def _outcome(made: Any, done: str) -> dict[str, Any]:
    if not isinstance(made, dict) or not made.get("ct_id"):
        raise SDCStudioError(200, made, f"SDCStudio's answer could not be read; the ontology may have been {done}.")
    row = _row(made)
    loaded = row["status"] == "triplestore"
    return {"status": done if loaded else "not_loaded", "ct_id": row["ct_id"], "ontology": row,
            "next": ("Its terms can now be found when components of its projects are linked." if loaded else
                     "SDCStudio has the file and could not load it, so its terms cannot be found yet. Open the ontology in "
                     "SDCStudio and choose Reprocess.")}


def _save_copy(folder: Path, name: Any, data: bytes, now: datetime | None = None) -> Path:
    """The present file, under a new name with the time in it; never over a file that is there."""
    name = name if _safe_name(name) and Path(name).suffix.lower() in MEDIA_TYPES else "ontology.ttl"
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    path = folder / f"{Path(name).stem[:150]}.before-{stamp}{Path(name).suffix}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with open(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return path
