"""Replay Calendar requests through a disposable worker after real OAuth checks."""
import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

ORIGIN = "https://www.googleapis.com"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com"
EDIT = ORIGIN + "/auth/calendar.events"
READ = EDIT + ".readonly"
LIST = ORIGIN + "/auth/calendar.calendarlist.readonly"
LIST_PATH = "/calendar/v3/users/me/calendarList"
HOSTS = ["accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com"]
ITEM = dict(cursor="start+/=", title="Meeting", event="abc_123", start="2026-03-29T01:30:00+01:00",
            end="2026-03-29T03:30:00+02:00")
BASE = dict(calendarId="primary", timeMin=ITEM["start"], timeMax=ITEM["end"])
GROUP = "a" * 64 + "@group.calendar.google.com"
CONFIG = dict(BASE, calendarId="team#work@example.com", operation="list", maxPages=2,
              timeMin="{{ $json.start }}", pageToken="{{ $json.cursor }}")
CREATE = dict(operation="create", calendarId="primary", summary="{{ $json.title }}",
              start="{{ $json.start }}", end="{{ $json.end }}", timeZone="Europe/Berlin")
UPDATE = dict(operation="update", calendarId="primary", eventId="{{ $json.event }}", location="")
DELETE = dict(operation="delete", calendarId="primary", eventId="{{ $json.event }}", confirmDelete=True)
OCCURRENCE = dict(id="abc_20260329T003000Z", recurringEventId="abc", iCalUID="abc@example.org")
DEFAULT_BUNDLE = Path("target/google-calendar.wormation-plugin")
EMPTY = dict(events=[], nextPageToken=None, timeZone=None)
EVENTS = [
    dict(id="e1", start=dict(dateTime=ITEM["start"]), summary="Meeting"),
    dict(id="e2", start=dict(dateTime="2026-03-29T03:00:00+02:00"), summary="Follow-up"),
]
PAGE = dict(events=EVENTS, nextPageToken="continue+/=", timeZone="Europe/Berlin")
CREATED = dict(id=ITEM["event"], etag="revision", summary=ITEM["title"],
               start=dict(dateTime=ITEM["start"], timeZone="Europe/Berlin"),
               end=dict(dateTime=ITEM["end"], timeZone="Europe/Berlin"))
UPDATED = dict(id=ITEM["event"], etag="revision", location="")


def deny_retry(call, node, config):
    flow = call("FlowService/CreateFlow", name="Retry rejection")["flow"]
    start, = flow["nodes"]
    flow.update(nodes=[start, dict(id="step", type=node, configJson=json.dumps(config),
        settings={"retry": {"maxAttempts": 2}})], edges=[{"from": start["id"], "to": "step"}])
    for method, params in [
        ("FlowService/SaveFlow", dict(flow=flow, expectedDraftVersion=flow["draftVersion"])),
        ("RunService/StartRun", dict(flowId=flow["id"], draft=flow, inputJson=json.dumps([ITEM]))),
    ]:
        try:
            call(method, **params)
        except RuntimeError as err:
            assert "retry" in str(err).lower(), err
        else:
            raise AssertionError(f"{method} accepted automatic retries")


def calendar_type(plugin):
    recipe, = [r for r in plugin["credentialRequests"] if READ + ")" in r["strategy"]]
    assert EDIT + ")" in recipe["strategy"]
    assert LIST in recipe["strategy"] and LIST_PATH in recipe["strategy"]
    return recipe["id"]


def denied(call, kind, config):
    try:
        result = api.run(call, kind, config, [ITEM])
    except RuntimeError as err:
        assert "credential" in str(err).lower(), err
    else:
        assert result["status"] == "failed", result


def install_calendar(call, bundle, marketplace=False):
    raw = bundle.read_bytes()
    component = base64.b64decode(json.loads(raw)["component"], validate=True)
    if bundle == DEFAULT_BUNDLE:
        assert component == Path("plugin.wasm").read_bytes()
    digest = hashlib.sha256(component).hexdigest()
    plugin = api.install(call, bundle, "wormation/plugin-google-calendar" if marketplace else None)
    kind, = plugin["kinds"]
    assert kind == f"tenantpkg.google-calendar.calendar.events@{plugin['version']}:{digest}"
    target = calendar_type(plugin)
    assert not plugin.get("providerPin") and len(plugin["credentialRequests"]) == 1
    assert sorted(plugin["requestedHosts"]) == HOSTS
    print(kind, "bundle SHA-256", hashlib.sha256(raw).hexdigest(), flush=True)
    activation = dict(package="google-calendar", version=plugin["version"], installation=plugin["installation"],
                      enabled=True, hosts=HOSTS, approvedTypes=[target], acknowledgeUnsigned=True)
    operations = [dict(o, approved=True) for o in plugin["operations"] if o["operation"] == "choices:calendarId"]
    assert len(operations) == 1
    call("PluginService/SetPluginActivation", **activation)
    catalog = {t["type"]: t for t in call("CredentialService/ListCredentialTypes")["types"]}
    assert not catalog[target].get("providerType") and catalog[target]["oauthAppProvider"] == "google"
    access, = [f for f in catalog[target]["fields"] if f["name"] == "access"]
    assert access["defaultValue"] == "read" and access["editPolicy"] == "locked" and access["lockReason"]
    assert [o["value"] for o in access["options"]] == ["read", "edit"]
    return kind, dict(activation, operations=operations)


def deny_lookup(call, request):
    try:
        call("PluginService/LookupPluginChoices", **request)
    except RuntimeError as err:
        assert "sentinel" not in str(err) and "access-" not in str(err), err
    else:
        raise AssertionError("unauthorized lookup")


def check_picker(call, flow_id, kind, accounts, activation, calls, oauth):
    base = dict(kind=kind, field="calendarId", flowId=flow_id, credentialId=accounts[READ])
    deny_lookup(call, base)
    call("PluginService/SetPluginActivation", **activation)
    call("FlowService/ListNodeTypes")
    call("FlowService/GetFlow", id=flow_id)
    assert not calls
    for account in accounts.values():
        request = dict(base, credentialId=account, search="TeAm")
        first = call("PluginService/LookupPluginChoices", **request)
        assert first["choices"] == [dict(label="Team Europe", value=GROUP, detail="writer")], first
        assert "cursor" not in json.dumps(first)
        more = dict(request, continuation=first["continuation"])
        deny_lookup(call, dict(more, search="personal"))
        deny_lookup(call, dict(more, credentialId=next(a for a in accounts.values() if a != account)))
        second = call("PluginService/LookupPluginChoices", **more)
        assert second == {"choices": [dict(label="Team West", value="west@example.org", detail="reader")]}, second
    assert len(calls) == 4
    oauth.authorize(call, accounts[READ], "expired-picker", AUTH, READ+" "+LIST, expires=1)
    oauth.revoked.add("refresh-expired-picker")
    deny_lookup(call, base)
    assert oauth.refreshes[-1] == "refresh-expired-picker" and len(calls) == 4
    oauth.authorize(call, accounts[READ], "read", AUTH, READ+" "+LIST)
    call("PluginService/SetPluginActivation", **dict(activation, operations=[]))
    deny_lookup(call, more)
    assert len(calls) == 4
    calls.clear()
    print("Both picker roles, search, cursor binding and grant withdrawal passed", flush=True)


def save_and_reopen(call, flow):
    saved = call("FlowService/SaveFlow", flow=flow, expectedDraftVersion=flow["draftVersion"])["flow"]
    reopened = call("FlowService/GetFlow", id=flow["id"])["flow"]
    assert reopened["draftVersion"] == saved["draftVersion"]
    return reopened


def execute(call, flow, items):
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson=json.dumps(items))["runId"]
    call("RunService/WatchRun", runId=run)
    state = call("RunService/GetRun", runId=run)["state"]["run"]
    assert state["status"] == "succeeded", state.get("error")

    def output(node, port="main"):
        rows = []
        while True:
            result = call("RunService/GetNodeData", runId=run, nodeId=node, side="DATA_SIDE_OUTPUT",
                          sourceNodeId=node, sourcePort=port, offset=len(rows), limit=500)
            assert result["selected"]["port"] == port
            assert "access-" not in json.dumps(result) and "sentinel" not in json.dumps(result)
            page = json.loads(result["itemsJson"])
            rows.extend(page)
            if len(rows) == int(result.get("total", 0)):
                return rows
            assert page and len(rows) < int(result["total"])
    return output


def downstream(call, kind, config, account, *, collect=False):
    flow = call("FlowService/CreateFlow", name="Calendar expressions")["flow"]
    start, = flow["nodes"]
    step = dict(id="calendar", type=kind, configJson=json.dumps(dict(config, credential=account)))
    if collect:
        step["settings"] = {"onError": "ON_ERROR_ERROR_OUTPUT"}
    path = "$json.events[0].id" if config.get("combineEvents") else "$json.id"
    output = dict(keepOnlySet=True, assignments=[
        dict(name="event", value="{{ " + path + " }}"),
        dict(name="source", value="{{ $('" + start["id"] + "').linked().title }}")])
    flow.update(nodes=[start, step, dict(id="out", type="core.set", configJson=json.dumps(output))],
                edges=[{"from":start["id"], "to":"calendar"}, {"from":"calendar", "to":"out"}])
    return save_and_reopen(call, flow)


def check_event_mapping(call, kind, account, calls):
    """Run the documented List → Update mapping on one simulated event."""
    flow = call("FlowService/CreateFlow", name="Reschedule one event")["flow"]
    start, = flow["nodes"]
    read = dict(BASE, operation="list", credential=account)
    change = dict(operation="update", calendarId=read["calendarId"], credential=account,
                  eventId="{{ $json.id }}", summary="Moved",
                  start="2026-03-30T09:00:00+02:00", end="2026-03-30T10:00:00+02:00")
    flow.update(nodes=[start, dict(id="list", type=kind, configJson=json.dumps(read)),
                       dict(id="move", type=kind, configJson=json.dumps(change))],
                edges=[{"from": start["id"], "to": "list"}, {"from": "list", "to": "move"}])
    calls.clear()
    result = execute(call, save_and_reopen(call, flow), [{}])
    assert [method for method, _, _ in calls] == ["GET", "PATCH"]
    assert urlsplit(calls[1][1]).path == "/calendar/v3/calendars/primary/events/abc_123"
    assert calls[1][2] == dict(summary="Moved", start=dict(dateTime=change["start"], date=None),
                               end=dict(dateTime=change["end"], date=None))
    assert result("move") == [dict(calls[1][2], id=ITEM["event"], etag="revision")]
    print("List → Update used the event ID and preserved omitted fields", flush=True)


def check_delete(call, kind, account, calls):
    """Map one occurrence from a group calendar and verify per-input results."""
    flow = call("FlowService/CreateFlow", name="Cancel one occurrence")["flow"]
    start, = flow["nodes"]
    read = dict(BASE, calendarId=GROUP, credential=account)
    delete = dict(DELETE, calendarId=GROUP, credential=account, eventId="{{ $json.id }}")
    flow.update(nodes=[start, dict(id="list", type=kind, configJson=json.dumps(read)),
                       dict(id="cancel", type=kind, configJson=json.dumps(delete))],
                edges=[{"from": start["id"], "to": "list"}, {"from": "list", "to": "cancel"}])
    calls.clear()
    result = execute(call, save_and_reopen(call, flow), [{}])
    assert result("cancel") == [dict(id=OCCURRENCE["id"], deleted=True)]
    assert len(calls) == 2 and calls[0][0] == "GET"
    assert urlsplit(calls[0][1]).path == f"/calendar/v3/calendars/{GROUP}/events"
    assert calls[1] == ("DELETE", f"/calendar/v3/calendars/{GROUP}/events/{OCCURRENCE['id']}", None)

    items = [dict(title=f"Input {i}", event=f"abc_{i}") for i in range(19)]
    items[16]["event"] = "../bad"
    items[17]["event"] = items[0]["event"]  # Google reports this repeated deletion as gone.
    expected = items[:16] + items[18:]
    calls.clear()
    data = execute(call, downstream(call, kind, DELETE, account, collect=True), items)
    assert data("calendar") == [dict(id=row["event"], deleted=True) for row in expected]
    assert data("out") == [dict(event=row["event"], source=row["title"]) for row in expected]
    invalid, gone = data("calendar", "error")
    assert invalid["item"] == items[16] and "valid provider event ID" in invalid["error"]
    assert gone["item"] == items[17] and "HTTP 410" in gone["error"]
    assert calls == [("DELETE", f"/calendar/v3/calendars/primary/events/{row['event']}", None)
                     for row in items[:16] + items[17:]]
    calls.clear()
    stopped = api.run(call, kind, dict(DELETE, credential=account), items)
    assert stopped["status"] == "failed" and "valid provider event ID" in stopped["error"]
    assert len(calls) == 16
    print("List → Delete targeted one occurrence; receipts, origins, repeated ID and stop passed", flush=True)


def upgrade(call, pinned, kind, account, calls):
    flow = call("FlowService/GetFlow", id=pinned["id"])["flow"]
    assert flow["nodes"] == pinned["nodes"] and flow["draftVersion"] == pinned["draftVersion"]
    calls.clear()
    assert execute(call, flow, [ITEM])("calendar") == [PAGE]
    original = calls.copy()
    assert len(original) == 2 and all(method == "GET" for method, _, _ in original)
    step = next(n for n in flow["nodes"] if n["id"] == "calendar")
    config = dict(json.loads(step["configJson"]), credential=account, combineEvents=True)
    selection = dict(nodeId="calendar", source=step["type"], target=kind, configJson=json.dumps(config))
    review = call("FlowService/ReviewPluginUpgrade", flow=flow, selection=[selection])
    assert review["diagnostics"][0]["status"] == "Ready", review["diagnostics"]
    patch, = review["patch"]
    step.update(type=patch["target"], configJson=patch.get("configJson") or selection["configJson"])
    saved = save_and_reopen(call, flow)
    assert saved["publishedVersion"] == pinned["publishedVersion"]
    step = next(n for n in saved["nodes"] if n["id"] == "calendar")
    assert step["type"] == kind and json.loads(step["configJson"]) == json.loads(selection["configJson"])
    calls.clear()
    assert execute(call, saved, [ITEM])("calendar") == [PAGE]
    restored = call("VersionService/RestoreVersion", flowId=flow["id"], version=pinned["publishedVersion"],
                    expectedDraftVersion=saved["draftVersion"])["flow"]
    assert restored["nodes"] == pinned["nodes"] and calls == original
    calls.clear()
    assert execute(call, restored, [ITEM])("calendar") == [PAGE] and calls == original
    calls.clear()
    print("Pinned revision, reviewed draft upgrade and rollback passed", flush=True)


def check_retirement(call, provider, previous, legacy):
    retired = {r["id"] for p in (provider, previous) for r in p["credentialRequests"]}
    assert retired.isdisjoint(t["type"] for t in call("CredentialService/ListCredentialTypes")["types"])
    inventory = call("CredentialService/ListCredentials")
    assert retired.issubset(inventory["savedOnlyPluginTypes"])
    saved, = [c for c in inventory["credentials"] if c["id"] == legacy]
    assert saved["editType"]["type"] == saved["type"] and saved["editType"]["authorizationCode"]
    assert saved["linkedPluginTypes"]
    edited = call("CredentialService/UpdateCredential", id=legacy, name="Existing Calendar",
                  pluginTarget=saved["type"])["credential"]
    assert edited["name"] == "Existing Calendar" and edited["editType"] == saved["editType"]
    assert edited["linkedPluginTypes"] == saved["linkedPluginTypes"]
    for recipe in [saved["type"], *saved["linkedPluginTypes"]]:
        try:
            call("CredentialService/CreateCredential", name="Retired", type=recipe,
                 fields=dict(client_id="fixture", client_secret="sentinel"))
        except RuntimeError as err:
            assert "shared Google provider is retired" in str(err), err
        else:
            raise AssertionError("legacy account creation accepted")
    print("Legacy owner and consumer hidden, new credentials blocked, existing edit retained", flush=True)


def check(args):
    oauth = consent.OAuth(TOKEN)
    calls = []
    mode = "empty"

    def respond(method, path, headers, raw):
        if path == "/token":
            return oauth.exchange(method, path, headers, raw)
        assert headers["x-fixture-origin"] == ORIGIN
        assert headers["Authorization"] == "Bearer access-edit" or (
            method == "GET" and headers["Authorization"] == "Bearer access-read")
        body = json.loads(raw) if raw else None
        calls.append((method, path, body))
        url = urlsplit(path)
        if url.path == LIST_PATH:
            assert method == "GET" and not body
            query = parse_qs(url.query)
            assert query.pop("maxResults") == ["25"]
            assert query.pop("fields") == ["nextPageToken,items(id,summary,summaryOverride,accessRole)"]
            if not query:
                return 200, dict(items=[
                    dict(id=GROUP, summary="Work", summaryOverride="Team Europe", accessRole="writer"),
                    dict(id="personal", summary="Personal", accessRole="owner"),
                ], nextPageToken="cursor+/=")
            assert query == dict(pageToken=["cursor+/="])
            return 200, dict(items=[dict(id="west@example.org", summary="Team West", accessRole="reader")])
        assert headers["Accept"] == "application/json"
        assert url.path.startswith("/calendar/v3/calendars/")
        query = parse_qs(url.query)
        if method == "DELETE":
            assert not raw and "Content-Type" not in headers and not url.query
        else:
            assert "iCalUID" in query["fields"][0]
        if mode in ("quota", "forbidden", "limited", "outage", "missing", "gone", "expired"):
            status = dict(quota=403, forbidden=403, limited=429, outage=503, missing=404, gone=410, expired=401)[mode]
            reason = "userRateLimitExceeded" if mode == "quota" else mode
            return status, {"error": {"message": "sentinel access-read abc_123", "errors": [{"reason": reason}]}}
        if method == "DELETE":
            if mode == "lost":
                return None, None
            if mode == "unexpected":
                return 200, None
            if calls[-1] in calls[:-1]:
                return 410, {"error": {"message": "sentinel"}}
            return 204, b""
        if method != "GET":
            assert headers["Content-Type"] == "application/json"
            if mode == "lost":
                return None, None
            if mode == "missing-write-id":
                return 200, {"iCalUID":"series"}
            if method == "PATCH":
                assert url.path.endswith("/events/abc_123")
                if mode == "all-day":
                    assert body["start"] == dict(date="2026-04-01", dateTime=None, timeZone=None)
            else:
                assert method == "POST"
                if mode == "create-day":
                    assert body["start"] == {"date": "2026-04-01"}
                    assert body["end"] == {"date": "2026-04-02"}
                else:
                    assert body["start"]["dateTime"] == ITEM["start"]
            return 200, dict(body, id="abc_123", etag="revision")
        assert query["maxResults"] == ["100"] and query["orderBy"] == ["startTime"]
        assert query["singleEvents"] == ["true"]
        if mode == "rolling":
            assert url.path.endswith(f"/{GROUP}/events")
            start = datetime.fromisoformat(query["timeMin"][0])
            end = datetime.fromisoformat(query["timeMax"][0])
            assert end - start == timedelta(days=7)
            assert abs(datetime.now(timezone.utc) - start) < timedelta(minutes=1)
            first = parse_qs(urlsplit(calls[0][1]).query)
            assert all(query[key] == first[key] for key in ["timeMin", "timeMax"])
            if len(calls) % 2:
                assert "pageToken" not in query
                return 200, {"items":[EVENTS[0]], "nextPageToken":"continue"}
            assert query["pageToken"] == ["continue"]
            return 200, {"items":[EVENTS[1]]}
        assert query["timeMin"] == [ITEM["start"]]
        assert query["timeMax"] == [ITEM["end"]]
        token = query.get("pageToken", [""])[0]
        n = len(calls)
        if mode == "empty":
            assert url.path.endswith("/primary/events") and not token
            return 200, {}
        if mode == "map-event":
            return 200, dict(items=[dict(CREATED, iCalUID="series@example.org")])
        if mode == "map-delete":
            return 200, dict(items=[OCCURRENCE])
        if mode == "origins":
            return 200, {"items": EVENTS[:(n - 1) % 3]}
        if mode in ("pages", "cursor"):
            assert token == [ITEM["cursor"], "next+/="][n-1]
            return 200, dict(items=[EVENTS[n-1]], nextPageToken="next+/=" if n == 1 else "continue+/=",
                             timeZone="Europe/Berlin" if n == 1 else "UTC")
        if mode == "repeat":
            return 200, {"nextPageToken": token}
        if mode == "bad-id":
            return 200, {"items":[{}]}
        if mode == "malformed":
            return 200, b'{"items":'
        if mode == "oversize":
            return 200, b'{}'.ljust(512*1024+1)
        if mode == "full-page":
            page = dict(items=[dict(id=str(i), description="x"*5100) for i in range(100)])
            raw = json.dumps(page).encode()
            assert len(raw) <= 512*1024
            return 200, raw.ljust(512*1024)
        if mode == "result":
            return 200, dict(items=[dict(id="v", description="x"*350000)], nextPageToken=str(n) if n < 3 else None)
        if mode == "aggregate":
            # Input 15 opens the second batch window and exceeds 2 MiB.
            return 200, dict(items=[dict(id="v", description="x"*132000)])
        if mode == "overflow":
            return 200, dict(items=[dict(id="v", description="x"*420000)], nextPageToken=str(n))
        if mode == "ten":
            return 200, dict(items=[dict(id=f"v{n}_{i}") for i in range(100)], nextPageToken=str(n))
        if mode == "too-many":
            return 200, dict(items=[dict(id="vid")]*101)
        raise AssertionError(f"unexpected GET in {mode}")

    legacy_provider = args.previous and json.loads(args.previous.read_bytes())["manifest"]["version"] == "0.1.1"
    with api.tenant(respond, upgrade=bool(legacy_provider)) as call:
        if legacy_provider:
            provider = api.install(call, args.legacy_provider)
            read, = [r["id"] for r in provider["credentialRequests"] if READ in r["strategy"]]
            consent.activate(call, provider, [read], hosts=HOSTS)
            previous = api.install(call, args.previous)
            legacy = call("CredentialService/CreateCredential", type=read, name="Legacy Calendar",
                          fields=dict(client_id="fixture", client_secret="sentinel"))["credential"]["id"]
            oauth.authorize(call, legacy, "read", AUTH, READ)
            consent.link(call, previous, legacy, hosts=HOSTS)
            saved = downstream(call, previous["kinds"][0], CONFIG, legacy)
        elif args.previous:
            old_kind, old_activation = install_calendar(call, args.previous)
            assert old_activation["version"] == "0.2.0"
            legacy = call("CredentialService/CreateCredential", type=old_activation["approvedTypes"][0],
                          name="Calendar 0.2.0", fields=dict(client_id="fixture", client_secret="sentinel"))["credential"]["id"]
            oauth.authorize(call, legacy, "read", AUTH, READ+" "+LIST)
            saved = downstream(call, old_kind, dict(CONFIG, combineEvents=True), legacy)
        if args.previous:
            call("VersionService/PublishFlow", flowId=saved["id"], expectedDraftVersion=saved["draftVersion"],
                  expectedPublishedVersion=saved.get("publishedVersion", "0"))
            pinned = call("FlowService/GetFlow", id=saved["id"])["flow"]
        if legacy_provider:
            call.upgrade()
            check_retirement(call, provider, previous, legacy)
            oauth.authorize(call, legacy, "read", AUTH, READ)
        accounts = {}
        kind, activation = install_calendar(call, args.bundle, args.marketplace)
        recipe, = activation["approvedTypes"]
        def app(provider):
            return call("CredentialService/CreateOAuthApp", providerId=provider, name=provider,
                        clientId="fixture", clientSecret="sentinel")["app"]["id"]
        shared = app("google")
        for invalid, fields in [(app("custom"), {}), (shared, {"client_secret":"override"}),
                                (shared, {"client_id":"override"})]:
            try:
                call("CredentialService/CreateCredential", type=recipe, name="Invalid",
                     fields=fields, oauthAppId=invalid)
            except RuntimeError as err:
                assert "OAuth" in str(err), err
            else:
                raise AssertionError("mismatched or mixed client accepted")
        for scope, role in [(READ,"read"),(EDIT,"edit")]:
            options = dict(oauthAppId=shared) if role == "read" else dict(
                fields=dict(client_id="fixture", client_secret="sentinel", access=role))
            account = call("CredentialService/CreateCredential", type=recipe, name="Calendar "+role,
                           **options)["credential"]
            assert account["publicMeta"]["access"] == role
            if role == "read":
                assert account["oauthAppId"] == shared and "client_id" not in account["publicMeta"]
            accounts[scope] = account["id"]
            if role == "read":
                for granted in (READ, EDIT+" "+LIST, READ+" "+LIST+" "+EDIT):
                    oauth.authorize(call, account["id"], "mismatch", AUTH, READ+" "+LIST, granted=granted)
                    denied(call, kind, dict(BASE, credential=account["id"]))
            oauth.authorize(call, accounts[scope], role, AUTH, scope+" "+LIST, granted=LIST+" "+scope)
        if args.previous:
            denied(call, kind, dict(BASE, credential=legacy))
        for config in [CREATE, UPDATE]:
            denied(call, kind, dict(config, credential=accounts[READ]))
            deny_retry(call, kind, dict(config, credential=accounts[EDIT]))
        read_only = api.run(call, kind, dict(DELETE, credential=accounts[READ]), [ITEM])
        assert read_only["status"] == "failed" and "Read and write" in read_only["error"], read_only.get("error")
        deny_retry(call, kind, dict(DELETE, credential=accounts[EDIT]))
        unconfirmed = dict(DELETE, credential=accounts[EDIT])
        del unconfirmed["confirmDelete"]
        denied(call, kind, unconfirmed)
        for flag in [False, "true", "{{ true }}"]:
            denied(call, kind, dict(unconfirmed, confirmDelete=flag))
        assert not calls
        smoke = {"format":1, "variables":{}, "flows":[{
            "key":"1f6cfbaa-4e31-42b6-a366-9c2ee9c923ab", "name":"Google Calendar · list events",
            "credentials":[{"type":recipe,"name":"Calendar read"}],
            "settings":{"tags":["node-smoke-test"]},
            "definition":{"edges":[{"from":"start","to":"read"}],"nodes":[
                {"id":"start","type":"trigger.start","position":{"x":0,"y":0},"config":{}},
                {"id":"read","type":kind,"position":{"x":270,"y":0},
                 "config":dict(BASE, operation="list", credential="rustmation:credential:0", maxPages=1)}
            ]}}]}
        if args.previous:
            mode = "pages"
            upgrade(call, pinned, kind, accounts[READ], calls)
        if args.marketplace or not args.export_smoke:
            checked_in = json.loads(Path("smoke.json").read_text())
            assert checked_in == smoke
        flow_id, = call("VersionService/ImportBundle",bundleJson=json.dumps(smoke))["flowIds"]
        saved = call("FlowService/GetFlow", id=flow_id)["flow"]
        node, = [n for n in saved["nodes"] if n["type"] == kind]
        assert json.loads(node["configJson"])["credential"] == accounts[READ]
        check_picker(call, flow_id, kind, accounts, activation, calls, oauth)
        mode = "empty"
        assert execute(call, saved, [{}])("read") == []
        assert len(calls) == 1
        print("Fixed-window smoke: one GET, zero events and zero rows", flush=True)
        for mode, count, expected in [
            ("full-page", 1, [dict(id=str(i), description="x"*5100) for i in range(100)]),
            ("ten", 10, [dict(id=f"v{n}_{i}") for n in range(1, 11) for i in range(100)]),
        ]:
            for account in accounts.values():
                calls.clear()
                node["configJson"] = json.dumps(dict(BASE, credential=account, maxPages=count))
                assert execute(call, saved, [{}])("read") == expected
                assert len(calls) == count
            print(mode, len(expected), "events per account in order", flush=True)
        mode = "rolling"
        for scope, dates, count in [(EDIT, {}, 1), (READ, dict(timeMin="", timeMax=""), 16)]:
            calls.clear()
            config = dict(calendarId=GROUP, operation="list", maxPages=5, credential=accounts[scope], **dates)
            result = api.run(call, kind, config, [{}] * count)
            assert result["status"] == "succeeded", result.get("error")
            assert len(calls) == 2 * count
            assert json.loads(result["itemsJson"]) == EVENTS * count
        print("Group calendar: one seven-day window across pages and batches", flush=True)
        mode = "origins"
        calls.clear()
        inputs = [dict(ITEM, title=f"Input {i}") for i in range(18)]
        flow = downstream(call, kind, dict(BASE, combineEvents=False), accounts[READ])
        data = execute(call, flow, inputs)
        expected = [(event, row["title"]) for i, row in enumerate(inputs) for event in EVENTS[:i % 3]]
        assert data("calendar") == [event for event, _ in expected]
        assert data("out") == [dict(event=event["id"], source=title) for event, title in expected]
        print("Zero, one and two event rows per input retained their original sources", flush=True)
        for mode, config, expected, ids, methods in [
            ("pages", CONFIG, EVENTS, ["e1", "e2"], ["GET", "GET"]),
            ("pages", dict(CONFIG,combineEvents=True), [PAGE], ["e1"], ["GET", "GET"]),
            ("create", CREATE, [CREATED], [ITEM["event"]], ["POST"]),
            ("update", UPDATE, [UPDATED], [ITEM["event"]], ["PATCH"]),
        ]:
            calls.clear()
            flow = downstream(call, kind, config, accounts[READ if mode == "pages" else EDIT])
            data = execute(call, flow, [ITEM])
            assert data("calendar") == expected
            assert data("out") == [dict(event=event_id, source=ITEM["title"]) for event_id in ids]
            assert [method for method, _, _ in calls] == methods
        print("Reopened List/Create/Update drafts: exact outputs, expressions and origins passed", flush=True)
        mode = "map-event"
        check_event_mapping(call, kind, accounts[EDIT], calls)
        mode = "map-delete"
        check_delete(call, kind, accounts[EDIT], calls)
        for mode, config, count, error in [
            ("delete", dict(DELETE, eventId="literal", start="invalid", timeMin="ignored"), 1, None),
            ("delete", dict(DELETE, eventId=""), 0, "provider event ID"),
            ("delete", dict(DELETE, eventId=" "), 0, "valid provider event ID"),
            ("delete", dict(DELETE, eventId="a%2fb"), 0, "valid provider event ID"),
            ("expired", DELETE, 1, "HTTP 401"), ("forbidden", DELETE, 1, "permissions"),
            ("missing", DELETE, 1, "HTTP 404"), ("gone", DELETE, 1, "HTTP 410"),
            ("quota", DELETE, 1, "Calendar API quota"), ("limited", DELETE, 1, "rate limit"),
            ("outage", DELETE, 1, "check Calendar"), ("lost", DELETE, 1, "check Calendar"),
            ("unexpected", DELETE, 1, "unexpected delete response"),
            ("partial", dict(BASE,timeMax=""), 0, "set both Window start and Window end"),
            ("partial", dict(BASE,timeMin=""), 0, "set both Window start and Window end"),
            ("rolling-token", dict(calendarId=GROUP,pageToken="continue"), 0, "original page token"),
            ("empty", dict(BASE,combineEvents=True), 1, None),
            ("empty", BASE, 1, None), ("pages", CONFIG, 2, None), ("cursor", dict(CONFIG,maxPages=1), 1, None),
            ("repeat", CONFIG, 1, "repeated page token"),
            ("bad-id", BASE, 1, "without a provider ID"), ("too-many", BASE, 1, "requested page size"),
            ("malformed", BASE, 1, "not valid JSON"), ("missing-write-id", CREATE, 1, "without a provider ID"),
            ("expired", BASE, 1, "rejected the OAuth grant"), ("oversize", BASE, 1, "524288 bytes"),
            ("missing", BASE, 1, "HTTP 404"),
            ("forbidden", BASE, 1, "permissions"), ("quota", BASE, 1, "Calendar API quota"),
            ("limited", BASE, 1, "rate limit"), ("outage", BASE, 1, "try the read again later"),
            ("limited", CREATE, 1, "rate limit"), ("outage", UPDATE, 1, "check whether the change was saved"),
            ("result", dict(BASE,combineEvents=True), 3, "output byte limit"), ("aggregate", BASE, 16, "output byte limit"),
            ("overflow", BASE, 5, "output byte limit"),
            ("create", CREATE, 1, None), ("wrong-offset", dict(CREATE,timeZone="UTC"), 0, "offsets must match"),
            ("create-day", dict(CREATE,start="2026-04-01",end="2026-04-02",timeZone=""), 1, None),
            ("update", UPDATE, 1, None), ("timed", dict(CREATE, **UPDATE), 1, None),
            ("all-day", dict(UPDATE,start="2026-04-01",end="2026-04-03"), 1, None),
            ("missing", UPDATE, 1, "HTTP 404"), ("lost", CREATE, 1, ""), ("lost", UPDATE, 1, ""),
        ]:
            scopes = (READ, EDIT) if config.get("operation","list") == "list" else (EDIT,)
            pair = []
            for scope in scopes:
                calls.clear()
                items = [ITEM]*16 if mode == "aggregate" else [ITEM]
                result = api.run(call, kind, dict(config, credential=accounts[scope]), items)
                assert "access-" not in json.dumps(result) and "sentinel" not in json.dumps(result)
                assert len(calls) == count and result["status"] == ("succeeded" if error is None else "failed"), (
                    mode, scope, len(calls), result.get("error"))
                if error:
                    assert error in result.get("error",""), (mode,scope,result.get("error"))
                    assert ITEM["event"] not in result["error"]
                pair.append((calls.copy(), json.loads(result.get("itemsJson") or "[]")))
            if mode == "delete" and not error:
                assert pair[0] == ([("DELETE", "/calendar/v3/calendars/primary/events/literal", None)],
                                   [dict(id="literal", deleted=True)])
            if len(pair) == 2:
                assert pair[0] == pair[1], mode
            if mode == "empty":
                assert pair[0][1] == ([EMPTY] if config.get("combineEvents") else [])
            if mode == "all-day":
                assert pair[0][1] == [dict(UPDATED, start=dict(date="2026-04-01", dateTime=None, timeZone=None),
                                          end=dict(date="2026-04-03", dateTime=None, timeZone=None))]
            print(mode, count, "requests per account", flush=True)
        mode = "mixed"
        calls.clear()
        result = api.run(call, kind, dict(CREATE, credential=accounts[EDIT]),
                          [ITEM, dict(ITEM, title=""), dict(ITEM, title="Last")], collect=True)
        assert [v["summary"] for v in json.loads(result["itemsJson"])] == ["Meeting", "Last"]
        assert len(calls) == 2 and len(result["failures"]) == 1
        assert "invalid event summary" in json.dumps(result["failures"])
        calls.clear()
        flow = downstream(call, kind, CREATE, accounts[EDIT], collect=True)
        items = [dict(ITEM, title=f"Event {i}", index=i) for i in range(17)]
        items[1]["title"] = items[16]["title"] = ""
        data = execute(call, flow, items)
        titles = [item["title"] for item in items if item["title"]]
        assert data("calendar") == [dict(CREATED, summary=title) for title in titles]
        assert data("out") == [dict(event=ITEM["event"], source=title) for title in titles]
        failures = data("calendar", "error")
        assert len(failures) == 2
        for failure, index in zip(failures, (1, 16)):
            assert failure["item"] == items[index]
            assert failure["error"].startswith(f"item {index}:") and "invalid event summary" in failure["error"]
        assert [body["summary"] for _, _, body in calls] == titles
        calls.clear()
        stopped = api.run(call, kind, dict(CREATE, credential=accounts[EDIT]), items)
        assert stopped["status"] == "failed" and "invalid event summary" in stopped["error"]
        assert len(calls) == 1
        print("Cross-window origins, collected failures and stop before next write passed", flush=True)
        calls.clear()
        api.check_second_version(call, args.bundle, activation, flow_id)
        def withdraw():
            call("PluginService/SetPluginActivation", **dict(activation, approvedTypes=[], operations=[]))
        for config, scope in [(DELETE, EDIT), (BASE, READ)]:
            call("PluginService/SetPluginActivation", **dict(activation, operations=[]))
            result = api.resume_snapshot(call, kind, dict(config,credential=accounts[scope]), [ITEM], before_resume=withdraw)
            assert result["status"] == "failed" and not calls
        second = call("TeamService/CreateTenant", name="Second", slug="second")["tenantId"]
        call("TeamService/SwitchTenant", tenantId=second)
        assert not call("PluginService/ListPlugins").get("plugins")
        try:
            api.run(call,kind,dict(BASE,credential=accounts[READ]),[{}])
        except RuntimeError as err:
            assert "sentinel" not in str(err)
        else:
            raise AssertionError("foreign tenant admitted Calendar")
        assert not calls
        if args.export_smoke:
            args.export_smoke.write_text(json.dumps(smoke, ensure_ascii=False, indent=2)+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wormation", type=Path, default=Path("../../wormation"))
    parser.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE)
    parser.add_argument("--previous", type=Path, help="published 0.2.0 or legacy 0.1.1 bundle")
    parser.add_argument("--legacy-provider", type=Path, default=Path("../credential-provider-google/google.wormation-plugin"))
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--export-smoke",type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration as api
    import consent
    check(args)
