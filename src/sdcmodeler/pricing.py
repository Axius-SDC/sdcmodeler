"""
What a model costs, computed locally before any call that spends.

SDCStudio's prices (Terms of Service, section 6; ``docs/user-guides/wallet-billing.md``):
1,000 credits per dollar. Since 2026-11-24 every new draft costs 100 credits,
however it is made (minted, copied or translated), and publishing a component
costs 100 more; a model costs 500, covering its draft, its root cluster and its
publication. Downloading an application or a kit costs 1,500, once per user per
model; settling a record 1,000. The estimate below resolves an assembly tree the
way the server does: 500 for the model; 200 (draft and publication) for every
other new cluster and every new component; anything with a ``ct_id`` is reused
and free. With a key the server's estimate endpoint is used; this is the
fallback without one, and it assumes the run publishes.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

CREDITS_PER_USD = 1000
#: A new draft, however it is made (minted, copied or translated).
DRAFT_CREDITS = 100
#: Publishing a component (a model's publication is in its 500).
PUBLISH_COMPONENT_CREDITS = 100
#: A new component or cluster in an assembly that publishes: its draft and its publication.
MINT_COMPONENT_CREDITS = DRAFT_CREDITS + PUBLISH_COMPONENT_CREDITS
ASSEMBLE_MODEL_CREDITS = 500
DOWNLOAD_APP_CREDITS = 1500
SETTLE_CREDITS = 1000
#: An application or a kit: one charge, once per user per model, covers them all.
CHARGED_DELIVERABLES = frozenset({"app:lightweight", "app:enterprise", "kit"})


def _walk(node: dict[str, Any], path: str, reuse: list, mint: list, problems: list) -> None:
    for comp in node.get("components", []) or []:
        label = comp.get("label", "")
        if comp.get("ct_id"):
            reuse.append({"path": f"{path}/{label or comp['ct_id']}", "ct_id": comp["ct_id"], "label": label})
        elif label and comp.get("data_type"):
            mint.append({"path": f"{path}/{label}", "label": label, "data_type": comp["data_type"]})
        else:
            problems.append(f"{path}: a component needs ct_id (reuse) or label and data_type (mint): {comp!r}")
    for cluster in node.get("clusters", []) or []:
        name = cluster.get("label", "")
        if cluster.get("ct_id"):
            reuse.append({"path": f"{path}/{name or cluster['ct_id']}", "ct_id": cluster["ct_id"], "label": name, "cluster": True})
            continue
        if not name:
            problems.append(f"{path}: a cluster needs a label")
        # A new cluster below the root is minted and billed like a component.
        mint.append({"path": f"{path}/{name}", "label": name, "data_type": "Cluster"})
        _walk(cluster, f"{path}/{name}", reuse, mint, problems)


def estimate_tree(tree: dict[str, Any], title: str = "", deliver: list[str] | None = None,
                  publish: bool = True, generate: bool = True, project: str = "") -> dict[str, Any]:
    """
    Resolve an assembly tree into what is reused, what would be minted, and the cost in credits.

    Returns ``{"estimate_id", "reuse", "mint", "problems", "model_credits",
    "mint_credits", "publish_credits", "total_credits", "mode"}``. ``estimate_id`` is the first
    twelve hex characters of the SHA-256 of the canonical tree and title; the
    MCP server's ``build_model`` requires it, so a build always follows the
    estimate the person saw.

    ``deliver`` (a normalized list: package, app:lightweight, app:enterprise,
    kit, in that order) joins the id when it is non-empty, as SDCStudio's
    ``estimate_id_for`` does since the build-and-deliver release, and adds
    ``deliver``, ``deliver_credits`` and ``build_credits``, with
    ``total_credits`` covering both.

    ``publish`` False (a draft build) leaves out the publication charges. ``publish`` and ``generate``
    (which counts only with ``publish``) join the id when the run does not both publish and generate, as
    SDCStudio's ``estimate_id_for`` does from 4.30.13; a default run's id is unchanged.
    """
    reuse: list = []
    mint: list = []
    problems: list = []
    _walk(tree, tree.get("label", "root"), reuse, mint, problems)
    # As the server's estimate since SDCStudio 4.28.0: mint_credits counts the drafts, publish_credits
    # their publication; the model's 500 covers its own.
    mint_credits = DRAFT_CREDITS * len(mint)
    publish_credits = PUBLISH_COMPONENT_CREDITS * len(mint) if publish else 0
    title = (title or "").strip()   # the server hashes the title as its serializer trims it
    body: dict[str, Any] = {"title": title, "tree": tree}
    if deliver:
        body["deliver"] = list(deliver)
    if project:   # a named project joins the id, as SDCStudio's estimate_id_for does (remote MCP PRD 3.19)
        body["project"] = project
    generate = bool(generate) and bool(publish)
    if not (publish and generate):
        body["publish"] = bool(publish)
        body["generate"] = generate
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    build_credits = ASSEMBLE_MODEL_CREDITS + mint_credits + publish_credits
    deliver_credits = DOWNLOAD_APP_CREDITS if any(d in CHARGED_DELIVERABLES for d in deliver or []) else 0
    out = {
        "estimate_id": hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12],
        "title": title,
        "reuse": reuse,
        "mint": mint,
        "problems": problems,
        "model_credits": ASSEMBLE_MODEL_CREDITS,
        "mint_credits": mint_credits,
        "publish_credits": publish_credits,
        "total_credits": build_credits + deliver_credits,
        # The path assemble/ takes: a new component makes it mixed, a new cluster alone does not.
        "mode": "mixed" if any(m["data_type"] != "Cluster" for m in mint) else "reuse",
    }
    if deliver:
        out.update({"deliver": list(deliver), "deliver_credits": deliver_credits, "build_credits": build_credits})
    return out
