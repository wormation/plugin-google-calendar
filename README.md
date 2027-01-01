# <img src="icons/calendar.svg" width="36" height="36" alt=""> Google Calendar for Wormation

`calendar.events` lists, creates, updates or deletes events on one fixed calendar.
Version 0.3.0 adds **Delete event**. Use Wormation 0.78.0 or later
on the server, workers and editor for the setup below. Activate protocol
0.3 under **Workers**. No separate Google provider is needed.

## Connect

1. Enable the Google Calendar API in Google Cloud. Create a web OAuth client
   and register the exact redirect URI shown by Wormation. If the OAuth app
   is in Testing, add the account as a test user. Google can expire the
   refresh token after seven days in this mode.
2. Verify Marketplace downloads against the SHA-256 digests on GitHub.
   Install and enable Calendar. Approve `accounts.google.com`, `oauth2.googleapis.com` and
   `www.googleapis.com` and **Google · Calendar** (`calendar`).
3. Create a credential from the node. Choose **Use OAuth app** for a Google
   client registered under **Admin settings → OAuth apps**, or enter the
   client ID and secret directly. Choose **Access** and authorize with Google:
   - **Read only** (default) lists events using `calendar.events.readonly`.
   - **Read and write** lists, creates, updates and deletes events using `calendar.events`.
     You can use this one credential for all four operations.
   - Both options also request `calendar.calendarlist.readonly` to find calendars.
4. Enable the optional `choices:calendarId` lookup for the
   calendar picker. Event operations work with manual IDs when it is off.
   If a development credential only has event access, select **Reconnect**
   to allow calendar discovery. The guest never receives tokens.
5. Import `smoke.json`, bind the account and run with one item. The flow
   lists one page on `primary` in a fixed window; an empty list is valid.
   To try it on a test calendar, select that calendar and clear both dates.

## Events

Search **Calendar** by display name. Each page contains up to 25 calendars;
search filters the current page. The picker shows your access role and saves
the full calendar ID. Reauthorize an existing event-only development account
before using the picker. Opening a draft or running a flow never lists calendars.

You can also enter `primary` or the full calendar ID from Google Calendar settings,
including the `@group.calendar.google.com` suffix for a group calendar. For List, leave
both window fields blank to see the next seven days from the start of the
request. All pages and input batches use the same 168-hour interval.
For a custom window, supply both RFC 3339 timestamps with UTC offsets.
List returns **one row per event** in start-time order across the requested
pages. For example, two events produce two output items:

```json
[{"id":"e1","summary":"Meeting"},{"id":"e2","summary":"Follow-up"}]
```

Use `{{ $json.id }}` or `{{ $json.summary }}` in the next node. An empty
calendar produces zero rows. Enable **Combine events into one item** to
return one object per input with `events`, `nextPageToken` and the first
reported calendar `timeZone`, even when `events` is empty. Pass a nonempty
`{{ $json.nextPageToken }}` with the same explicit window to continue in
another run. Use fixed dates from the first request if you need to resume
manually. A null token means the last page was reached.
Pages contain up to 100 events; the default is five pages, maximum ten.
Limits: 512 KiB per response, 1 MiB per result and 2 MiB across results
using native value accounting. Split workloads exceeding the host's 1,024
requests or 1,024 inputs into smaller batches.

Create requires a title, start and end. Use two `YYYY-MM-DD` dates with
an exclusive end and no zone, or RFC 3339 timestamps whose offsets match
the optional IANA zone at each boundary. Update takes the provider event
`id` (not `iCalUID`) and at least one change. Omit unchanged properties;
an empty location clears it. Supply both boundaries when changing time.
Create and Update each return one projected event per successful input.
Read its provider ID with `{{ $json.id }}`. Check calendar access and the
event ID on HTTP 403 or 404.

For example, to move an event, use **List events** with a narrow time
window. Filter the results to the one event you want and check the row
count. In **Update event**, select the same calendar, map **Provider event
ID** to `{{ $json.id }}` and set both new times. Each input row updates
one event. A recurring event's occurrences can share an `iCalUID` while
having different `id` values.

### Delete event

1. Use **List events** with a narrow window and leave **Combine events into
   one item** off. Filter the rows to the intended event and verify the row
   count before connecting Delete. You can also use the `id` returned by Create.
2. Select **Delete event**, a **Read and write** account and the same calendar.
   Enter the Google event `id` or map **Provider event ID** to `{{ $json.id }}`.
   For one recurring occurrence, use its own `id`. Using `recurringEventId`
   can delete the **whole series**. `iCalUID` is a different identifier.
3. Check **Confirm deletion**. This applies to **every incoming row**, including
   future runs. Changing the operation clears confirmation. Google may notify
   guests according to its default policy; the node leaves `sendUpdates` unset.

Each successful deletion returns one item, for example
`{"id":"abc123","deleted":true}`. HTTP 404 and 410 are failures, including
for repeated IDs. Earlier successful deletions remain in effect if a later
row fails.

Automatic retry is disabled. After a lost response check Google Calendar
before resubmitting: the change may already have taken effect.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Sign-in fails or returns HTTP 401 | Match the OAuth redirect URI exactly, enable Calendar API and reconnect the account. Grant both requested scopes. If access was revoked or expired, authorize again. |
| Calendar picker unavailable | Check the `choices:calendarId` approval and reconnect for calendar list access. Try the full calendar ID manually. |
| HTTP 403 or 404 | Check calendar sharing, the selected calendar and the event `id`. Writes need **Read and write** and an editable calendar. A saved read-only account stays read-only; create another account for writes. |
| HTTP 429 or a 403 quota message | Wait before retrying. Reduce the number of input rows or space out scheduled runs. Check Calendar API quotas in Google Cloud. |
| HTTP 5xx or a lost connection | Retry reads later. For a write, check the event in Calendar first to avoid creating a duplicate or overwriting another edit. |
| Missing events or a size error | Check the window and page limit. Use smaller windows for large pages, separate rows for large combined results, or fewer inputs per execution. |
| Invalid event times | Use an exclusive end date for all-day events. For timed events, include an offset on both timestamps and check daylight saving changes in the selected zone. |

## Upgrade to 0.3.0

Review the new `DELETE` permission for **Read and write** on
`/calendar/v3/calendars`. OAuth scopes, hosts and the calendar picker
are unchanged from 0.2.0. Approve and enable 0.3.0 separately. Bind a
credential for the new version in a draft. Existing operations retain their
0.2.0 outputs. Verify the read-only example before publishing the draft.

Keep the previous version enabled with its accounts and grants for pinned
flows and queued runs. To roll back, restore and republish the previous
revision. Restoring a revision cannot undo deletions or other writes.
Do not replay a run to roll back.

### Additional steps from 0.1.x

List now sends each event downstream separately. Check for downstream writes
before upgrading. Enable **Combine events into one item** to keep mappings
such as `{{ $json.events[0].id }}` and one item per input. Create and Update
still return a single event per successful input. The separate read and
edit types belong to Google provider 0.1.0. Keep it installed for the old
pins. Follow Connect above for fresh consent. Access stays fixed after
creation so a workflow cannot acquire write permissions through an edit.

## Verify

With the debug server and fixture worker built in the core checkout
(`python3 crates/plugin-host/fixtures/mock_worker.py --working-tree` for tracked
local changes), run:

```sh
export PATH="$PWD/../../wormation/target/debug:$PATH"
cargo fmt --check
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
sh build.sh
python3 check.py
wormation-server plugin pack --manifest manifest.toml \
  --component plugin.wasm --output target/google-calendar.wormation-plugin
python3 check.py --bundle target/google-calendar.wormation-plugin
python3 -B parity.py
```

Expect `wormation:node/node@0.3.0` as the component export. Use a fresh
output path for each pack. The disposable worker routes token exchanges
and Calendar requests to loopback. The fixture runs the fixed-window
smoke flow and checks saved drafts, item origins, both access levels, limits
and failure handling. Add `--previous PATH_TO_0.2.0` to `parity.py` to
verify a pinned read, reviewed upgrade and restore. For legacy 0.1.1
upgrade tests set `WORMATION_PREVIOUS_SERVER`
to a pre-retirement server binary to seed the disposable tenant.
Add `--previous PATH_TO_0.1.1 --legacy-provider PATH_TO_GOOGLE_0.1.0` to
verify the published pin, reviewed upgrade and rollback using reads only.

For a different build, use `python3 -B parity.py --bundle PATH --export-smoke
target/local-smoke.json` to verify it without replacing the shipped example.
Before tagging, download the `google-calendar-candidate` CI artifact. If its
pins changed, run `python3 -B parity.py --bundle PATH --export-smoke smoke.json`
against that artifact, then `python3 check.py --bundle PATH` and rerun CI.
The example must reference both the verified component and its credential.
Use `--marketplace` with `--bundle PATH` for published assets. These tests
simulate Google responses; live verification requires a dedicated test calendar.
