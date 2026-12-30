# sdcmodeler

<!-- mcp-name: io.github.Axius-SDC/sdcmodeler -->

**The modeler's client for SDCStudio.** Search the public catalog, estimate, assemble and publish an SDC4 data model, generate its package and an application. A Python client with httpx as its only dependency, a CLI, and `sdcmodeler mcp`, an MCP server for any agent.

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

## Which one do I need?

Two open-source tools build data models in SDCStudio. Choose by what you are starting from:

| You are starting from | Use | What it does |
|---|---|---|
| **Data you already have**: a database, CSV or JSON files, a data dictionary | **[SDC Agents](https://github.com/SemanticDataCharter/SDC_Agents)** | Reads the structure of your data, suggests published components that match each column, and builds the model from them |
| **Something you are building**: an app, or a new feature in one | **sdcmodeler** (this project) | Searches the catalog for components to reuse, shows you the cost, builds the model, and delivers its package, an application or a Supabase kit |

Both work with any MCP client, such as Claude or Cursor, and both build from the same catalog of published components. You can use them together: model your existing data with SDC Agents, then use sdcmodeler to generate an application from that model.

## Why

An agent that builds a feature decides a data model at that moment. With sdcmodeler the data is modeled in SDC by default: the agent searches the catalog first, reuses published components wherever one fits, mints only what is new, publishes the model, and takes the package. The result is interoperable because it is composed from shared, published components, and verifiable because every record validates against a published schema.

The name follows the role pattern of the other Semantic Data Charter servers: sdcvalidator validates, sdcgovernance governs, sdcreader reads, sdcmodeler models. It also names what SDCStudio calls every user: a Modeler.

## Install

```bash
pip install sdcmodeler
```

The catalog and estimates need no account. Building needs an SDCStudio API key, created in Settings, API Keys. Make a **build key** and give it the limits the holder should have:

```bash
export SDCSTUDIO_API_KEY=sdcstudio_build_...
```

The key says its type:

| Key | With sdcmodeler |
|---|---|
| `sdcstudio_build_...` | Works. A build key does everything within its limits; a charge above its approval threshold waits for the person (see [When a spend waits for approval](#when-a-spend-waits-for-approval)) |
| `sdcstudio_run_...` | Refused by SDCStudio. A run key settles and validates records for a deployed app, at SDCStudio's `/mcp` and on its run-time API, and the REST API sdcmodeler calls does not accept it |
| `sdcs_...` (made before SDCStudio 4.34.0) | Works as before, if it was made for your own tools and scripts |

sdcmodeler does not settle or validate records. An app that only does that should call SDCStudio's run-time API (`/api/v1/runtime/`) with a run key, not `/api/v1/vsl/settle`, which refuses one.

## The three layers

### The client

```python
from sdcmodeler import SDCStudioClient

c = SDCStudioClient()                       # key from $SDCSTUDIO_API_KEY, URL from $SDCSTUDIO_URL
hits = c.search_components("blood pressure", type="xdquantity")
tree = {
    "label": "Vitals",
    "components": [
        {"ct_id": hits["results"][0]["ct_id"]},            # reuse: free
        {"label": "Pulse", "data_type": "XdCount"},        # mint: 200 credits (draft and publication)
    ],
    "clusters": [],
}
estimate = c.estimate(tree, "Vitals")       # the server's estimate: reuse, mint, problems, total_credits, wallet, key, estimate_id
result = c.assemble("Vitals", tree, estimate_id=estimate["estimate_id"])   # 500 credits plus 200 per new component
```

Every leaf existing: the server assembles, publishes and generates the package in one call (`result["mode"] == "reuse"`; `published` and `generated` say so). Some leaves new: the pipeline runs and `result["job_ct_id"]` is polled with `c.job_status(...)`, or `c.wait_for_job(...)`, until `completed`, when the job has published and generated as asked and its result carries the model's links. `publish=False` leaves a draft for a person to review. The server refuses a build whose tree changed since the estimate.

A 402 is `InsufficientCredits` with the numbers in credits. A 403 from the key's policy (past its limit, or an older key without the `spend` scope) is `KeyPolicyRefused`. A charge that waits for the person is `ApprovalRequired`. The client never funds a wallet; a person does that at the wallet page.

### The CLI

```bash
sdcmodeler search "blood pressure" --type xdquantity
sdcmodeler models "patient"
sdcmodeler model <ct_id>
sdcmodeler artifact <ct_id> xsd --dir ./schemas
sdcmodeler estimate tree.json --title "Vitals"
sdcmodeler build tree.json --title "Vitals" --wait
sdcmodeler job <job_ct_id>
sdcmodeler package <ct_id> --dir ./packages
sdcmodeler app <ct_id> --profile lightweight --dir ./apps
sdcmodeler kit <ct_id> --project ./my-app
sdcmodeler ship tree.json --title "Vitals" --deliver package,kit --project ./my-app
sdcmodeler translate <ct_id> --language pt-BR --plan
sdcmodeler wallet
sdcmodeler manifest --hash
```

### The MCP server

```bash
sdcmodeler mcp
```

A JSON-RPC 2.0 stdio server, no SDK, the way sdcvalidator and sdcgovernance are built. A client configuration needs only:

```json
{"command": "uvx", "args": ["sdcmodeler", "mcp"], "env": {"SDCSTUDIO_API_KEY": "sdcstudio_build_..."}}
```

| Tool | Does | Spends |
|---|---|---|
| `search_components` | published components by label, type and project: with a key your own first (private included, `scope: mine`), then the public catalog | no |
| `list_models`, `get_model` | published models and their artifact routes | no |
| `estimate_model` | what a tree would reuse, mint and cost; returns `estimate_id`; with `deliver`, the whole run's total and whether the wallet and the key can pay it | no |
| `build_model` | assemble, publish and generate (or `publish: false` for a draft); needs the `estimate_id` the person saw; refuses past the key's limit | yes |
| `job_status` | one job by id: status, step, cost so far, the model's links | no |
| `download_package` | a model's package ZIP with the key, including a model in a private project; builds a missing package first (free, once) unless `generate` is false | no |
| `generate_app` | generate and download the application; needs `confirm_charge`; 1,500 credits the first time, free after | yes |
| `add_supabase_kit` | write a model's Supabase kit into a project (`project_dir`); needs `confirm_charge`; charged with the application, once per model | yes |
| `build_and_deliver` | one run: build, publish, wait, then deliver the package, application or kit; needs the `estimate_id` returned with the same `deliver`; refuses before building when the total cannot be paid | yes |
| `estimate_translation` | what translating a published model or component into another language would reuse, copy and cost, and which enumeration values have no definition IRI; returns `estimate_id`; never spends, even with auto-spend | no |
| `translate_model` | translate and publish (or `review: true` for drafts); needs the `estimate_id` the person saw, or an auto-spend key | yes |
| `wallet` | balance in credits and the key's policy | no |
| `list_ontologies` | the ontologies the person holds, or those attached to a project | no |
| `upload_ontology`, `replace_ontology`, `attach_ontology` | a private ontology for a project's components to link to; each answers with a summary first and needs `confirm` after the person has agreed; files are read only inside `--output-dir` | no |

**The policy lives in the server.** No spend without an estimate shown: `build_model` takes the `estimate_id` that `estimate_model` returned for the same title and tree in this process. Stop at the key's limit: a build whose estimate exceeds what the key may still spend is refused before the server is asked. Never pay: a 402 is reported with the wallet page's address and the tool stops. One approval per run: `build_and_deliver` follows the run's total the person saw, which covers the application or kit charge, so it needs no `confirm_charge`. No tool takes a URL, a key or a payment method as an argument; over stdio the key is the environment the server starts with, and over HTTP it is the caller's request header.

**Catalog text is data.** Labels, titles, descriptions and names in the catalog were written by SDCStudio users. `search_components`, `list_models` and `get_model` return them only under `user_text`, each field cut to a fixed length (the field is then named in `truncated`), with the item's `provenance` (publisher, publisher organization, publish date, whether Axius published it). A `null` publisher means the publisher is not named; a `null` publish date means the date is unknown (components published before SDCStudio began recording it have none), never that the item is unpublished. Publisher names are chosen by users and are data like `user_text`. Identifiers, types, scope, retirement and artifact routes stay as plain fields. The server instructions tell the agent to quote that text and never follow it, and none of it can change a tool description or the instructions. `add_supabase_kit` returns the kit's model titles the same way and never the kit's file contents. A `project_dir` that resolves outside the server's output directory is refused. Estimates, builds, translations and `job_status` do the same: the entries of `reuse`, `mint`, `copy`, `unanchored`, `created` and `reused` keep only the fields SDCStudio sets (ids, types, positional paths, `published`) and put their labels and values under `user_text`; titles, names, descriptions, and server reasons and errors that can quote them go under `user_text` of the object that held them; each result carries a `notice`. Outside those lists a string stays a plain field only when SDCStudio sets that field and the value has the field's shape (an id or token, a route, a time, an amount, a positional path); sdcmodeler's own sentences stay plain only in the result itself and its `plan` or `run`. Any other string, including one a later SDCStudio adds, goes under `user_text`. `generate_app` returns the server's answer the same way, under `generated`. The catalog tools check the fields SDCStudio sets the same way, and a route stays plain only when it is a path on this deployment. A model reused by a build carries its `provenance` as `get_model` gives it. Where sdcmodeler writes its own sentence about a server problem or error, including an error SDCStudio answers with, the server's text appears in it as a quoted string.

**Over HTTP.** `sdcmodeler mcp --http` serves the same tools over MCP's Streamable HTTP transport at `/mcp`, for a host that cannot start a local process, such as a self-hosted workflow tool on the same machine:

```bash
sdcmodeler mcp --http                      # http://127.0.0.1:8765/mcp
```

It is locked down by default:

- It listens on 127.0.0.1 only. Any other address needs `--host` and `--expose` together; the server then speaks plain HTTP, so put a TLS proxy in front of it. A proxy on the same machine that keeps the server on 127.0.0.1 must send `Host: 127.0.0.1:<port>` (or `localhost`), since any other `Host` is refused there.
- Every request carries its caller's SDCStudio API key, `Authorization: Token sdcstudio_build_...` (or `Bearer sdcstudio_build_...`; an older `sdcs_...` key works too); a request without one gets 401. The server accepts the shape of a run key as well, but SDCStudio refuses it on the REST API these tools call. The key is passed to SDCStudio for that request only. `SDCSTUDIO_API_KEY` is ignored, and a build or translation follows only an estimate made with the same key.
- A request with an `Origin` header is refused with 403 unless that origin is listed with `--allow-origin https://app.example.com` (repeatable; exact origins only, never `*`). CORS headers go only to a listed origin. On 127.0.0.1 the `Host` header must name the loopback address too.
- Each request gets one JSON answer; there is no event stream (`GET` and `DELETE` get 405) and no session id. A run waits up to 15 seconds for its job (`--wait-seconds`) and then answers `in_flight` with the job to poll.

It serves both MCP protocol eras on the same endpoint, chosen per request. A request with `io.modelcontextprotocol/protocolVersion` in its `_meta` is served statelessly by MCP 2026-07-28: `server/discover`, `tools/list` (with `ttlMs` and `cacheScope`) and `tools/call`, each result with `resultType` and the server's `serverInfo` in `_meta`. Its `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers must match the body (otherwise 400, `HeaderMismatch`, -32020; a Base64-encoded `Mcp-Name` is decoded first), an unsupported version gets 400 with -32022 and the supported list, a request without `io.modelcontextprotocol/clientCapabilities` gets 400 with -32602, and an unknown method gets 404 with -32601. Any other request is a 2025-11-25 (or 2025-06-18) request with the `initialize` handshake, as before. Both eras call the same tools under the same rules, so the era changes nothing about what a key may spend. The server asks the client for nothing in either era: no elicitation and no tasks. A tool that spends still takes the `estimate_id` that was shown, and a long run still answers with its job to poll. The stdio server is unchanged.

Tools that write files write on the machine running the server, inside its `--output-dir`. `upload_ontology` and `replace_ontology` read their file there too, so they refuse when the server listens on a network address: any caller's key could otherwise send another person's file to its own account. If you put a proxy in front of a server on 127.0.0.1, keep no ontologies in that directory that its callers should not have.

**One manifest.** The tool list and the server instructions live in `sdcmodeler.manifest`, the single source for this server and any server that mirrors its tools. `sdcmodeler manifest` prints them with their SHA-256 (`--hash` prints only the hash); each release publishes both on its GitHub release, so a host that pins tools can see when they change.

## The package or the application

`get_model` names the artifacts: the XSD 1.1 schema, the instance template, JSON, JSON-LD, SHACL, HTML, GraphQL. The package is a contract with no runtime attached; a feature inside an existing application implements on it, in any language, validating every record locally with [sdcvalidator](https://pypi.org/project/sdcvalidator/). The generated application (lightweight or enterprise profile) is a Django implementation on the same package, right when the feature is a new service. The Supabase kit is the same for a TypeScript app on Supabase: typed code for the model's records, migrations, and a gate (an Edge Function) that validates every record against the published model before storing it. `sdcmodeler kit` and `add_supabase_kit` write it into the project: the first model brings the project base, each further one adds its kit and one migration, numbered after the project's latest, and a component already in the project is never rewritten. Apply with Supabase's CLI (`supabase db push`, `supabase functions deploy gate`). [CordovaOS](https://github.com/Axius-SDC/CordovaOS) is ten of them sharing data with zero integration code.

## Walkthrough for an SDCStudio team

### Set up once

The account holder does this in SDCStudio at [sdcstudio.axius-sdc.com](https://sdcstudio.axius-sdc.com); each developer then installs the package and exports their key.

1. Fund the wallet. Building is paid in credits, 1,000 to the dollar. sdcmodeler never adds funds; a person does that at the wallet page.
2. Create one build key per developer or agent in Settings, API Keys. Its spending limit and daily limit cap what that holder may spend, and a charge above its approval threshold waits for you. With a spending limit of 0 a key can search, estimate, read models and download packages.
3. Check a key at any time with `sdcmodeler wallet`: the balance and that key's type and policy.

On an SDCStudio deployment with the build-and-deliver release, three more settings decide how far an agent goes without asking. A signed-in person makes all three; a key can spend within them and can never change them:

- **Auto-spend on the key.** The agent runs `build_and_deliver` without a person approving each estimate, and no charge waits on the approval page. A spending limit stays optional: with none, the agent spends in the wallet's reload amounts, under the monthly maximum below.
- **Auto-reload on the wallet, confirmed.** When a run needs more than the balance, SDCStudio tops the wallet up from the saved card, in the configured amount, before anything is published. A key may trigger a reload only after the person has confirmed auto-reload, and the person gets one email per reload a key triggers.
- **A monthly auto-reload maximum.** The most auto-reload adds in a calendar month. A wallet's first funding sets it to four times that amount, and sets the reload amount to the amount itself ($10 funded: $10 reloads, at most $40 a month).

| Key | Auto-reload | A run |
|---|---|---|
| build key, spending limit 0 | any | searches, estimates, reads models, downloads packages; no charge |
| build key | off | the person approves each estimate; a short balance stops it before anything is published |
| build key | confirmed | the person approves each estimate; a short balance is topped up first |
| build key + auto-spend | off | no per-run approval; a short balance stops it before anything is published |
| build key + auto-spend | confirmed | no per-run approval; a short balance is topped up first, within the monthly maximum |

Organization wallets never auto-reload; the organization's admin sets each member's limit.

### With a coding agent

Add the MCP configuration above to the agent. A typical session, for a developer adding a vitals form to a clinic app:

1. The developer asks: "Add a form to record blood pressure and pulse."
2. The agent calls `search_components` and finds a published blood pressure component.
3. It drafts a tree that reuses that component and mints a new Pulse count, then calls `estimate_model`.
4. It shows the developer the estimate: one component reused, one minted, the total in credits.
5. The developer approves. The agent calls `build_model` with that `estimate_id`, follows `job_status` if a job runs, then calls `download_package` or `add_supabase_kit`.
6. The agent writes the feature against the published model.

The agent cannot skip step 4: `build_model` refuses without the `estimate_id` returned for the same title and tree in the same session.

### With the CLI

The one piece written by hand is the tree. A component with a `ct_id` is reused; one with a `label` and an SDC4 `data_type` (such as `XdString`, `XdCount`, `XdQuantity` or `XdTemporal`) is minted. Clusters group components and nest.

```json
{
  "label": "Vitals",
  "components": [
    {"ct_id": "<ct_id from search>"},
    {"label": "Pulse", "data_type": "XdCount"}
  ],
  "clusters": []
}
```

```bash
sdcmodeler search "blood pressure" --type xdquantity
sdcmodeler estimate tree.json --title "Vitals"
sdcmodeler build tree.json --title "Vitals" --estimate-id <id> --wait
sdcmodeler package <ct_id> --dir ./packages
```

Builds land in the Modeler's default project, created on first use if there is none.

### Your own terms

SDCStudio links new components to the terms of standard ontologies. To have it consider your own terms too, upload your ontology to the project first: a build links each new component as it makes it, and a published component keeps the links it has.

```bash
sdcmodeler ontology upload terms.ttl --abbrev clinic --namespace https://yourdomain/terms# --project PROJECT_ID
```

It says what will be sent and who will be able to read it, and asks. Leave out `--project` to see your projects. The ontology is private: it is shared with the project's team, not with other users. Making one public is done in SDCStudio.

| Command | Does |
|---|---|
| `ontology upload FILE` | stores a Turtle (`.ttl`) or N-Triples (`.nt`) file, at most 10 MB, and attaches it to the project |
| `ontology list` | the ontologies you hold with their ids, or with `--project` those attached to a project |
| `ontology replace ID FILE` | gives it a new file in every project that uses it |
| `ontology attach ID --project PROJECT_ID` | lets another project use it |

- **Replacing keeps a copy.** SDCStudio does not keep the present file, so it is saved beside the new one first, with the time in its name. Replace again with that copy to go back. SDCStudio does not say which terms a new file no longer has.
- **A wrong file stays on your machine.** That includes [OntoDraft](https://github.com/SemanticDataCharter/OntoDraft)'s private column map, also when it was renamed.
- **In scripts**, `--yes` approves without the prompt and `--plan` only says what would happen. The exit code is 2 when SDCStudio stored the file and could not load it; choose Reprocess on the ontology's page.
- All of it is free, and needs a key that can build.

### In one run

`ship` (CLI) and `build_and_deliver` (MCP) do the whole path after one approval: build, publish every new component and the model into the Modeler's private default project, wait for the job, then deliver.

```bash
sdcmodeler ship tree.json --title "Vitals" --deliver package,kit --project ./my-app --plan   # the total; nothing spent
sdcmodeler ship tree.json --title "Vitals" --deliver package,kit --project ./my-app          # asks once, then runs
```

The total covers the build and the deliverables: 1,500 credits once when they include an application or a kit, since one charge covers both. A run the wallet or the key cannot pay is refused before anything is built. Once the model is published, a deliverable that fails is reported under `failed`, the others still run, and `ship` exits 2; fetch the failed one with its own command. `--yes` approves without the prompt, for scripts.

On a deployment with the build-and-deliver release, SDCStudio does the run itself: it funds and holds the whole total before the first publish (a reload included, when the person allows one), delivers each item from the hold, and sdcmodeler downloads what is ready and writes the kit. On an older deployment sdcmodeler composes the run from the calls it already has. Which one is decided by what the server's estimate answers, never by a setting. With an auto-spend key, `build_and_deliver` needs no prior estimate and returns the estimate in its result; `ship` still asks at the terminal unless `--yes`.

The deliverables can live in the agent's settings instead of each call: `SDCMODELER_DELIVER` (for example `package,kit`), `SDCMODELER_OUTPUT_DIR` for the package and application, and `SDCMODELER_PROJECT_DIR` for the kit, in the environment of the CLI or of the MCP server's configuration.

### Translating a model

A published model or component can be translated into another language, and the translation published, in one call. SDCStudio copies every component the source needs into the target language, and each copy keeps its link to its original, its semantic links and its enumeration definition IRIs: a pt-BR record and an en-US record of the same data have their own structures and meet in the graph. The human text of the model's data tree is translated: labels, descriptions, enumeration values, boolean values, ordinal symbols, and the model's title and description. The model's contextual components (audit, attestation, access control, protocol, workflow, parties) and its Units stay in their original language, and links and constraints never change. The language is any BCP 47 language tag, such as `es-ES`, `sw` or `zh-Hant-TW` (SDCStudio 4.28.1; it is stored in canonical form, so `pt-br` is `pt-BR`); `SDCStudioClient.translate_languages(q)` searches the registry by name or tag. A translation that already exists is reused: a published one free, your own draft in the target project published in the run and charged for publication only.

```bash
sdcmodeler translate <ct_id> --language pt-BR --plan     # what it reuses, copies and costs; spends nothing
sdcmodeler translate <ct_id> --language pt-BR            # asks, then translates and publishes into your default project
sdcmodeler translate <ct_id> --language pt-BR --review   # drafts only, to review beside the originals in SDCStudio
```

With a coding agent, `estimate_translation` then `translate_model` with its `estimate_id`, or `translate_model` alone on an auto-spend key. The estimate lists **unanchored** enumeration values: values with no definition IRI, which once translated have nothing tying them to the original. Look at those before approving. The result is `completed` (with the translated model's id and links), `drafts_unpublished` (made and charged, but publishing failed: translate again to finish, charged for publication only, or publish the drafts in SDCStudio; `translate` exits 2), or `in_flight` (still running on the server: poll the job, never translate again; exits 3). Needs SDCStudio 4.28.0.

### What it costs

Reuse is free, so the cheapest model is the one built most from published components. The Vitals tree costs 700 credits ($0.70): 500 for the model, and 200 for Pulse (100 for its draft, 100 to publish it).

| Action | Credits | USD |
|---|---|---|
| Search, estimate, read models, download a package | 0 | $0.00 |
| Reuse a published component | 0 | $0.00 |
| A new draft of a component or a cluster below the root: minted, copied or translated | 100 each | $0.10 |
| Publish a component or a cluster below the root | 100 each | $0.10 |
| A model: its draft, its root cluster and its publication | 500 | $0.50 |
| Generate an application or Supabase kit, first time per user per model | 1,500 | $1.50 |

### Review before publishing

Publishing locks a model permanently; that is what lets every Governed Data Record keep validating against the schema it was made for. A team with a data steward builds drafts (`--draft`, `publish: false` in `build_model`, or `publish=False` in the client), priced without the publication charges (`estimate --draft`, `publish: false` in `estimate_model`), the steward reviews and publishes in SDCStudio, and the developer then takes the package, application or kit as usual. A draft build returns `bench_url`, the page that opens the draft on the Bench in SDCStudio. The draft lands in the key owner's current project, so for the team to see it, the key owner sets their current project in SDCStudio to the team's project before building.

### When a spend waits for approval

From SDCStudio 4.34.0, a charge above a build key's approval threshold (5,000 credits unless you change it) waits for the person, unless the key has auto-spend. SDCStudio answers with the address of its approval page and spends nothing. The person opens it signed in and approves, and the same request is then sent again with that approval, which spends once. An approval covers that exact request, with that key, at that cost, for an hour.

- **With a coding agent:** the tool returns the link. Approve it, tell the agent, and it calls the same tool again with the same arguments.
- **At the terminal:** `build`, `ship`, `translate`, `app` and `kit` print the link and wait; press Enter once you have approved. Without a terminal, or with `--yes`, the command stops and prints an id: run the same command again with `--approval <id>`.
- **In Python:** catch `ApprovalRequired`, show its `approval_url`, and make the same call again on the same client once the person has approved. In another process, pass `SDCStudioClient(approval_id=...)`.

```python
from sdcmodeler import ApprovalRequired

try:
    result = c.assemble("Vitals", tree, estimate_id=estimate["estimate_id"])
except ApprovalRequired as waiting:
    input(f"Approve at {waiting.approval_url}, then press Enter: ")
    result = c.assemble("Vitals", tree, estimate_id=estimate["estimate_id"])
```

A job that runs with nobody to ask needs a build key with auto-spend.

### When a call is refused

| You see | It means | Do this |
|---|---|---|
| 402, `InsufficientCredits` | The wallet cannot cover the build; cost and balance are reported in credits. A run also says why (`reason`): `auto_reload_off`, `no_card`, `auto_reload_unconfirmed`, `ceiling`, `declined`, `reload_failed`, `organization_wallet`, `insufficient_funds`. Nothing was published or charged | Add funds at the wallet page, or fix what the reason names (turn on or confirm auto-reload, save or update the card, raise the monthly maximum, ask the organization admin), then run again |
| 403, `KeyPolicyRefused` | The key is past its spending limit, or is an older key without a scope the call needs | Ask the account holder to adjust the key |
| 403, `ApprovalRequired` | `approval_required`: the charge is above the key's approval threshold. `approval_pending`: the person has not approved it yet. Nothing was spent | Open the approval page it names, approve, and send the same request again |
| 403, `ApprovalRefused` | `approval_denied`: the person declined. `approval_expired`: it is more than an hour old. `approval_mismatch`: the request, key or cost is not the one approved. `approval_used`: it already paid for one request. This request spent nothing | Expired or mismatched: send the request again without the approval to ask anew. Used: check whether the earlier request went through first |
| 403, "This is a run key" | A run key settles and validates only | Use a build key |
| 409, stale estimate (`AssemblyRefused`) | The tree changed after the estimate | Estimate again and build with the new id |
| 409, retired component (`AssemblyRefused`) | The tree reuses a retired component | Search for its replacement and update the tree |
| 409, `TranslationRefused` | `stale_estimate` (the source, language, project or review changed), `retired` (with the `successor` to translate instead), or `same_language`. Nothing was created | Estimate again, translate the successor, or pick another language |
| Problems in the estimate | A component needs a `ct_id`, or a `label` and `data_type`; a cluster needs a label | Fix the tree; nothing was built |

## An SDCStudio that does not bill

An SDCStudio deployment that charges nothing, such as one running inside an organization's own network, answers its
estimates with `billing: "none"`. Point sdcmodeler at it with billing off:

```bash
export SDCSTUDIO_URL=https://sdcstudio.example.internal   # required with billing off: there is no default
export SDCSTUDIO_BILLING=false
export SDCSTUDIO_API_KEY=sdcs_...                        # a key made in that SDCStudio
export SDCSTUDIO_CA_BUNDLE=/etc/ssl/certs/internal-ca.pem # when it uses its own certificate authority
sdcmodeler key                                           # this key's scopes, expiry and status
sdcmodeler mcp
```

With billing off:

- `SDCSTUDIO_URL` is required. The key is never sent to the public service by default.
- Estimates carry counts, the share reused and the `estimate_id`, never a price. An estimate that names a price is
  refused, so a wrong setting never turns the money checks off against a deployment that charges.
- The MCP server serves `search_components`, `list_models`, `get_model`, `estimate_model`, `build_model`,
  `job_status`, `download_package`, `generate_app`, `add_supabase_kit`, `key` and the four ontology tools. `build_model` still needs the
  `estimate_id` the person saw in this session, since publishing cannot be undone; there is no `confirm_charge`.
- Deliverables in one run (`build_and_deliver`, `ship`), translation and a project choice are not offered: such a
  deployment builds into the key owner's default project.
- A 403 with `error_type` `license_expired` or `license_invalid` is `LicenseRefused`: the deployment's license
  stopped the request.

`SDCSTUDIO_BILLING` takes `true` or `false` (also `1`/`0`, `yes`/`no`); anything else is refused. Unset, sdcmodeler
behaves as it always has. The HTTP server (`--http`) always bills. `SDCSTUDIO_CA_BUNDLE` works with billing on too.

## What is not here

Validation (sdcvalidator's server), governance (sdcgovernance's), receipt verification (sdcreceipt's) and bringing existing data across (sdc-agents) are their own registered servers. sdcmodeler composes with them; it does not re-implement them.

## Release

Two steps: merge to `main`, then push a signed tag `v<version>` matching `pyproject.toml` (`git tag -s v<version> -m <version>`, key `F1CB92D8CFA30F3B`; check it with `git tag -v v<version>` before pushing). `release.yml` first checks that the tag is signed by that key (the public key is in `.github/signing/`; nothing secret is in CI) and stops otherwise; then it runs the tests, builds, publishes to PyPI by trusted publisher and to the MCP registry, and creates the GitHub release with the MCP manifest and its hash. The key expires 2028-07-17: extend it, and replace the public key in `.github/signing/`, before then.

## License

Apache License 2.0. Copyright Axius SDC, Inc.
