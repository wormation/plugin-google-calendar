# Google Calendar for Wormation

`calendar.events` lists, creates or updates events on one fixed calendar.
Use Wormation v0.32.0 or later with protocol 0.3 activated on all replicas.

## Connect

1. Enable the Google Calendar API in Google Cloud. Create a web OAuth client
   and register the exact redirect URI shown by Wormation.
2. Verify Marketplace downloads against the SHA-256 digests on GitHub.
   Install [Google credentials v0.1.0](https://github.com/wormation/credential-provider-google/releases/tag/v0.1.0)
   first. Approve `accounts.google.com`, `oauth2.googleapis.com` and
   `www.googleapis.com` and the credential types needed:
   - List: `calendar_read` (`https://www.googleapis.com/auth/calendar.events.readonly`).
   - Create and update: `calendar` (`https://www.googleapis.com/auth/calendar.events`).
3. Authorize each account separately. Install this consumer, grant the same
   hosts and selected types, then link each account to this version under
   **Manage capabilities → Reuse existing credentials**. The guest never
   receives tokens. Reauthorize the account if Google rejects consent.
4. Import `smoke.json`, bind the read account and run with one item. The flow
   lists one page on `primary` in a fixed window; an empty list is valid.

## Events

Use `primary` or a literal calendar ID. List takes an RFC 3339 window with
offsets. Each input returns **one item** combining the requested pages in
start-time order. For example:

```json
{"events":[{"id":"e1"},{"id":"e2"}],"nextPageToken":"continue+/=","timeZone":"Europe/Berlin"}
```

Read `{{ $json.events[0].id }}` for the first event. Check for an empty
`events` array before using an event ID: an empty calendar still sends one
item downstream, for example `{"events":[],"nextPageToken":null,"timeZone":null}`.
The first reported calendar time zone is retained. Pass a nonempty
`{{ $json.nextPageToken }}` as the next page token with the same window to
continue. A null token means the last page was reached.
Pages contain up to 100 events; the default is five pages, maximum ten.
Limits: 512 KiB per response, 1 MiB per result and 2 MiB across results
using native value accounting. Keep workloads exceeding the host's 1,024
requests or 1,024 inputs on the native node.

Create requires a title, start and end. Use two `YYYY-MM-DD` dates with
an exclusive end and no zone, or RFC 3339 timestamps whose offsets match
the optional IANA zone at each boundary. Update takes the provider event
`id` (not `iCalUID`) and at least one change. Omit unchanged properties;
an empty location clears it. Supply both boundaries when changing time.
Create and Update each return one projected event per successful input.
Read its provider ID with `{{ $json.id }}`. Check calendar access and the
event ID on HTTP 403 or 404.

Automatic retry is disabled. After a lost response check Google Calendar
before resubmitting: the change may already have taken effect.

## Upgrade from 0.1.0 to 0.1.1

This compatible rebuild uses Rust SDK `=0.3.0` with `guest-v3`. It keeps
protocol 0.3.0, Google credentials v0.1.0, the existing fields, output
shapes and item counts. Existing expressions need no changes.

Keep the previous version enabled with its accounts and grants for pinned
flows and queued runs. Approve and enable 0.1.1 separately, link the
appropriate read and edit accounts, then review the upgrade in a draft.
Run the read-only smoke flow, check the expressions above and review any
downstream writes before approving publication. To roll back, restore and
republish the previous revision (the native revision for a native migration).
Restoring a revision cannot undo writes. Do not replay a run to roll back.

## Verify

With the debug server and fixture worker built in the core checkout
(`python3 crates/plugin-host/fixtures/mock_worker.py`), run:

```sh
export PATH="$PWD/../../wormation/target/debug:$PATH"
cargo fmt --check
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
sh build.sh
wasm-tools component wit plugin.wasm
wormation-server plugin pack --manifest manifest.toml --provider-manifest provider.toml \
  --component plugin.wasm --output target/google-calendar.wormation-plugin
python3 -B parity.py --wormation ../../wormation --provider PATH_TO_GOOGLE_BUNDLE
```

Expect `wormation:node/node@0.3.0` as the component export. Use a fresh
output path for each pack. The disposable worker routes token exchanges
and Calendar requests to loopback. The fixture runs the fixed-window
smoke flow and checks saved drafts, item origins, native parity, limits
and failure handling. Add `--previous PATH_TO_CALENDAR_0.1.0_BUNDLE` to
verify the published pin, reviewed upgrade and rollback using reads only.

For a different build, use `--bundle PATH --export-smoke smoke.json` to
refresh the component pin after verification. Recheck the pin against the
CI candidate before release. Use `--marketplace` for published assets.
Reserve `--migration` for the version pinned in the native replacement
catalog (0.1.0).

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
