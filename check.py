"""Check Calendar access and the read-only example before publishing."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tomllib


def access(manifest):
    assert manifest["id"] == "google-calendar" and manifest["protocol"] == "0.3.0"
    assert manifest["kinds"] == ["calendar.events"]
    assert not any(manifest.get(k) for k in (
        "requires_provider", "tenant_hosts", "hosts_from_credentials", "http_credential"))
    assert sorted(manifest["hosts"]) == [
        "accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com"]
    assert manifest["credential_bindings"] == [
        dict(type="calendar", kinds=["calendar.events"], required=True)]
    account, = manifest["credential_types"]
    assert account["id"] == "calendar" and account["origin"] == "https://www.googleapis.com"
    field, = [f for f in account["fields"] if f["name"] == "access"]
    assert field["default"] == "read" and [o["value"] for o in field["options"]] == ["read", "edit"]
    auth = account["auth"]
    assert auth["kind"] == "oauth2_authorization_code" and auth["offline"]
    assert auth["authorization_url"] == "https://accounts.google.com/o/oauth2/v2/auth"
    assert auth["token_url"] == "https://oauth2.googleapis.com/token"
    scope = "https://www.googleapis.com/auth/calendar."
    assert auth["lookup"] == dict(scope=scope+"calendarlist.readonly", path="/calendar/v3/users/me/calendarList")
    assert auth["permissions"] == [
        dict(value=value, scope=scope+suffix, routes=[
            dict(method=m, path="/calendar/v3/calendars") for m in methods])
        for value, suffix, methods in [
            ("read", "events.readonly", ["GET"]), ("edit", "events", ["GET", "POST", "PATCH", "DELETE"])]]
    policy = manifest["execution"]["calendar.events"]
    assert policy["automatic_retry"] is False
    assert set(policy["requires"]) == {"batch", "choices:calendarId", "clock", "expressions", "http", "paged-reads"}


def example(manifest, digest, packed):
    flow, = json.loads(Path("smoke.json").read_bytes())["flows"]
    start, read = flow["definition"]["nodes"]
    assert start["type"] == "trigger.start"
    assert read["type"] == f"tenantpkg.google-calendar.calendar.events@{manifest['version']}:{digest}", \
        "Stale smoke.json component pin; regenerate from the tested candidate"
    config = read["config"]
    assert config["operation"] == "list" and config["maxPages"] == 1
    assert config["credential"] == "rustmation:credential:0"
    if packed:
        # Match Manifest::recipes using the packer's serialized field order.
        recipe = [manifest["id"], manifest["version"], list(bytes.fromhex(digest)),
                  manifest["credential_types"], manifest["credential_bindings"], "calendar"]
        encoded = json.dumps(recipe, ensure_ascii=False, separators=(",", ":")).encode()
        credential, = flow["credentials"]
        assert credential["type"] == "plugin:" + hashlib.sha256(encoded).hexdigest(), \
            "Stale smoke.json credential pin; regenerate from the tested candidate"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    args = parser.parse_args()
    manifest = tomllib.loads(Path("manifest.toml").read_text())
    assert manifest["version"] == tomllib.loads(Path("Cargo.toml").read_text())["package"]["version"]
    assert not Path("provider.toml").exists()
    access(manifest)
    if args.bundle:
        raw = args.bundle.read_bytes()
        bundle = json.loads(raw)
        assert manifest["version"] == bundle["manifest"]["version"]
        manifest = bundle["manifest"]
        access(manifest)
        component = base64.b64decode(bundle["component"], validate=True)
        print("Bundle SHA-256:", hashlib.sha256(raw).hexdigest())
    else:
        component = Path("plugin.wasm").read_bytes()
    subprocess.run(["wasm-tools", "validate"], input=component, check=True)
    wit = subprocess.check_output(["wasm-tools", "component", "wit"], input=component).decode()
    assert "export wormation:node/node@0.3.0;" in wit and "import wasi:" not in wit
    digest = hashlib.sha256(component).hexdigest()
    print("Component SHA-256:", digest)
    if args.bundle or os.getenv("GITHUB_REF_TYPE") == "tag":
        example(manifest, digest, bool(args.bundle))
        print("Example passed.")
    print("Calendar access and protocol passed.")


if __name__ == "__main__":
    main()
