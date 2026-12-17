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
offsets. Each input returns `{events,nextPageToken,timeZone}` ordered by
start time. Use a nonempty `nextPageToken` with the same window to continue.
Pages contain up to 100 events; the default is five pages, maximum ten.
Limits: 512 KiB per response, 1 MiB per result and 2 MiB across results
using native value accounting. Keep workloads exceeding the host's 1,024
requests or 1,024 inputs on the native node.

Create requires a title, start and end. Use two `YYYY-MM-DD` dates with
an exclusive end and no zone, or RFC 3339 timestamps whose offsets match
the optional IANA zone at each boundary. Update takes the provider event
`id` (not `iCalUID`) and at least one change. Omit unchanged properties;
an empty location clears it. Supply both boundaries when changing time.
Writes return the projected event. Check calendar access and the event ID
on HTTP 403 or 404.

Automatic retry is disabled. After a lost response check Google Calendar
before resubmitting: the change may already have taken effect. Restore and
publish the saved native revision to roll back a migration. Keep both
packages and grants until pinned runs finish. Rollback cannot undo writes.

## Verify

With the debug server and fixture worker built in the core checkout
(`python3 crates/plugin-host/fixtures/mock_worker.py`), run:

```sh
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
sh build.sh
wormation-server plugin pack --manifest manifest.toml --provider-manifest provider.toml \
  --component plugin.wasm --output target/google-calendar.wormation-plugin
python3 -B parity.py --wormation ../../wormation --provider PATH_TO_GOOGLE_BUNDLE
```

The disposable worker routes token exchanges and Calendar traffic to
loopback. Use `--bundle PATH --export-smoke smoke.json` for a CI candidate.
For published assets add `--marketplace --migration` against a server
whose replacement catalog pins that build.

Releases use the [Wormation release action](https://github.com/wormation/plugin-release-action) on version tags matching the package manifest.
