"""Replay Calendar requests through a disposable worker after real OAuth checks."""
import argparse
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
            if method == "PATCH":
                assert url.path.endswith("/events/abc_123")
                if mode == "all-day":
                    assert body["start"] == dict(date="2026-04-01", dateTime=None, timeZone=None)
            else:
                assert method == "POST" and body["start"]["dateTime"] == ITEM["start"]
            return 200, dict(body, id="abc_123", etag="revision")
        assert query["maxResults"] == ["100"] and query["orderBy"] == ["startTime"]
        assert query["singleEvents"] == ["true"] and query["timeMin"] == [ITEM["start"]]
        token = query.get("pageToken", [""])[0]
        n = len(calls)
        if mode == "empty":
            return 200, {}
        if mode == "expired":
            return 401, {"message":"access-read"}
        if mode == "repeat":
            return 200, {"nextPageToken": token}
        if mode == "bad-id":
            return 200, {"items":[{}]}
        if mode == "oversize":
            return 200, b'{}'.ljust(512*1024+1)
        if mode in ["aggregate", "overflow"]:
            return 200, dict(items=[dict(id="v", description="x"*420000)],
                             nextPageToken=str(n) if mode == "overflow" else None)
        if mode == "ten":
            return 200, dict(items=[dict(id=f"v{n}_{i}") for i in range(100)], nextPageToken=str(n))
        if mode == "too-many":
            return 200, dict(items=[dict(id="vid")]*101)
        return 200, dict(items=[dict(id=f"e{n}", start=dict(dateTime=ITEM["start"]), summary="Meeting")],
                         nextPageToken="next+/=" if n == 1 else None, timeZone="Europe/Berlin")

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
        plugin = api.install(call, args.bundle, "wormation/plugin-google-calendar" if args.marketplace else None)
        kind, = plugin["kinds"]
        targets = recipes(plugin)
        assert plugin["providerPin"] == provider["providerPin"] and len(plugin["credentialRequests"]) == 2
        print(kind, targets, hashlib.sha256(args.bundle.read_bytes()).hexdigest(), flush=True)
        activation = dict(package="google-calendar", version=plugin["version"], installation=plugin["installation"],
                          enabled=True, hosts=HOSTS, approvedTypes=list(targets.values()), acknowledgeUnsigned=True)
        call("PluginService/SetPluginActivation", **activation)
        denied(call, kind, dict(BASE, credential=accounts[READ]))
        candidates = call("PluginService/ListPluginCredentials", package=plugin["package"],
                          version=plugin["version"])["candidates"]
        changes = []
        for scope, account in accounts.items():
            row, = [c for c in candidates if c["id"] == account]
            assert row["targetType"] == targets[scope] and not row.get("reason")
            changes.append(dict(id=account, targetType=targets[scope], revision=row["revision"], grant=True))
        call("PluginService/SetPluginActivation", **activation, changes=changes)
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
        if args.marketplace:
            assert json.loads(Path("smoke.json").read_text()) == smoke
        flow_id, = call("VersionService/ImportBundle",bundleJson=json.dumps(smoke))["flowIds"]
        saved = call("FlowService/GetFlow", id=flow_id)["flow"]
        node, = [n for n in saved["nodes"] if n["type"] == kind]
        assert json.loads(node["configJson"])["credential"] == accounts[READ]
        for mode, config, count, error in [
            ("empty", BASE, 1, None), ("pages", CONFIG, 2, None), ("cursor", dict(CONFIG,maxPages=1), 1, None),
            ("ten", dict(BASE,maxPages=10), 10, None), ("repeat", CONFIG, 1, "repeated page token"),
            ("bad-id", BASE, 1, "without a provider ID"), ("too-many", BASE, 1, "requested page size"),
            ("expired", BASE, 1, "rejected the OAuth grant"), ("oversize", BASE, 1, "524288 bytes"),
            ("aggregate", BASE, 5, "output byte limit"), ("overflow", BASE, 5, "output byte limit"),
            ("create", CREATE, 1, None), ("wrong-offset", dict(CREATE,timeZone="UTC"), 0, "offsets must match"),
            ("update", UPDATE, 1, None), ("timed", dict(CREATE, **UPDATE), 1, None),
            ("all-day", dict(UPDATE,start="2026-04-01",end="2026-04-03"), 1, None),
            ("missing", UPDATE, 1, "HTTP 404"), ("lost", CREATE, 1, ""), ("lost", UPDATE, 1, ""),
        ]:
            scope = READ if config.get("operation","list") == "list" else EDIT
            pair = []
            for node, who in [(NATIVE, native[scope]), (kind, accounts[scope])]:
                calls.clear()
                items = [ITEM]*5 if mode == "aggregate" else [ITEM]
                result = api.run(call, node, dict(config, credential=who), items)
                assert "access-" not in json.dumps(result) and "sentinel" not in json.dumps(result)
                assert len(calls) == count and result["status"] == ("succeeded" if error is None else "failed"), (
                    mode, node, len(calls), result.get("error"))
                if error:
                    assert error in result.get("error",""), (mode,node,result.get("error"))
                pair.append((calls.copy(), json.loads(result.get("itemsJson") or "[]")))
            assert pair[0] == pair[1], mode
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
        if args.migration:
            for config, scope in [(CONFIG,READ),(CREATE,EDIT),(UPDATE,EDIT)]:
                api.migration(call, [(NATIVE,native[scope]),(kind,accounts[scope])], config, activation)
                assert not calls
            api.check_second_version(call,args.bundle,activation,flow_id)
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
    parser.add_argument("--bundle", type=Path, default=Path("target/google-calendar.wormation-plugin"))
    parser.add_argument("--provider", type=Path, default=Path("../credential-provider-google/target/release-0.1.0/google-0.1.0.wormation-plugin"))
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--migration", action="store_true")
    parser.add_argument("--export-smoke",type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration as api
    import consent
    check(args)
