# Changelog

All notable changes to `sdcmodeler` are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/); versions carry the leading 4
of the SDC4 reference model.

## [Unreleased]

## [4.16.0] - 2027-01-02

The HTTP server also speaks the newer MCP protocol version, 2026-07-28.

### Added
- **`sdcmodeler mcp --http` serves MCP 2026-07-28 as well**, statelessly, beside the 2025-11-25 handshake, on the same
  `/mcp`. The era is read from each request's `_meta`.
  - `server/discover`, `tools/list` with `ttlMs` and `cacheScope`, and `tools/call`; every result carries
    `resultType` and `serverInfo` in `_meta`.
  - `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` must match the body (400, `HeaderMismatch` -32020; a Base64
    sentinel `Mcp-Name` is decoded first). An unsupported version gets 400, -32022, with the supported list; missing
    client capabilities get 400, -32602; an unknown method gets 404, -32601; an unknown tool gets -32602.
  - One policy below both eras: both call the same tool handlers, so an estimate binds a build to the same key in
    either era. Every lock-down stays (127.0.0.1 by default, the caller's key on every request and checked first,
    `Origin` checked, no wildcard CORS, `--expose`). No session id; `GET` and `DELETE` get 405.
  - No elicitation and no tasks: a spending tool still takes the shown `estimate_id`.

### Changed
- Over HTTP, an unknown `MCP-Protocol-Version` on a 2025-11-25 request is refused with -32022 and the supported list
  (was -32600), and the error carries the request id.
- Over HTTP, a notification (a message without an `id`) is accepted with 202 and runs nothing; a `tools/call` sent as
  a notification no longer runs the tool.
- The CORS preflight allows the `Mcp-Method` and `Mcp-Name` headers.
- The MCP registry entry says what `sdcmodeler` is for in plain words: "Design data models with your coding agent:
  field meanings, units and validation rules built in."

The stdio server and the manifest hash are unchanged.

## [4.15.0] - 2026-12-30

Upload your own ontology from the terminal or through an assistant.

### Added
- Private ontologies, so the components you build can link to your own terms. All of it is free:
  - `sdcmodeler ontology upload` stores a Turtle or N-Triples file as a private ontology and attaches it to a project.
  - `sdcmodeler ontology replace` gives it a new file in every project that uses it. SDCStudio does not keep the present
    file, so sdcmodeler saves a copy beside the new one first, and replaces nothing when it cannot.
  - `sdcmodeler ontology list` and `sdcmodeler ontology attach`.
  - The MCP tools `list_ontologies`, `upload_ontology`, `replace_ontology` and `attach_ontology`, with and without
    billing. Nothing is sent until the person has seen a summary that says whose team will be able to read the ontology.
  - Checked before anything is sent: the file type, 10 MB, UTF-8, the namespace, and that the file is not a column map.
  - The tools read files only inside `--output-dir`. A server open to a network (`--expose`) reads none.
- The manifest hash changes.

### Documentation
- The README opens with "Which one do I need?": SDC Agents when you start from data you already have, sdcmodeler when you start from something you are building.

## [4.14.0] - 2026-12-23

sdcmodeler works with an SDCStudio that does not bill.

### Added
- `SDCSTUDIO_BILLING=false` (or `SDCStudioClient(billing=False)`) for an SDCStudio that does not bill:
  - `SDCSTUDIO_URL` is required, with no default.
  - Estimates carry counts, `reuse_share`, `billing: "none"` and an `estimate_id` of the title and the tree, never a
    price. An estimate that names a price is refused (`ConfigurationError`), so the money checks stay on against a
    deployment that charges.
  - The MCP server serves its own tool list and instructions, with no price, wallet or `confirm_charge`; `key`
    replaces `wallet`. `build_model` still needs the `estimate_id` the person saw in this session.
  - Deliverables in one run, translation and a project choice are refused.
  - The CLI has `key`.
- `SDCSTUDIO_CA_BUNDLE` (or `ca_bundle=`): verify a deployment's own certificates.
- `LicenseRefused`: a 403 with `error_type` `license_expired` or `license_invalid`.

### Unchanged
- With `SDCSTUDIO_BILLING` unset the tools, the instructions and the manifest are 4.13.1's (the manifest hash is the
  same). The HTTP server always bills. A value other than true or false is refused.

## [4.13.1] - 2026-12-19

### Fixed
- `estimate_model` and `build_model` said a new cluster costs 200 credits. The model's top cluster is in the model's
  500, as SDCStudio prices it and `pricing.py` already said; 200 is for each new component and each other new cluster.
  A tree of three new components under a new top cluster is 1,100 credits, not 1,300. The manifest hash changes.

## [4.13.0] - 2026-12-19

The tools describe SDCStudio 4.35.0's declared constraints, so an assistant can put the limits a person asks for
into the tree instead of into a description. The manifest hash changes; the tools' names and inputs do not.

### Changed
- `estimate_model`, `build_model` and `build_and_deliver` describe the tree in full (`manifest.TREE`): a new
  component's `constraints` for each type (allowed values with their definition IRIs, lengths, a pattern, a default,
  bounds, digits, a temporal's forms), and `required` on a component, new or reused, which makes its cluster refuse
  a record without it. Limits written only in a description are not enforced, and a member not marked required is
  optional.
- `estimate_model` says the result shows each new component's constraints and which members are required
  (`will_publish.items`), and the tree's warnings.
- `search_components` says a description is its modeler's words and may name limits the component does not
  enforce: to limit a value, declare a new component with constraints, which the build reuses a published one for
  only where the label and the constraints match.

## [4.12.0] - 2026-12-17

Works with SDCStudio 4.34.0's two key types: build keys (`sdcstudio_build_...`) and run keys (`sdcstudio_run_...`).
Older `sdcs_` keys keep working. sdcmodeler needs a build key: SDCStudio refuses a run key on the REST API it calls.
The MCP tools and instructions are unchanged, and so is the manifest hash.

### Added
- A charge above a build key's approval threshold waits for the person (SDCStudio's `403 approval_required`).
  sdcmodeler shows the approval page, says nothing was spent, and sends the same request again with the
  `SDC-Approval` header once the person has approved.
  - Client: `ApprovalRequired` (`approval_required`, `approval_pending`), with `approval_url`, `approval_id` and
    `estimated_cost_credits`. The client remembers the approval, so the same call made again carries it.
    `SDCStudioClient(approval_id=...)` carries one into another process, and `on_approval` is called when a
    request waits.
  - Client: `ApprovalRefused` (`approval_denied`, `approval_used`, `approval_mismatch`, `approval_expired`).
  - CLI: `build`, `ship`, `translate`, `app` and `kit` print the page and wait at a terminal. Without one, or with
    `--yes`, they stop and print the `--approval ID` to run the same command with.
  - MCP: the tool returns the page; calling it again with the same arguments after the approval spends once.
  - The page is given as a link only when it is on the deployment sdcmodeler is set to use.

### Changed
- `sdcmodeler mcp --http` accepts `sdcstudio_build_` and `sdcstudio_run_` keys as well as `sdcs_` ones.

### Fixed
- `key_policy()` finds this key's row by the prefix the server shows, whatever its length, so a new key's limits and
  auto-spend are seen. Rows from SDCStudio 4.34.0 also carry `type` (`build`, `run`, or null for an older key).

### Removed
- The constant `sdcmodeler.client.KEY_PREFIX_SHOWN`: a key's shown prefix no longer has one length.

## [4.11.0] - 2026-12-12

The person confirms the project a build or translation publishes into, as SDCStudio does from 4.33.0 (#39). MCP
callers of `build_model`, `build_and_deliver` and `translate_model` must now send `project`: the ct_id of the
project the estimate named, after the person confirmed it. This is a change for every MCP client of these tools.
The CLI is unchanged.

### Changed
- `estimate_model` and `estimate_translation` take an optional `project`. The estimate names the project the run
  publishes into (`will_publish.project`, with whether it is public) and lists the projects the person may choose
  under `projects`, from an SDCStudio that has the project choice.
- `build_model`, `build_and_deliver` and `translate_model` require `project` and refuse, before any call to
  SDCStudio, a build or translation without it. They refuse one whose project differs from the estimate's.
  Against an SDCStudio that names no project, the run goes into the default project as before.
- `client.estimate` and `client.assemble` take `project`, and a named project joins the `estimate_id`, as
  SDCStudio's does. An estimate made without one hashes as before.
- `build_and_deliver` no longer says it publishes into a private default project. The download descriptions spell
  out GQL as the ISO graph query language, not GraphQL.

## [4.10.0] - 2026-12-07

An estimate covers the run's `publish` and `generate` settings, matching SDCStudio 4.30.13. Builds with
`sdcmodeler build --no-generate`, or MCP `build_model` with `generate: false`, that pass an `estimate_id` need
4.10.0 once SDCStudio 4.30.13 is live: estimate them again with `estimate --no-generate` or `estimate_model` with
`generate: false`. Default and draft builds are unaffected.

### Changed
- An estimate covers the run's `publish` and `generate` settings, as SDCStudio's does from 4.30.13: the
  `estimate_id` of a draft, or of a published build without the package, differs from a default run's. A default
  run's id is unchanged.
  - `client.estimate(..., generate=False)` sends `generate: false`; the local estimate binds both settings the same way.
  - `sdcmodeler estimate --no-generate` prices a build without the package, to go with `build --no-generate`.
  - MCP `estimate_model` takes `generate`; `build_model` needs an estimate made with the same `publish` and
    `generate`, and says so when it was not.

## [4.9.1] - 2026-12-06

### Changed

- **Files are written only where they are sent.**
  - A Supabase kit writes only under `supabase/functions/_shared/sdc/` and `supabase/functions/gate/`, with plain
    relative paths and no symbolic link below the project. Every path is checked before the first write, so a
    refused kit writes nothing. A migration name must be one `.sql` file name.
  - A downloaded package, application or artifact is saved under the server's file name only when it is one plain
    file name; otherwise under sdcmodeler's own (`package-<ct_id>.zip`, `app-<ct_id>.zip`, `dm-<ct_id>.<kind>`).
    The file is opened without following a link. The returned `path` is always where the file is.
- **`build_model` holds to the estimate shown.** It builds only with an estimate made with the same `publish`
  setting, and refuses when the total differs from the one the person saw, as `build_and_deliver` and
  `translate_model` already did. `publish` and `generate` must be booleans.
- **`build_model` and server-funded `build_and_deliver` runs send the total the person saw**
  (`expected_total_credits`, SDCStudio 4.30.9), so the server refuses a run that would cost more before anything
  is funded; a refusal says to estimate again. Older servers ignore the field.
- **`confirm_charge` must be `true`** in `generate_app` and `add_supabase_kit`; any other value is refused.
- **The client-side key limit counts reserved credits**, as the run path already did.
- **Server text is quoted in more places.**
  - The `wallet` and `add_supabase_kit` results are quoted, with the notice.
  - Catalog pages quote their own fields; the catalog notice is always sdcmodeler's.
  - Strings where SDCStudio gives objects (catalog results, components, the entry lists) go under `user_text`, cut
    to the limit, as does a server's own `user_text`.
  - Fields named like sdcmodeler's own are never taken from the server's answer.
  - `build_model`'s next step names a job id or Bench link only when it has its shape and the link is on the
    deployment; a problem's path and ct_id are quoted unless they have their shape.
  - Error text is read from `error`, `detail`, `reason` or `message`; a value that is not a string is shown as JSON.
- **Ids are checked before they go into a route.** A `ct_id`, `job_ct_id` or artifact kind that is not an id is
  refused before any request.
- The translation summary says how many unanchored values it left out after the first ten.
- Over stdio a JSON-RPC response sent to the server is not answered, as over HTTP, and a batch is refused in the
  same words on both transports.
- SECURITY.md describes `--http` and lists 4.9.x as supported.

The manifest hash changes: the `publish` descriptions of `estimate_model` and `build_model`, and the `wallet` and `add_supabase_kit` descriptions, changed.

## [4.9.0] - 2026-12-03

### Added

- **`sdcmodeler mcp --http`**: the same MCP tools over the Streamable HTTP transport (MCP 2025-11-25) at `/mcp`,
  locked down by default.
  - It listens on 127.0.0.1. Listening on any other address needs `--expose`; the server speaks plain HTTP, so put a
    TLS proxy in front of it.
  - Every request carries its caller's SDCStudio API key (`Authorization: Token sdcs_...` or `Bearer sdcs_...`), and
    a request without one gets 401. The key is passed to SDCStudio for that request only, and the environment's key
    is never used. A build or translation follows only an estimate made with the same key.
  - A request whose `Origin` is not listed with `--allow-origin` gets 403. No origin is listed by default, and `*`
    is refused. CORS headers go only to a listed origin. On 127.0.0.1 the `Host` header must name the loopback
    address.
  - Each request gets one JSON answer: notifications get 202, `GET` gets 405, an unsupported `MCP-Protocol-Version`
    gets 400, and batches are refused. A run waits up to 15 seconds for its job (`--wait-seconds`), then answers
    `in_flight`.
- Over stdio nothing changes: `sdcmodeler mcp` is still the default, with the environment's key.

## [4.8.5] - 2026-12-03

### Changed

- **Catalog fields keep only values of their shape.** `search_components`, `list_models`, `get_model` and the
  model titles `add_supabase_kit` returns now check the fields SDCStudio sets (ids, types, times, artifact routes)
  the same way the other results do. A value of the wrong shape goes under `user_text`.
- **A route is a path on the deployment.** A route stays plain only when it is a path from the deployment's root,
  or that path on the deployment's own base URL. A route to any other host, or one starting `//`, goes under
  `user_text`. The wallet page named in a 402 is used only when it is such a path.
- **Server codes in error messages are tokens or quoted.** The reason a run was not funded, an error type and a
  translation's successor appear as they are when they are plain codes, and as quoted strings otherwise.

## [4.8.4] - 2026-12-03

### Changed

- **A field SDCStudio sets keeps only a value of its shape.** In the quoted results, a string under a field
  SDCStudio sets stays a plain field only when it looks like what that field holds: an id or token, a route, a
  time, an amount, or a positional path. sdcmodeler's own sentences (`summary`, `refusals`, `next`) stay plain only
  in the fields sdcmodeler writes (a run's `plan`, `next`, `delivered`, `failed`); `job_status` and the server's
  part of every other result get none of them. Any other string goes under `user_text`, wherever it appears. The
  same check applies to entries in the component and value lists, where a value that is not a string, number or
  boolean also goes under `user_text`. Without a key, the local estimate's `path` (built from the tree's labels)
  is now under `user_text`.
- **`generate_app` quotes the server's answer**, under `generated`, as the other tools do.
- **Error text is quoted once.** An error from SDCStudio shows its `error`, `detail` or `message` as one quoted
  string, not the whole body encoded twice. This applies to the message when a translation job does not start, too.

## [4.8.3] - 2026-12-03

### Changed

- **Unknown text in results counts as user text.** In the results of the six tools quoted since 4.8.2, a string
  outside the component and value lists stays a plain field only when its field is one SDCStudio or sdcmodeler
  sets: ids, states, routes, money, positional paths, and sdcmodeler's own sentences. Any other string, including
  one a later SDCStudio adds, goes under `user_text`.
- **A model reused by a build carries its `provenance`.** `build_model` and `build_and_deliver` gather the
  publisher fields of the reused model under `provenance`, as `get_model` does.
- **Error text from SDCStudio is quoted.** When SDCStudio answers with an error (a retired component, a title
  already taken, a refused translation, a key or wallet refusal, any other failed call), the server's text appears
  in sdcmodeler's message as a quoted string. This applies in the library, the CLI and MCP tool errors.

## [4.8.2] - 2026-12-03

### Changed

- **Estimate, build, translation and job text is returned as data.** `estimate_model`, `build_model`,
  `build_and_deliver`, `estimate_translation`, `translate_model` and `job_status` now treat text the same way the
  catalog tools do. Entries of `reuse`, `mint`, `copy`, `unanchored`, `created` and `reused` keep only the fields
  SDCStudio sets (ids, types, positional paths, `published`), and their labels and values move under `user_text`.
  Titles, names, descriptions, and the server's reasons and errors also move under `user_text` of the object that
  held them. Each result carries a `notice`, and the server instructions and the six tool descriptions say so. This
  changes result shapes: for example, `reuse[i].label` is now `reuse[i].user_text.label`. Only the MCP results
  change shape; the Python API and the CLI return SDCStudio's shapes, with the message changes below.
- **Server text inside sdcmodeler's own sentences is quoted**, in the library and the CLI as well. Tree problems
  (`refusals`, `RunRefused`), failed translations, failed deliveries and the translation summary's project name now
  show the server's or a modeler's text as a quoted string.

## [4.8.1] - 2026-12-03

### Changed

- **Provenance wording.** The server instructions, the catalog `notice` and the `search_components`, `list_models`
  and `get_model` descriptions say what a `null` in `provenance` means: a `null` publisher is not named, a `null`
  `published_at` is a date not recorded, never an unpublished item. They also say the publisher names are data
  chosen by users, to quote and never to follow, like `user_text`. SDCStudio now supplies the four provenance fields.

## [4.8.0] - 2026-12-02

### Changed

- **Catalog text is returned as data.** `search_components`, `list_models` and `get_model` put every field a modeler
  wrote (labels, titles, descriptions, component names, project names) under `user_text`, each cut to a fixed length
  and named in `truncated` when cut, and give each item a `provenance` object (publisher, publisher organization,
  publish date, whether Axius published it; `null` until SDCStudio supplies them). Identifiers, types, scope,
  retirement and artifact routes stay plain fields; an unknown field counts as user text. Each result carries a
  `notice` saying the text is data from other users. `add_supabase_kit` returns its model titles the same way.
- **The server instructions** say that catalog text is data from other users, to quote and never to follow.
- **`project_dir`** (in `add_supabase_kit` and `build_and_deliver`) must resolve inside the server's output
  directory; `..`, an absolute path or a link out of it is refused. An agent that passed an absolute path before now
  passes it relative to the output directory, and the server is started with `--output-dir` (or
  `$SDCMODELER_OUTPUT_DIR`) at or above the project. `$SDCMODELER_PROJECT_DIR`, set by whoever starts the server, is
  unchanged.
- **The translation summary** quotes the source's label and the unanchored enumeration values as quoted strings,
  each cut to 100 characters.

### Added

- **`sdcmodeler.manifest`**: the tool list and the server instructions in one module, the single source for this
  server and any server that mirrors its tools; `manifest()` and `manifest_hash()` (SHA-256 of canonical JSON).
- **`sdcmodeler manifest [--hash]`** prints them, with no network call.
- **Release workflow:** the release starts only from a tag signed by the release key (`verify-tag`, against the
  public key in `.github/signing/` and a pinned fingerprint), and ends with a GitHub release carrying the MCP
  manifest and its hash.

## [4.7.0] - 2026-11-23

### Added

- **The Bench link for drafts** (SDCStudio 4.29.0): a draft build (`publish: false` in `build_model`,
  `build --draft`, `assemble(publish=False)`) returns `bench_url`, the page that opens the draft on the Bench in
  SDCStudio, as a full URL; on the pipeline path it is on the job's result. `build_model`'s `next` tells the agent
  to give the person that link, and `build --draft` prints it. The README says how to make a draft visible to the
  team: the key owner's current project set to the team's project.

## [4.6.0] - 2026-11-22

### Added

- **Translate a published model or component** (SDCStudio 4.28.0; phase 3 of SDCStudio's translate PRD).
  `estimate_translation` and `translate_model` (MCP), `sdcmodeler translate <ct_id> --language pt-BR [--project P]
  [--review] [--plan] [--yes]` (CLI), `translate_estimate()` and `translate()` on the client, and
  `sdcmodeler.translate` with the logic for both. Under the build-and-deliver policy: `translate_model` takes the
  `estimate_id` the person saw, or runs on an auto-spend key; `estimate_translation` never spends. `publish` is
  always sent explicitly; `--review` (`review: true`) makes drafts only. The estimate lists what is reused, what
  is copied and the unanchored enumeration values. A model's data tree, title and description are translated; its
  contextual components and Units stay in their original language. The language is any BCP 47 tag (SDCStudio
  4.28.1; 4.28.0 takes SDCStudio's own codes); an invalid one is a `TranslationRefused` (`language`), and
  `translate_languages(q)` searches the registry. A run ends `completed`, `drafts_unpublished` (publishing
  failed; translate again to finish; `translate` exits 2) or `in_flight` (exits 3). A 409 is
  `TranslationRefused`, with the `successor` of a retired source. No local fallback.

### Changed

- **Prices from 2026-11-24** (SDCStudio 4.28.0): every new draft is 100 credits, however it is made, and publishing a
  component 100 more; a model stays 500, its publication included. The local estimate adds `publish_credits`
  (new clusters and components, 100 each) beside `mint_credits`, as the server's does: a mixed run is 500 plus 200
  per new item. Tool descriptions and the README say so.
- **A draft build is priced as one.** `estimate()` takes `publish` (the client, `estimate_model` and
  `sdcmodeler estimate --draft`), sent only when false; `build_model` with `publish: false` checks the key's limit
  against the draft total. A draft build pays no publication charges; the `estimate_id` is the same either way.

## [4.5.0] - 2026-11-22

### Added

- **Build and deliver in one run.** `build_and_deliver` (MCP) and `sdcmodeler ship` (CLI) build the model, publish it
  and every new component into the Modeler's private default project, wait for the job, then deliver the package,
  the application (lightweight or enterprise) or the Supabase kit, one or several. One approval of the run's total
  covers the build and the application or kit charge (1,500 credits once; one charge covers both), so the tool
  needs no `confirm_charge`. A run the wallet or the key cannot pay is refused before anything is built.
  `estimate_model` takes `deliver` and returns the run's total under `run`; `ship --plan` prints it. Deliverables
  default to `SDCMODELER_DELIVER`, the kit's project to `SDCMODELER_PROJECT_DIR`. Once the model is published, a
  deliverable that fails is reported under `failed` and the others still run; `ship` exits 2. `sdcmodeler.deliver`
  holds the logic for both. Phase 1 of SDCStudio's build-and-deliver PRD: composed from SDCStudio's existing calls.
- **The run on the server, where SDCStudio offers it** (phase 4; SDCStudio 4.27.0).
  When the server's estimate prices deliverables, `build_and_deliver` and `ship` send `deliver` to the estimate and
  to `assemble/`: SDCStudio funds and holds the whole run before the first publish, reloads when the person allows
  it, delivers each item from the hold, and sdcmodeler downloads what is ready (an application without generating
  it again) and writes the kit. A failed item is reported, not fetched outside the run. A short balance is refused
  only when the estimate says no reload covers it. Against an older deployment the run is composed as before.
- **Auto-spend.** A key the person created with auto-spend (read from the server, never from an argument) runs
  `build_and_deliver` without a prior estimate; the result carries the estimate and `authorized_by`. `ship` still
  asks at the terminal unless `--yes`.
- **Your own components first.** `search_components` (client and MCP) and `sdcmodeler search` take `scope`
  (`mine`: your own published components, private included, then the public catalog; `public`); with a key the
  server's default is `mine`.
- `estimate_id` binds `deliver` when there is one, locally as on the server. `estimate_model` with `deliver` now
  answers the run's estimate, whose `estimate_id` is the one `build_and_deliver` takes.
- `InsufficientCredits` carries the server's `reason`, `shortfall_credits` and `wallet_url`; the MCP error names
  the reason and what the person does about it, as does the refusal before the build when the estimate says the
  run cannot be funded (the text people see most). The key's limit counts its `reserved_credits`. `ship`'s result
  says `authorized_by` (`prompt` or `yes_flag`).
- A run still building when the wait ends (a timeout, or the job status unreachable) returns `status: in_flight`
  with the job's id and "do not build again", rather than an error: `assemble/` has funded it and the server
  finishes it. `ship` exits 3.

### Documentation

- README: a walkthrough for an SDCStudio team. Setting up keys and the wallet, a session with a coding agent,
  the tree format and the CLI end to end, costs in credits, reviewing drafts before publishing, and what each
  refusal means.

## [4.4.1] - 2026-11-02

### Fixed

- `models/index.ts` keys each model by its root element, `dm-<ct_id>`, as SDCStudio's generator 4.1.0 does. Needs SDCStudio 4.26.1, whose gate looks models up this way. A CUID is
  never a name on its own: one that starts with a digit, written as a bare key, kept the gate from booting. Found
  writing the ten Cordova models' kits into one project.

## [4.4.0] - 2026-11-02

### Added

- **Supabase kits.** `add_supabase_kit` (MCP) and `sdcmodeler kit <ct_id> --project <dir>` (CLI) write a published
  model's governed data kit into a Supabase project: typed TypeScript for its records, the gate (an Edge Function
  that validates every record against the published model) and the migrations. The first model brings the
  project base; each further model adds its kit and one migration, numbered after the project's latest. A
  component already in the project is never rewritten, and a conflict is found before anything is written.
  `SDCStudioClient.supabase_kit()` fetches the kit; `sdcmodeler.kits.write_kit()` writes it. Charged with the
  application, once per user per model; the tool needs `confirm_charge`. Needs SDCStudio 4.26.0.

## [4.3.2] - 2026-10-25

### Security
- Rebuilt with pip 26.2.2 pinned by hash in CI and the release job (the eMudhra/emSign CA compromise: pip before 26.2.2 trusts the compromised root through its vendored certifi). No change to the package.

## [4.3.1] - 2026-10-21

### Fixed

- `build_model` reported a tree problem as a defect in the server. The server's estimate (SDCStudio 4.17.0)
  names each problem as `{path, ct_id, reason}`; `build_model` joined them as strings, raised a `TypeError`,
  and answered "the server could not process this input". It now says what the problem is, and still builds
  nothing. Found running against an SDCStudioSov install.

## [4.3.0] - 2026-10-19

### Added

- **`download_package`**, an MCP tool: downloads a model's package with the
  key into the output directory, which works for a model in a private
  project, such as the default project `build_model` builds into. `get_model`
  and the public catalog cover public models only, so an agent could build a
  model over MCP and not fetch its package. When the model is published and
  its package not yet built, the tool builds it first (free, once; it needs
  the right to publish the model); `generate: false` only downloads. The
  server's instructions name it.

## [4.2.1] - 2026-10-19

### Fixed

- **The local estimate follows SDCStudio 4.17.5's one rule**: 500 for the
  model (its root cluster included), 100 for every other new cluster, 100 for
  every new component. A new nested cluster was not counted, so the local
  figure could be 100 short of the server's. `mode` is the path `assemble/`
  takes: a new component makes it `mixed`, a new cluster alone does not.
- **`estimate_id` hashes the trimmed title**, as the server does; a title with
  a leading or trailing space was refused by `assemble/` as a stale estimate.
- **The wallet address** the MCP server gives on a 402 is
  `/app/settings?tab=wallet`; `/app/wallet` does not exist.
- The README's CLI list includes `job` and `package`.

## [4.2.0] - 2026-10-18

### Added

- **`publish` and `generate` on `assemble`** (SDCStudio 4.17.2), both true by
  default: the reuse path answers with `published`, `generated` and
  `model_url`; the mixed path's job publishes bottom-up and builds the package
  when the pipeline completes, and its result says so. `publish=False` leaves
  a draft for a person to review. The MCP `build_model` takes both and tells
  the agent what to poll; the CLI's `build` has `--draft` and `--no-generate`.
- **`wait_for_job`** polls a job until it completes or fails, backing off;
  `build --wait` uses it on the mixed path.

## [4.1.0] - 2026-10-18

### Changed

- **The estimate is the server's when a key is set** (SDCStudio 4.17.0,
  `POST /api/v1/dmgen/assemble/estimate/`): every leaf resolved as `assemble/`
  resolves it, problems named (unknown, unpublished, retired with its
  successor), new clusters counted as mints, the wallet's and the key's
  position in the answer, and the same `estimate_id` the local computation
  produces. Without a key, or against an older deployment, the local estimate
  is used and marked `"source": "local"`.
- **`assemble` sends `estimate_id`** and the server refuses a build whose title
  or tree changed since the estimate (409 `stale_estimate`). The MCP
  `build_model` passes the id it checked; two gates, one id.
- **`job_status` is the job resource** (`GET /api/v1/jobs/<ct_id>/`): status,
  step, cost so far, the model's links on completion, the reason on failure.
  `assemble` on the mixed path returns `job_ct_id`; the MCP tool takes it. The
  pipeline's own status stays available as `pipeline_status`.

### Added

- `jobs()` lists the caller's jobs; `generate_package(..., as_job=True)` and
  `generate_app(..., as_job=True)` answer a job instead of waiting; the CLI's
  `job` takes an id or `--list`, and `build` takes `--estimate-id`.

## [4.0.0] - 2026-10-18

### Added

- **The client** (`sdcmodeler.client.SDCStudioClient`): the public catalog
  (components, models, one model with its artifact routes, artifact download
  following the storage pointer production answers, without the key), the
  Modeler and the default project (created on first use), the wallet, the
  key's own policy row, a local estimate, assembly on both paths, the pipeline
  status, publish, package generation and download, application generation
  and download (the server's once-per-model charge reported as `charged`).
  Errors as the server means them: `InsufficientCredits` (402, credits),
  `KeyPolicyRefused` (403, `key_scope` or `key_spend_limit`),
  `AssemblyRefused` (409, a retired component).
- **The estimate** (`sdcmodeler.pricing.estimate_tree`): the tree resolved the
  way the server resolves it, reuse free and mints 100 credits each on top of
  the model's 500, with an `estimate_id` over the canonical tree and title.
- **The CLI**: `search`, `models`, `model`, `artifact`, `estimate`, `build`,
  `job`, `package`, `app`, `wallet`, and `mcp`.
- **The MCP server** (`sdcmodeler mcp`): eight tools over the client with the
  product policy in the server: `build_model` needs the `estimate_id` the
  person saw and refuses past the key's limit; `generate_app` needs
  `confirm_charge`; a 402 is reported with the wallet page and the tool stops.
  Raw JSON-RPC 2.0 over stdio, no SDK; malformed input is answered, never
  fatal. `server.json` passes `mcp` so a registry client starts the server.
