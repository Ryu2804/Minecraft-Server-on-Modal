#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["modal==1.5.1", "pyyaml==6.0.2"]
# ///
"""Control the Minecraft server on Modal.

  ./mc start            start it and print the address
  ./mc status           show status, address and players
  ./mc stop             save the world and shut down
  ./mc cmd "op NAME"    run a server console command
  ./mc logs             follow the server log
  ./mc backup           download the newest world snapshot to ./backups
  ./mc deploy           upload changes without starting (start does this too)

Settings live in config.yaml. After editing it, run ./mc stop and ./mc start.
"""

import os
import queue
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import yaml

try:  # the Modal profile must be chosen before modal is imported
    PROFILE = ((yaml.safe_load((HERE / "config.yaml").read_text()) or {}).get("modal") or {}).get("profile")
except (OSError, yaml.YAMLError, AttributeError):
    PROFILE = None  # server.py reports the real problem below
if PROFILE:
    os.environ["MODAL_PROFILE"] = PROFILE  # leaves your active Modal profile alone

import modal

from server import ACCEPT_EULA, APP, commands, launch, state, volume


def running():
    call_id = state.get("call_id")
    if not call_id:
        return False
    try:
        modal.FunctionCall.from_id(call_id).get(timeout=0)
    except (TimeoutError, modal.exception.TimeoutError):
        return True
    except Exception:
        pass
    return False


def modal_cli(*args):
    return subprocess.run([sys.executable, "-m", "modal", *args], cwd=HERE).returncode


def deploy(quiet=False):
    """Upload server.py and config.yaml to Modal."""
    result = subprocess.run(
        [sys.executable, "-m", "modal", "deploy", "server.py"], cwd=HERE,
        capture_output=quiet, text=True,
    )
    if result.returncode:
        sys.exit((result.stdout + result.stderr) if quiet else "deploy failed")
    if quiet:
        print("config uploaded")


def status():
    if not running():
        old = state.get("status") or "never started"
        print(old if old.startswith(("stopped", "never")) else "stopped unexpectedly (see ./mc logs)")
        return
    print(f"status:  {state.get('status')}\naddress: {state.get('address') or '-'}\nplayers: {state.get('players')}")


def start():
    if not ACCEPT_EULA:
        sys.exit("Set accept_eula: true in config.yaml to accept the Minecraft EULA: https://aka.ms/MinecraftEULA")
    if not running():
        deploy(quiet=True)
        commands.clear(all=True)
        launch(modal.Function.from_name(APP, "serve"))
        print("starting, usually takes a minute or two...")
    deadline = time.time() + 600
    while time.time() < deadline:
        if state.get("status") == "running":
            return status()
        if not running():
            sys.exit("the server exited during startup; check ./mc logs")
        time.sleep(3)
    sys.exit("still not ready after 10 minutes; check ./mc logs")


def stop():
    if not running():
        return status()
    commands.put({"command": "stop"})
    print("saving and stopping...")
    for _ in range(60):
        if not running():
            return status()
        time.sleep(3)
    sys.exit("still stopping after 3 minutes; check ./mc logs")


def cmd(*words):
    command = " ".join(words).lstrip("/").strip()
    if command == "stop":
        return stop()
    if not command or not running():
        sys.exit("nothing to run" if not command else "the server is not running")
    reply = os.urandom(8).hex()
    commands.put({"command": command, "reply": reply})
    try:
        print(commands.get(timeout=90, partition=reply) or "(no output)")
    except queue.Empty:
        sys.exit("no reply from the server; check ./mc status")


def backup():
    snapshots = sorted(e.path for e in volume.listdir("/snapshots") if e.path.endswith(".tar.zst"))
    if not snapshots:
        sys.exit("no snapshots yet")
    target = HERE / "backups" / Path(snapshots[-1]).name
    target.parent.mkdir(exist_ok=True)
    with target.open("wb") as file:
        for chunk in volume.read_file(snapshots[-1]):
            file.write(chunk)
    print(target)


ACTIONS = {
    "start": start, "status": status, "stop": stop, "cmd": cmd, "backup": backup,
    "logs": lambda: modal_cli("app", "logs", APP, "-f"),
    "deploy": deploy,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ACTIONS:
        sys.exit(__doc__)
    ACTIONS[sys.argv[1]](*sys.argv[2:])
