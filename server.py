"""Minecraft on Modal (Fabric + performance mods). Use ./mc to control it.

All settings live in config.yaml next to this file; you should not need to edit this one.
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
import yaml

# ---------------------------------------------------------------- config.yaml
CONFIG_FILE = Path(__file__).with_name("config.yaml")
NUMBERS = (int, float)
OPTIONAL_TEXT = (str, type(None))
LIST = (list, type(None))
SCHEMA = {  # section -> setting -> allowed types
    "accept_eula": bool,
    "modal": {"profile": OPTIONAL_TEXT, "app_name": str, "region": (str, list, type(None)),
              "cpu": NUMBERS, "cpu_max": NUMBERS, "memory_gb": NUMBERS, "memory_max_gb": NUMBERS,
              "nonpreemptible": bool},
    "jvm": {"heap_gb": NUMBERS, "use_recommended_flags": bool, "extra_flags": LIST},
    "server": {"idle_shutdown_minutes": NUMBERS, "snapshot_every_minutes": NUMBERS,
               "keep_snapshots": int, "restart_every_hours": NUMBERS},
    "players": {"operators": LIST, "whitelist": LIST},
    "minecraft": {"version": str, "fabric_loader": str, "fabric_installer": str, "mods": LIST},
    "properties": dict,
}

# Set by this project because the Modal tunnel and the ./mc tool depend on them.
MANAGED_PROPERTIES = {
    "server-port": 25565, "server-ip": "",
    "enable-rcon": "false", "enable-query": "false", "management-server-enabled": "false",
}
# Everything a 26.4.1 server writes to server.properties, used to catch typos.
KNOWN_PROPERTIES = set("""
accepts-transfers allow-flight allowed-connection-ids broadcast-console-to-ops broadcast-rcon-to-ops
bug-report-link chat-spam-threshold-seconds command-spam-threshold-seconds difficulty
enable-code-of-conduct enable-jmx-monitoring enable-legacy-status enable-query enable-rcon
enable-status enforce-secure-profile enforce-whitelist entity-broadcast-range-percentage
force-gamemode function-permission-level gamemode generate-structures generator-settings hardcore
hide-online-players initial-disabled-packs initial-enabled-packs key-rotation-period-seconds
level-name level-seed level-type log-ips management-server-allowed-origins
management-server-enabled management-server-host management-server-port management-server-secret
management-server-tls-enabled management-server-tls-keystore management-server-tls-keystore-password
max-chained-neighbor-updates max-players max-tick-time max-world-size motd
network-compression-threshold online-mode op-permission-level pause-when-empty-seconds
player-idle-timeout prevent-proxy-connections query.port rate-limit rcon.password rcon.port
region-file-compression require-resource-pack resource-pack resource-pack-id resource-pack-prompt
resource-pack-sha1 server-ip server-port simulation-distance spawn-protection
status-contact-details status-heartbeat-interval sync-chunk-writes text-filtering-config
text-filtering-version use-native-transport view-distance white-list
""".split())
PLAYER_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")


def fail(message):
    raise SystemExit(f"config.yaml: {message}")


def warn(message):
    print(f"config.yaml warning: {message}")


def load_config(path=CONFIG_FILE):
    try:
        config = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        fail(f"not found at {path}")
    except yaml.YAMLError as error:
        fail(f"is not valid YAML\n{error}")
    if not isinstance(config, dict):
        fail("must be a list of settings")
    for key in config:
        if key not in SCHEMA:
            fail(f"unknown section '{key}' (allowed: {', '.join(SCHEMA)})")
    for key, expected in SCHEMA.items():
        if key not in config:
            fail(f"missing '{key}'")
        if isinstance(expected, dict):
            section = config[key]
            if not isinstance(section, dict):
                fail(f"'{key}' must contain settings")
            for name in section:
                if name not in expected:
                    fail(f"unknown setting '{key}.{name}' (allowed: {', '.join(expected)})")
            for name, types in expected.items():
                if name not in section:
                    fail(f"missing '{key}.{name}'")
                value = section[name]
                if not isinstance(value, types) or (isinstance(value, bool) and types is NUMBERS):
                    fail(f"'{key}.{name}' has the wrong kind of value: {value!r}")
        elif not isinstance(config[key], expected):
            fail(f"'{key}' has the wrong kind of value: {config[key]!r}")

    m, jvm, srv = config["modal"], config["jvm"], config["server"]
    if m["cpu"] < 0.125 or m["memory_gb"] < 1:
        fail("modal.cpu must be at least 0.125 and modal.memory_gb at least 1")
    if m["cpu_max"] < m["cpu"] or m["memory_max_gb"] < m["memory_gb"]:
        fail("modal.cpu_max and modal.memory_max_gb must be at least modal.cpu and modal.memory_gb")
    if not 1 <= jvm["heap_gb"] <= m["memory_gb"] - 2:
        fail("jvm.heap_gb must be at least 1 and leave 2 GB of modal.memory_gb for Java itself")
    for flag in jvm["extra_flags"] or []:
        if not isinstance(flag, str) or not flag.startswith("-"):
            fail(f"jvm.extra_flags: {flag!r} must be a Java option starting with '-'")
        if flag.startswith(("-Xmx", "-Xms")):
            fail(f"jvm.extra_flags: remove {flag!r} and set the memory with jvm.heap_gb instead")
    if not 1 <= srv["restart_every_hours"] <= 23.5:
        fail("server.restart_every_hours must be between 1 and 23.5 (Modal stops functions at 24h)")
    if srv["snapshot_every_minutes"] < 1 or srv["idle_shutdown_minutes"] < 1 or srv["keep_snapshots"] < 1:
        fail("server.snapshot_every_minutes, idle_shutdown_minutes and keep_snapshots must be at least 1")
    for group in ("operators", "whitelist"):
        for name in config["players"][group] or []:
            if not isinstance(name, str) or not PLAYER_NAME.fullmatch(name):
                fail(f"players.{group}: {name!r} is not a valid Minecraft username")
    for name in config["minecraft"]["mods"] or []:
        if not isinstance(name, str) or not name.startswith("https://") or not name.endswith(".jar") or "'" in name:
            fail(f"minecraft.mods: {name!r} must be an https:// link to a .jar file")

    for name, value in config["properties"].items():
        if name in MANAGED_PROPERTIES:
            fail(f"properties.{name} is set automatically (the Modal tunnel needs it); remove it")
        if name.startswith(("rcon.", "query.", "management-server-")):
            fail(f"properties.{name} has no effect here (rcon, query and the management server are off); remove it")
        if name not in KNOWN_PROPERTIES:
            warn(f"properties.{name} is not a known 26.4.1 setting; check the spelling")
        if isinstance(value, (dict, list)) or "\n" in str(value) or "=" in name:
            fail(f"properties.{name} must be a single value on one line")
    return config


def property_text(value):
    if isinstance(value, bool):
        return str(value).lower()
    return "" if value is None else str(value)


CONFIG = load_config()
ACCEPT_EULA = CONFIG["accept_eula"]
APP = CONFIG["modal"]["app_name"]  # also prefixes the Modal volume, dict and queue names
REGION = CONFIG["modal"]["region"]
CPU = (float(CONFIG["modal"]["cpu"]), float(CONFIG["modal"]["cpu_max"]))  # reserved, burst limit
MEMORY = (int(CONFIG["modal"]["memory_gb"] * 1024), int(CONFIG["modal"]["memory_max_gb"] * 1024))  # MiB
NONPREEMPTIBLE = CONFIG["modal"]["nonpreemptible"]
HEAP = f"{int(CONFIG['jvm']['heap_gb'] * 1024)}M"
IDLE_MINUTES = CONFIG["server"]["idle_shutdown_minutes"]
SNAPSHOT_MINUTES = CONFIG["server"]["snapshot_every_minutes"]
KEEP_SNAPSHOTS = CONFIG["server"]["keep_snapshots"]
MAX_SESSION_HOURS = CONFIG["server"]["restart_every_hours"]
OPERATORS = CONFIG["players"]["operators"] or []
WHITELIST = CONFIG["players"]["whitelist"] or []
MC_VERSION = CONFIG["minecraft"]["version"]
FABRIC_LOADER = CONFIG["minecraft"]["fabric_loader"]
FABRIC_INSTALLER = CONFIG["minecraft"]["fabric_installer"]
MODS = CONFIG["minecraft"]["mods"] or []
PROPERTIES = {name: property_text(value) for name, value in CONFIG["properties"].items()}
PROPERTIES.update({name: property_text(value) for name, value in MANAGED_PROPERTIES.items()})

# Aikar-style G1 tuning, as recommended by PaperMC for this Minecraft version.
RECOMMENDED_FLAGS = """
-XX:+UseCompactObjectHeaders -XX:+AlwaysPreTouch -XX:+DisableExplicitGC
-XX:+PerfDisableSharedMem -XX:+UnlockExperimentalVMOptions -XX:+UseG1GC
-XX:G1HeapRegionSize=8M -XX:G1MaxNewSizePercent=40 -XX:G1MixedGCCountTarget=4
-XX:G1MixedGCLiveThresholdPercent=90 -XX:G1NewSizePercent=30
-XX:G1RSetUpdatingPauseTimePercent=5 -XX:G1ReservePercent=20
-XX:InitiatingHeapOccupancyPercent=15 -XX:MaxTenuringThreshold=1 -XX:SurvivorRatio=32
""".split()
JVM_FLAGS = (RECOMMENDED_FLAGS if CONFIG["jvm"]["use_recommended_flags"] else []) + (CONFIG["jvm"]["extra_flags"] or [])

# ---------------------------------------------------------------- modal objects
FABRIC_URL = (
    f"https://meta.fabricmc.net/v2/versions/loader/"
    f"{MC_VERSION}/{FABRIC_LOADER}/{FABRIC_INSTALLER}/server/jar"
)
JRE_URL = "https://api.adoptium.net/v3/binary/latest/25/ga/linux/x64/jre/hotspot/normal/eclipse"

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("curl", "zstd", "ca-certificates")
    .uv_pip_install("pyyaml==6.0.2")
    .run_commands(
        f"mkdir -p /opt/java && curl -fsSL '{JRE_URL}' | tar xz -C /opt/java --strip-components=1",
        f"mkdir -p /opt/mc/mods && curl -fsSL -o /opt/mc/server.jar '{FABRIC_URL}'",
        *[f"cd /opt/mc/mods && curl -fsSLO '{url}'" for url in MODS],
        # First launch only downloads the game and libraries, then exits (no EULA file yet).
        "cd /opt/mc && /opt/java/bin/java -jar server.jar nogui; "
        "rm -rf eula.txt server.properties logs; ls versions libraries",
    )
    # Read at start-up, so editing config.yaml never rebuilds the image.
    .add_local_file(CONFIG_FILE, "/root/config.yaml")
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
    for name in OPERATORS:  # names were validated in load_config
        mc.console(f"op {name}")
    for name in WHITELIST:
        mc.console(f"whitelist add {name}")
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
    max_containers=1, single_use_containers=True, nonpreemptible=NONPREEMPTIBLE,
    volumes={"/vol": volume},
)
def serve(session: str):
    if not ACCEPT_EULA:
        raise RuntimeError("Set accept_eula: true in config.yaml to accept the Minecraft EULA")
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
