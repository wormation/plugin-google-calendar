"""Replay Calendar requests through a disposable worker after real OAuth checks."""
import argparse
import base64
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
NATIVE = "integration.googleCalendar"
HOSTS = ["accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com"]
ITEM = dict(cursor="start+/=", title="Meeting", event="abc_123", start="2026-03-29T01:30:00+01:00",
            end="2026-03-29T03:30:00+02:00")
BASE = dict(calendarId="primary", timeMin=ITEM["start"], timeMax=ITEM["end"])
CONFIG = dict(BASE, calendarId="team#work@example.com", operation="list", maxPages=2,
              timeMin="{{ $json.start }}", pageToken="{{ $json.cursor }}")
CREATE = dict(operation="create", calendarId="primary", summary="{{ $json.title }}",
              start="{{ $json.start }}", end="{{ $json.end }}", timeZone="Europe/Berlin")
UPDATE = dict(operation="update", calendarId="primary", eventId="{{ $json.event }}", location="")
PREVIOUS_SHA = "7a49961f58709debc7cd1e2b37d1cf1ddd3c408a36d585e80877709aa142386b"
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


def recipes(plugin):
    return {scope: next(r["id"] for r in plugin["credentialRequests"] if scope+")" in r["strategy"])
            for scope in (READ, EDIT)}


def denied(call, kind, config):
    try:
        result = api.run(call, kind, config, [ITEM])
    except RuntimeError as err:
        assert "credential" in str(err).lower(), err
    else:
        assert result["status"] == "failed", result


def install_calendar(call, bundle, provider, accounts, marketplace=False):
    raw = bundle.read_bytes()
    component = base64.b64decode(json.loads(raw)["component"], validate=True)
    if bundle == DEFAULT_BUNDLE:
        assert component == Path("plugin.wasm").read_bytes()
    digest = hashlib.sha256(component).hexdigest()
    plugin = api.install(call, bundle, "wormation/plugin-google-calendar" if marketplace else None)
    kind, = plugin["kinds"]
    assert kind == f"tenantpkg.google-calendar.calendar.events@{plugin['version']}:{digest}"
    targets = recipes(plugin)
    assert plugin["providerPin"] == provider["providerPin"] and len(plugin["credentialRequests"]) == 2
    print(kind, "bundle SHA-256", hashlib.sha256(raw).hexdigest(), flush=True)
    activation = dict(package="google-calendar", version=plugin["version"], installation=plugin["installation"],
                      enabled=True, hosts=HOSTS, approvedTypes=list(targets.values()), acknowledgeUnsigned=True)
    call("PluginService/SetPluginActivation", **activation)
    denied(call, kind, dict(BASE, credential=accounts[READ]))
    candidates = call("PluginService/ListPluginCredentials", package=plugin["package"],
                      version=plugin["version"])["candidates"]
    changes = []
    for scope, account in accounts.items():
        row, = [c for c in candidates if c["id"] == account]
        assert row["targetType"] == targets[scope] and not row.get("reason") and not row.get("linked")
        changes.append(dict(id=account, targetType=targets[scope], revision=row["revision"], grant=True))
    call("PluginService/SetPluginActivation", **activation, changes=changes)
    return kind, activation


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
        result = call("RunService/GetNodeData", runId=run, nodeId=node, side="DATA_SIDE_OUTPUT",
                      sourceNodeId=node, sourcePort=port)
        assert result["selected"]["port"] == port
        assert "access-" not in json.dumps(result) and "sentinel" not in json.dumps(result)
        return json.loads(result["itemsJson"])
    return output


def downstream(call, kind, config, account, *, collect=False):
    flow = call("FlowService/CreateFlow", name="Calendar expressions")["flow"]
    start, = flow["nodes"]
    step = dict(id="calendar", type=kind, configJson=json.dumps(dict(config, credential=account)))
    if collect:
        step["settings"] = {"onError": "ON_ERROR_ERROR_OUTPUT"}
    path = "$json.events[0].id" if config["operation"] == "list" else "$json.id"
    output = dict(keepOnlySet=True, assignments=[
        dict(name="event", value="{{ " + path + " }}"),
        dict(name="source", value="{{ $('" + start["id"] + "').linked().title }}")])
    flow.update(nodes=[start, step, dict(id="out", type="core.set", configJson=json.dumps(output))],
                edges=[{"from":start["id"], "to":"calendar"}, {"from":"calendar", "to":"out"}])
    return save_and_reopen(call, flow)


def upgrade(call, pinned, kind, calls):
    flow = call("FlowService/GetFlow", id=pinned["id"])["flow"]
    assert flow["nodes"] == pinned["nodes"] and flow["draftVersion"] == pinned["draftVersion"]
    calls.clear()
    assert execute(call, flow, [ITEM])("calendar") == [PAGE]
    original = calls.copy()
    assert len(original) == 2 and all(method == "GET" for method, _, _ in original)
    step = next(n for n in flow["nodes"] if n["id"] == "calendar")
    selection = dict(nodeId="calendar", source=step["type"], target=kind, configJson=step["configJson"])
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
    print("0.1.0 pin, reviewed draft upgrade and rollback passed", flush=True)


def check(args):
    oauth = consent.OAuth(TOKEN)
    calls = []
    mode = "empty"

    def respond(method, path, headers, raw):
        if path == "/token":
            return oauth.exchange(method, path, headers, raw)
        assert headers["x-fixture-origin"] == ORIGIN and headers["Accept"] == "application/json"
        role = "read" if method == "GET" else "edit"
        assert headers["Authorization"] in ["Bearer access-native-"+role, "Bearer access-"+role]
        body = json.loads(raw) if raw else None
        calls.append((method, path, body))
        url = urlsplit(path)
        assert url.path.startswith("/calendar/v3/calendars/")
        query = parse_qs(url.query)
        assert "iCalUID" in query["fields"][0]
        if method != "GET":
            assert headers["Content-Type"] == "application/json"
            if mode == "lost":
                return None, None
            if mode == "missing":
                return 404, {"message":"access-edit"}
            if mode == "missing-write-id":
                return 200, {"iCalUID":"series"}
            if method == "PATCH":
                assert url.path.endswith("/events/abc_123")
                if mode == "all-day":
                    assert body["start"] == dict(date="2026-04-01", dateTime=None, timeZone=None)
            else:
                assert method == "POST" and body["start"]["dateTime"] == ITEM["start"]
            return 200, dict(body, id="abc_123", etag="revision")
        assert query["maxResults"] == ["100"] and query["orderBy"] == ["startTime"]
        assert query["singleEvents"] == ["true"] and query["timeMin"] == [ITEM["start"]]
        assert query["timeMax"] == [ITEM["end"]]
        token = query.get("pageToken", [""])[0]
        n = len(calls)
        if mode == "empty":
            assert url.path.endswith("/primary/events") and not token
            return 200, {}
        if mode in ("pages", "cursor"):
            assert token == [ITEM["cursor"], "next+/="][n-1]
            return 200, dict(items=[EVENTS[n-1]], nextPageToken="next+/=" if n == 1 else "continue+/=",
                             timeZone="Europe/Berlin" if n == 1 else "UTC")
        if mode == "expired":
            return 401, {"message":"access-read"}
        if mode == "repeat":
            return 200, {"nextPageToken": token}
        if mode == "bad-id":
            return 200, {"items":[{}]}
        if mode == "malformed":
            return 200, b'{"items":'
        if mode == "oversize":
            return 200, b'{}'.ljust(512*1024+1)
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

    with api.tenant(respond) as call:
        native, accounts = {}, {}
        for scope, role in [(READ,"read"),(EDIT,"edit")]:
            native[scope] = call("CredentialService/CreateCredential", name="Native "+role,
                type="oauth2AuthorizationCode", presetId="google-calendar", fields=dict(origin=ORIGIN,
                authorizationUrl=AUTH, tokenUrl=TOKEN+"/token", clientId="fixture", clientSecret="sentinel",
                scope=scope))["credential"]["id"]
            oauth.authorize(call, native[scope], "native-"+role, AUTH, scope)
        assert api.native_resume(call, NATIVE, dict(BASE, credential=native[READ]), [ITEM]) == [
            {"events":[], "nextPageToken":None, "timeZone":None}]
        calls.clear()
        provider = api.install(call, args.provider, "wormation/credential-provider-google" if args.marketplace else None)
        types = recipes(provider)
        consent.activate(call, provider, list(types.values()), hosts=HOSTS)
        for scope, role in [(READ,"read"),(EDIT,"edit")]:
            accounts[scope] = call("CredentialService/CreateCredential", type=types[scope], name="Calendar "+role,
                fields=dict(client_id="fixture", client_secret="sentinel"))["credential"]["id"]
            oauth.authorize(call, accounts[scope], role, AUTH, scope)
        if args.previous:
            assert hashlib.sha256(args.previous.read_bytes()).hexdigest() == PREVIOUS_SHA
            old, _ = install_calendar(call, args.previous, provider, accounts)
            saved = downstream(call, old, CONFIG, accounts[READ])
            call("VersionService/PublishFlow", flowId=saved["id"], expectedDraftVersion=saved["draftVersion"],
                 expectedPublishedVersion=saved.get("publishedVersion", "0"))
            pinned = call("FlowService/GetFlow", id=saved["id"])["flow"]
        kind, activation = install_calendar(call, args.bundle, provider, accounts, args.marketplace)
        for config in [CREATE, UPDATE]:
            denied(call, kind, dict(config, credential=accounts[READ]))
            for node, who in [(NATIVE, native[EDIT]), (kind, accounts[EDIT])]:
                deny_retry(call, node, dict(config, credential=who))
        assert not calls
        smoke = {"format":1, "variables":{}, "flows":[{
            "key":"1f6cfbaa-4e31-42b6-a366-9c2ee9c923ab", "name":"Google Calendar · list events",
            "credentials":[{"type":types[READ],"name":"Calendar read"}],
            "settings":{"tags":["node-smoke-test"]},
            "definition":{"edges":[{"from":"start","to":"read"}],"nodes":[
                {"id":"start","type":"trigger.start","position":{"x":0,"y":0},"config":{}},
                {"id":"read","type":kind,"position":{"x":270,"y":0},
                 "config":dict(BASE, operation="list", credential="rustmation:credential:0", maxPages=1)}
            ]}}]}
        if args.previous:
            mode = "pages"
            upgrade(call, pinned, kind, calls)
        if args.marketplace or (args.bundle == DEFAULT_BUNDLE and not args.export_smoke):
            checked_in = json.loads(Path("smoke.json").read_text())
            if args.migration and hashlib.sha256(args.bundle.read_bytes()).hexdigest() == PREVIOUS_SHA:
                # The native replacement catalog still targets the original release.
                checked_in["flows"][0]["definition"]["nodes"][1]["type"] = kind
            assert checked_in == smoke
        flow_id, = call("VersionService/ImportBundle",bundleJson=json.dumps(smoke))["flowIds"]
        saved = call("FlowService/GetFlow", id=flow_id)["flow"]
        node, = [n for n in saved["nodes"] if n["type"] == kind]
        assert json.loads(node["configJson"])["credential"] == accounts[READ]
        mode = "empty"
        assert execute(call, saved, [{}])("read") == [EMPTY]
        assert len(calls) == 1
        print("Fixed-window smoke: one GET, one empty calendar item", flush=True)
        for mode, config, expected, event_id, methods in [
            ("pages", CONFIG, PAGE, "e1", ["GET", "GET"]),
            ("create", CREATE, CREATED, ITEM["event"], ["POST"]),
            ("update", UPDATE, UPDATED, ITEM["event"], ["PATCH"]),
        ]:
            calls.clear()
            flow = downstream(call, kind, config, accounts[READ if mode == "pages" else EDIT])
            data = execute(call, flow, [ITEM])
            assert data("calendar") == [expected]
            assert data("out") == [dict(event=event_id, source=ITEM["title"])]
            assert [method for method, _, _ in calls] == methods
        print("Reopened List/Create/Update drafts: exact outputs, expressions and origins passed", flush=True)
        for mode, config, count, error in [
            ("empty", BASE, 1, None), ("pages", CONFIG, 2, None), ("cursor", dict(CONFIG,maxPages=1), 1, None),
            ("ten", dict(BASE,maxPages=10), 10, None), ("repeat", CONFIG, 1, "repeated page token"),
            ("bad-id", BASE, 1, "without a provider ID"), ("too-many", BASE, 1, "requested page size"),
            ("malformed", BASE, 1, "not valid JSON"), ("missing-write-id", CREATE, 1, "without a provider ID"),
            ("expired", BASE, 1, "rejected the OAuth grant"), ("oversize", BASE, 1, "524288 bytes"),
            ("result", BASE, 3, "output byte limit"), ("aggregate", BASE, 16, "output byte limit"),
            ("overflow", BASE, 5, "output byte limit"),
            ("create", CREATE, 1, None), ("wrong-offset", dict(CREATE,timeZone="UTC"), 0, "offsets must match"),
            ("update", UPDATE, 1, None), ("timed", dict(CREATE, **UPDATE), 1, None),
            ("all-day", dict(UPDATE,start="2026-04-01",end="2026-04-03"), 1, None),
            ("missing", UPDATE, 1, "HTTP 404"), ("lost", CREATE, 1, ""), ("lost", UPDATE, 1, ""),
        ]:
            scope = READ if config.get("operation","list") == "list" else EDIT
            pair = []
            for node, who in [(NATIVE, native[scope]), (kind, accounts[scope])]:
                calls.clear()
                items = [ITEM]*16 if mode == "aggregate" else [ITEM]
                result = api.run(call, node, dict(config, credential=who), items)
                assert "access-" not in json.dumps(result) and "sentinel" not in json.dumps(result)
                assert len(calls) == count and result["status"] == ("succeeded" if error is None else "failed"), (
                    mode, node, len(calls), result.get("error"))
                if error:
                    assert error in result.get("error",""), (mode,node,result.get("error"))
                pair.append((calls.copy(), json.loads(result.get("itemsJson") or "[]")))
            assert pair[0] == pair[1], mode
            if mode == "all-day":
                assert pair[1][1] == [dict(UPDATED, start=dict(date="2026-04-01", dateTime=None, timeZone=None),
                                          end=dict(date="2026-04-03", dateTime=None, timeZone=None))]
            print(mode, count, "requests per implementation", flush=True)
        for node, who in [(NATIVE, native[EDIT]), (kind, accounts[EDIT])]:
            mode = "mixed"
            calls.clear()
            result = api.run(call, node, dict(CREATE, credential=who),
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
        if args.migration:
            for config, scope in [(CONFIG,READ),(CREATE,EDIT),(UPDATE,EDIT)]:
                api.migration(call, [(NATIVE,native[scope]),(kind,accounts[scope])], config, activation)
                assert not calls
        api.check_second_version(call, args.bundle, activation, flow_id)
        def withdraw():
            consent.activate(call, provider, [], hosts=HOSTS)
        result = api.resume_snapshot(call, kind, dict(BASE,credential=accounts[READ]), [{}], before_resume=withdraw)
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
    parser.add_argument("--previous", type=Path, help="published 0.1.0 bundle for upgrade and rollback")
    parser.add_argument("--provider", type=Path, default=Path("../credential-provider-google/target/release-0.1.0/google-0.1.0.wormation-plugin"))
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--migration", action="store_true")
    parser.add_argument("--export-smoke",type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration as api
    import consent
    check(args)
