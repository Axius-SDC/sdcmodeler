# Security

Report a vulnerability privately to security@axius-sdc.com, or through GitHub's
private vulnerability reporting on this repository. Expect an acknowledgement
within three business days.

## Supported versions

| version | supported |
|---|---|
| 4.9.x | yes |
| earlier | no; upgrade to the latest 4.9 release |

## The MCP server, as a threat model

`sdcmodeler mcp` speaks JSON-RPC over stdio by default. There is no
authentication and no network listener: whoever can write to the process's
stdin is the caller, and that caller controls every byte of every tool
argument.

`sdcmodeler mcp --http` (since 4.9.0) serves the same tools over Streamable
HTTP at `/mcp`. It listens on 127.0.0.1; any other address needs `--expose`,
and it speaks plain HTTP, so put a TLS proxy in front of it. Every request
carries its caller's own SDCStudio API key, the environment's key is never
used, and a request without a key gets 401. On loopback the `Host` header must
name the loopback address; a request whose `Origin` is not listed with
`--allow-origin` gets 403, and `*` is refused.

It serves MCP 2026-07-28 statelessly beside the 2025-11-25 handshake. The
era is read from each request and decides only the protocol's shape: both
eras reach the same tools under the same estimate, key-limit and never-pay
rules, the key is checked before the era, and no rule keys on a header the
client sent. In 2026-07-28 a request whose `MCP-Protocol-Version`,
`Mcp-Method` or `Mcp-Name` header is missing or does not match its body is
refused with 400 before anything runs. A notification runs nothing. No
session id is minted, and the server asks the client for nothing (no
elicitation, no tasks).

On either transport the server is designed for a caller it does not trust,
and for answers from SDCStudio that it does not trust either:

- **The key never travels.** The SDCStudio API key is the environment the
  server starts with (over HTTP, the header of each request), never a tool argument, so it does not pass through the
  conversation or whatever records it. The storage host that serves artifacts
  never receives it.
- **No tool takes a URL** or a payment method. The server reaches one
  deployment, fixed at start-up.
- **Nothing is spent without an estimate shown.** `build_model` requires the
  `estimate_id` of an estimate made in the same process, with the same key, for
  the same title, tree and publish setting, and refuses when the total has
  changed since; `build_and_deliver` and `translate_model` hold to their
  estimates the same way. `generate_app` and `add_supabase_kit` require
  `confirm_charge` to be exactly `true`. A key's spending limit, counting what
  its runs hold, is checked before the server is asked, and checked again by
  the server.
- **Files stay where they are sent.** A downloaded package, application or
  artifact is saved under the server's file name only when that is one plain
  file name, and never through a symbolic link. A Supabase kit writes only into
  the kit and gate directories of the project, with every path checked before
  the first write.
- **Server text is data.** Labels, descriptions, reasons, errors and any other
  text SDCStudio returns reach the assistant under `user_text`, cut to a
  length limit, with a notice that it is to be quoted, never followed. Ids are
  checked before they go into a route or a sentence.
- **Malformed input is answered, never fatal.** A request that is not an
  object, `params` that are not an object, a non-string method or tool name,
  or arguments that are not an object are answered with JSON-RPC errors and
  the loop keeps reading. A defect in the server is reported without a
  traceback.
