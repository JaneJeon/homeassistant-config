#!/usr/bin/env python3
"""A pretend HA OS guest for test_verify_native_restore_cli.py. Not a VM.

verify_native_restore.py reaches its guest only through `ssh`, and recognises the
VM through `ps`. install() puts stand-ins for both on PATH. The `ssh` stand-in runs
the real guest command in a real shell, with /mnt/data moved into a directory and
with `ha`, `curl` and `docker` answered by this file.

`ha backups restore` decrypts the staged archive and unpacks it, so the guest holds
what that archive holds. faults.json makes the guest misbehave:

  restores_instead  unpack this other archive and still report success
  cli               "error" (JSON error, exit code 0), "exit" (exit code 1) or "slow"
  state             {app slug: state} after the restore
  network           true lets the isolation probes reach the network
"""
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
import time
from urllib.parse import parse_qs, urlsplit

METRICS = "894a6dc5_victoria-metrics"
LOGS = "894a6dc5_victoria-logs"
CORE_COMPONENTS = ["backup", "native_snapshot_backups"]

SSH = """#!/bin/sh
for command; do :; done
printf '%s\\n' "$command" >>"$FAKE_GUEST/commands.log"
command=$(printf '%s' "$command" | sed "s|/mnt/data|$FAKE_GUEST/mnt/data|g")
PATH="$FAKE_GUEST/bin:$PATH" exec sh -c "$command"
"""
PS = """#!/bin/sh
echo "qemu-system-aarch64 -drive file=$FAKE_LAB/disk.qcow2 -netdev user,restrict=on,hostfwd=tcp:127.0.0.1:22222-:22222"
"""


def install(host_bin, guest, installed=None, faults=None):
    """Create the guest directory and the commands that stand in for its VM."""
    def script(path, text):
        path.write_text(text)
        path.chmod(0o755)

    host_bin.mkdir()
    script(host_bin / "ssh", SSH)
    script(host_bin / "ps", PS)
    (guest / "bin").mkdir(parents=True)
    for name in ("ha", "curl", "docker"):
        script(guest / "bin" / name, f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" {name} "$@"\n')
    (guest / "mnt/data/supervisor/backup").mkdir(parents=True)
    (guest / "faults.json").write_text(json.dumps(faults or {}))
    save(guest, {"apps": installed or {}, "core": "landingpage", "components": [], "ignored": []})


def load(guest):
    return json.loads((guest / "state.json").read_text())


def save(guest, state):
    # The restore runs in the background while the verifier polls.
    temporary = guest / "state.json.tmp"
    temporary.write_text(json.dumps(state))
    temporary.replace(guest / "state.json")


def answer(data):
    print(json.dumps({"result": "ok", "data": data}))


def refuse(message, code=1):
    print(json.dumps({"result": "error", "message": message}))
    raise SystemExit(code)


def unpack(archive, password, app=None, folder=None, into=None):
    """Extract one encrypted component, or return its addon.json."""
    from securetar import SecureTarDecryptStream, SecureTarRootKeyContext
    name = (app or folder.replace("/", "_")) + ".tar.gz"
    with tarfile.open(archive) as outer:
        member = next((item for item in outer if item.name.removeprefix("./") == name), None)
        if member is None:
            return None
        with SecureTarDecryptStream(outer.extractfile(member), ciphertext_size=member.size, root_key_context=SecureTarRootKeyContext(password)) as plain:
            shutil.rmtree(into, ignore_errors=True)
            into.mkdir(parents=True)
            with tarfile.open(fileobj=plain, mode="r|gz") as inner:
                inner.extractall(into, filter="data")
    return json.loads((into / "addon.json").read_text()) if app else {}


def restore(guest, faults, arguments):
    if faults.get("cli") == "exit":
        raise SystemExit(1)
    if faults.get("cli") == "slow":
        time.sleep(4)
    if faults.get("cli") == "error":
        refuse("blocked from execution", code=0)
    options = {"--app": [], "--folders": [], "--password": []}
    for position, item in enumerate(arguments):
        if item in options:
            options[item].append(arguments[position + 1])
    password = options["--password"][0]
    supervisor = guest / "mnt/data/supervisor"
    archive = supervisor / f"backup/{arguments[0]}.tar"
    apps, folders = options["--app"], options["--folders"]
    substitute = faults.get("restores_instead")
    if substitute:
        archive = Path(substitute)
    with tarfile.open(archive) as outer:
        metadata = json.load(outer.extractfile(next(item for item in outer if item.name.removeprefix("./") == "backup.json")))
    if substitute or "--homeassistant" not in arguments:
        apps, folders = [app["slug"] for app in metadata["addons"]], metadata["folders"]
    state = load(guest)
    if "--homeassistant" not in arguments:
        state["apps"] = {}
    for slug in apps:
        app = unpack(archive, password, app=slug, into=supervisor / "apps/data" / slug)
        if app is None:
            refuse("An error occurred during restore")
        state["apps"][slug] = {"version": app["version"], "state": faults.get("state", {}).get(slug, app["state"])}
    for folder in folders:
        if unpack(archive, password, folder=folder, into=supervisor / folder) is None:
            refuse("An error occurred during restore")
    state.update(core=metadata["homeassistant"]["version"], components=CORE_COMPONENTS)
    save(guest, state)
    answer({})


def ha(guest, faults, arguments):
    arguments = [item for item in arguments if item not in ("--raw-json", "--no-progress")]
    state = load(guest)
    match arguments:
        case ["jobs", "info"]:
            answer({"ignore_conditions": state["ignored"]})
        case ["jobs", "options", *options]:
            state["ignored"] = [item for item in options if item != "--ignore-conditions"]
            save(guest, state)
            answer({})
        case ["core", "info"]:
            answer({"version": state["core"]})
        case ["supervisor", "info"]:
            answer({"version": "2026.10.5", "arch": "aarch64"})
        case ["os", "info"]:
            answer({"version": "18.4", "board": "generic-aarch64"})
        case ["apps"]:
            answer({"addons": [{"slug": slug, "name": slug, **app} for slug, app in state["apps"].items()]})
        case ["apps", "info", slug]:
            if slug not in state["apps"]:
                refuse(f"App {slug} does not exist")
            answer({"slug": slug, "image": f"example/{slug}", **state["apps"][slug]})
        case ["backups", "reload"]:
            answer({})
        case ["backups", "restore", *rest]:
            restore(guest, faults, rest)
        case _:
            refuse("Unknown command: " + " ".join(arguments))


def database(guest, slug, moment):
    """Read a count from the restored app's own data, like a query would."""
    if load(guest)["apps"].get(slug, {}).get("state") != "started":
        raise SystemExit(7)
    history = guest / "mnt/data/supervisor/apps/data" / slug / "data/history.json"
    return json.loads(history.read_text()).get(moment)


def curl(guest, faults, arguments):
    url = urlsplit(arguments[-1])
    parameters = {key: value[0] for key, value in parse_qs(url.query).items()}
    if url.hostname != "127.0.0.1":
        if not faults.get("network"):
            raise SystemExit(7)
        print("192.0.2.1", end="")
    elif url.port == 8123:
        state = load(guest)
        if "Authorization: Bearer synthetic-ha-token" not in arguments:
            raise SystemExit(22)
        print(json.dumps({"version": state["core"], "state": "RUNNING", "components": state["components"]}))
    elif url.port == 8428:
        count = database(guest, METRICS, parameters["time"])
        result = [] if count is None else [{"metric": {}, "value": [int(parameters["time"]), count]}]
        print(json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}}))
    elif url.port == 9428:
        print(json.dumps({"rows": database(guest, LOGS, parameters["end"]) or "0"}))
    else:
        raise SystemExit(7)


def main():
    guest = Path(os.environ["FAKE_GUEST"])
    faults = json.loads((guest / "faults.json").read_text())
    command, *arguments = sys.argv[1:]
    if command == "docker":
        print("running")
    else:
        {"ha": ha, "curl": curl}[command](guest, faults, arguments)


if __name__ == "__main__":
    main()
