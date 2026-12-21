"""Minecraft 26.4.1 (Fabric + performance mods) on Modal. Use ./mc to control it.

Everything you are likely to change is in the settings block below.
"""

import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import modal

# ---------------------------------------------------------------- settings
# Set this to True only if you have read and accept the Minecraft EULA:
# https://aka.ms/MinecraftEULA  The server refuses to start until you do.
ACCEPT_EULA = False

APP = "minecraft"  # also prefixes the Modal volume, dict and queue names
MC_VERSION = "26.4.1"
FABRIC_LOADER = "0.20.1"
FABRIC_INSTALLER = "1.1.2"
MODS = [
    "https://cdn.modrinth.com/data/gvQqBUqZ/versions/8yeb3Imo/lithium-fabric-0.27.1%2Bmc26.4.jar",
    "https://cdn.modrinth.com/data/uXXizFIs/versions/d5ddUdiB/ferritecore-9.0.0-fabric.jar",
]

# Pick the region nearest your players. Modal's TCP relay for Asia is in Tokyo,
# so "jp" beats "ap-southeast" even for players in Southeast Asia. Other values:
# "us-east", "us-west", "eu-west", "uk", "au", ... (narrow regions cost 1.75x,
# broad ones like "us" or "eu" 1.15x, None means anywhere at base price).
REGION = "jp"
CPU = (2.0, 4.0)  # physical cores: reserved, burst limit
MEMORY = (8192, 10240)  # MiB: reserved, hard limit
HEAP = "5G"

IDLE_MINUTES = 20  # shut down after this long with nobody online
SNAPSHOT_MINUTES = 5  # most play time a hard crash can lose
KEEP_SNAPSHOTS = 12
MAX_SESSION_HOURS = 23  # Modal kills functions at 24h; hand over before that

# Applied on every start, so change them here rather than on the server.
PROPERTIES = {
    "motd": "Minecraft 26.4.1 on Modal",
    "server-port": 25565,
    "max-players": 20,
    # "false" lets players without a Mojang account in (TLauncher, Legacy Launcher),
    # but then anyone can join under any name, including an operator's.
    "online-mode": "true",
    "white-list": "false",
    "difficulty": "hard",
    "gamemode": "survival",
    "view-distance": 10,
    "simulation-distance": 8,
    "spawn-protection": 0,
    "sync-chunk-writes": "false",  # safe here: durability comes from snapshots
    "enable-rcon": "false",
    "enable-query": "false",
    "management-server-enabled": "false",
}

JVM_FLAGS = """
-XX:+UseCompactObjectHeaders -XX:+AlwaysPreTouch -XX:+DisableExplicitGC
-XX:+PerfDisableSharedMem -XX:+UnlockExperimentalVMOptions -XX:+UseG1GC
-XX:G1HeapRegionSize=8M -XX:G1MaxNewSizePercent=40 -XX:G1MixedGCCountTarget=4
-XX:G1MixedGCLiveThresholdPercent=90 -XX:G1NewSizePercent=30
-XX:G1RSetUpdatingPauseTimePercent=5 -XX:G1ReservePercent=20
-XX:InitiatingHeapOccupancyPercent=15 -XX:MaxTenuringThreshold=1 -XX:SurvivorRatio=32
""".split()

# ---------------------------------------------------------------- modal objects
FABRIC_URL = (
    f"https://meta.fabricmc.net/v2/versions/loader/"
    f"{MC_VERSION}/{FABRIC_LOADER}/{FABRIC_INSTALLER}/server/jar"
)
JRE_URL = "https://api.adoptium.net/v3/binary/latest/25/ga/linux/x64/jre/hotspot/normal/eclipse"

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("curl", "zstd", "ca-certificates")
    .run_commands(
        f"mkdir -p /opt/java && curl -fsSL '{JRE_URL}' | tar xz -C /opt/java --strip-components=1",
        f"mkdir -p /opt/mc/mods && curl -fsSL -o /opt/mc/server.jar '{FABRIC_URL}'",
        *[f"cd /opt/mc/mods && curl -fsSLO '{url}'" for url in MODS],
        # First launch only downloads the game and libraries, then exits (no EULA file yet).
        "cd /opt/mc && /opt/java/bin/java -jar server.jar nogui; "
        "rm -rf eula.txt server.properties logs; ls versions libraries",
    )
)

app = modal.App(APP, image=image)
volume = modal.Volume.from_name(f"{APP}-world", create_if_missing=True)
state = modal.Dict.from_name(f"{APP}-state", create_if_missing=True)
commands = modal.Queue.from_name(f"{APP}-commands", create_if_missing=True)

# How console replies start in the log; anchored so player chat cannot fake one.
REPLY = r"\]: (?:System chat: )?"

RUN = Path("/srv/mc")
SNAPSHOTS = Path("/vol/snapshots")
# Comes from the image, so it is never part of a snapshot.
RUNTIME = ["server.jar", "libraries", "versions", "mods", ".fabric", "logs", "crash-reports", "eula.txt"]


def restore():
    """Unpack the newest readable snapshot. Never falls back to a fresh world."""
    snapshots = sorted(SNAPSHOTS.glob("*.tar.zst"), reverse=True)
    for snap in snapshots or [None]:
        shutil.rmtree(RUN, ignore_errors=True)
        shutil.copytree("/opt/mc", RUN)
        if snap is None:
            print("[modal] no snapshot yet: creating a new world")
            return
        if subprocess.run(["tar", "--zstd", "-xf", snap, "-C", RUN]).returncode == 0:
            print(f"[modal] restored {snap.name}")
            return
        print(f"[modal] snapshot {snap.name} is unreadable, trying an older one")
    raise RuntimeError("Snapshots exist but none could be restored; refusing to start a new world")


def snapshot():
    started = time.time()
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    local = Path("/tmp/snapshot.tar.zst")
    excludes = [f"--exclude=./{name}" for name in RUNTIME]
    result = subprocess.run(["tar", "-I", "zstd -1 -T0", *excludes, "-cf", local, "-C", RUN, "."])
    if result.returncode > 1:  # 1 only means a file changed while being read
        raise RuntimeError(f"tar failed with {result.returncode}")
    partial = SNAPSHOTS / "partial"
    shutil.copyfile(local, partial)
    partial.rename(SNAPSHOTS / time.strftime("%Y%m%d-%H%M%S.tar.zst", time.gmtime()))
    for old in sorted(SNAPSHOTS.glob("*.tar.zst"))[:-KEEP_SNAPSHOTS]:
        old.unlink()
    volume.commit()
    print(f"[modal] snapshot saved: {local.stat().st_size / 1e6:.1f} MB in {time.time() - started:.1f}s")


class Minecraft:
    def __init__(self):
        (RUN / "eula.txt").write_text(f"eula={str(ACCEPT_EULA).lower()}\n")
        path = RUN / "server.properties"
        lines = path.read_text().splitlines() if path.exists() else []
        kept = [l for l in lines if l.split("=")[0] not in PROPERTIES]
        path.write_text("\n".join(kept + [f"{k}={v}" for k, v in PROPERTIES.items()]) + "\n")

        self.lines = queue.Queue()
        # Own session, so Modal's interrupt reaches us first and we can stop the game cleanly.
        self.proc = subprocess.Popen(
            ["/opt/java/bin/java", f"-Xms{HEAP}", f"-Xmx{HEAP}", *JVM_FLAGS, "-jar", "server.jar", "nogui"],
            cwd=RUN, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1, start_new_session=True,
        )
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            if "players online" not in line:  # the once-a-minute player poll
                print(line, end="", flush=True)
            self.lines.put(line.rstrip())

    @property
    def alive(self):
        return self.proc.poll() is None

    def send(self, command):
        try:
            self.proc.stdin.write(command + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    def wait_for(self, pattern, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                match = re.search(pattern, self.lines.get(timeout=0.5))
            except queue.Empty:
                if not self.alive:
                    return None
                continue
            if match:
                return match
        return None

    def ask(self, command, pattern, timeout=30):
        while not self.lines.empty():
            self.lines.get_nowait()
        self.send(command)
        return self.wait_for(pattern, timeout)

    def console(self, command):
        """Run a console command and return what it printed."""
        while not self.lines.empty():
            self.lines.get_nowait()
        self.send(command)
        time.sleep(1.5)
        output = []
        while not self.lines.empty():
            output.append(self.lines.get_nowait())
        return "\n".join(output)

    def players(self):
        match = self.ask("list", REPLY + r"There are (\d+) of a max", 15)
        return int(match[1]) if match else None

    def live_snapshot(self):
        self.send("save-off")
        try:
            if self.ask("save-all flush", REPLY + r"Saved the game", 60):
                snapshot()
            else:
                print("[modal] world did not finish saving, snapshot skipped")
        finally:
            self.send("save-on")

    def stop(self, reason, timeout):
        if self.alive:
            self.send(f"say Server stopping: {reason}")
            self.send("stop")
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def play(mc, address, deadline):
    """Run until something ends the session; returns the reason."""
    if not mc.wait_for(r"\]: Done \(", 300):
        return "crash"
    state.update({"status": "running", "address": address, "players": 0})
    print(f"[modal] READY: connect to {address}")

    last_busy = last_snapshot = time.time()
    last_poll = 0.0
    dirty = True  # a new world is worth saving even before anyone joins
    while mc.alive:
        try:
            item = commands.get(timeout=2)
        except queue.Empty:
            item = None
        if item:
            if item["command"] == "stop":
                return "stopped by owner"
            commands.put(mc.console(item["command"]), partition=item["reply"], partition_ttl=60)

        now = time.time()
        if now - last_poll >= 60:
            last_poll = now
            online = mc.players()
            if online != 0:  # an unanswered poll counts as busy, never as idle
                last_busy, dirty = now, True
            state["players"] = online
        if dirty and now - last_snapshot >= SNAPSHOT_MINUTES * 60:
            mc.live_snapshot()
            last_snapshot, dirty = time.time(), False
        if now - last_busy >= IDLE_MINUTES * 60:
            return "nobody online"
        if now >= deadline:
            return "daily restart"
    return "crash"


@app.function(
    region=REGION, cpu=CPU, memory=MEMORY, timeout=24 * 3600,
    max_containers=1, single_use_containers=True, volumes={"/vol": volume},
)
def serve(session: str):
    if not ACCEPT_EULA:
        raise RuntimeError("Set ACCEPT_EULA = True in server.py to accept the Minecraft EULA")
    if state.get("session") != session:
        print("[modal] superseded by a newer start, exiting")
        return
    state.update({"status": "starting", "address": None, "players": 0})
    deadline = time.time() + MAX_SESSION_HOURS * 3600
    volume.reload()
    restore()
    print(f"[modal] region {os.environ.get('MODAL_REGION')}")

    reason, mc = "interrupted by Modal", None
    try:
        with modal.forward(25565, unencrypted=True) as tunnel:
            address = "%s:%d" % tunnel.tcp_socket
            for attempt in range(3):
                mc = Minecraft()
                reason = play(mc, address, deadline)
                if reason != "crash":
                    break
                mc.stop("crash", 10)
                print(f"[modal] server crashed (attempt {attempt + 1}/3)")
                state["status"] = "restarting after crash"
            mc.stop(reason, 90)
    finally:
        # Modal allows about 30s after an interrupt, then restarts this same call elsewhere.
        interrupted = reason == "interrupted by Modal"
        state["status"] = "moving to another machine" if interrupted else "stopping"
        if mc:
            mc.stop(reason, 12)
            if (RUN / "world" / "level.dat").exists():
                snapshot()

    print(f"[modal] session over: {reason}")
    if reason == "daily restart":
        launch(serve)
    else:
        state.update({"status": f"stopped ({reason})", "address": None, "players": 0})
    if reason == "crash":
        raise RuntimeError("Minecraft crashed 3 times in a row; see the logs above")


def launch(function):
    session = os.urandom(8).hex()
    state.update({"session": session, "status": "starting", "address": None, "players": 0})
    state["call_id"] = function.spawn(session).object_id
