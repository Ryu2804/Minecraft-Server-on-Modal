# Minecraft server on Modal

Run a Minecraft Java 26.4.1 server on [Modal](https://modal.com) and pay only while it is on.
It starts with one command and shuts itself down when nobody is playing.

- **Fast:** Fabric with [Lithium](https://modrinth.com/mod/lithium) and [FerriteCore](https://modrinth.com/mod/ferrite-core). Players join with a normal vanilla client.
- **Safe world:** the game runs on fast local disk and snapshots the world to a Modal Volume every 5 minutes and on shutdown. It keeps the last 12 snapshots and restores the newest readable one on start.
- **Cheap:** stops after 20 minutes with nobody online. With the defaults (2 cores reserved, burst to 4, 8 GiB RAM, region `jp`) it costs about **$0.28 per hour while running**. Modal's Starter plan includes $30 of credit a month.
- **Self-healing:** if Modal moves the container, the world is saved and the server comes back on its own. Sessions restart every 23 hours, because Modal functions are limited to 24.

## Requirements

- A Modal account, logged in locally (`pip install modal && modal setup`)
- [uv](https://docs.astral.sh/uv/), which runs `./mc` with its pinned dependencies
- Linux or macOS (on Windows, use WSL)

## Setup

1. Read the [Minecraft EULA](https://aka.ms/MinecraftEULA). If you accept it, set `accept_eula: true` in `config.yaml`.
2. Optionally change other settings in `config.yaml` (see [Configuration](#configuration)).
3. Start it:

```bash
./mc start
```

`./mc start` prints an address like `r489.modal.host:39159`. Add it in Minecraft under Multiplayer → Add Server.

## Configuration

Every setting lives in **`config.yaml`**, with a comment explaining each one. You never need to touch the Python code. After editing it, restart the server to apply the changes:

```bash
./mc stop
./mc start
```

`./mc start` uploads your config each time, so there is no separate deploy step. If a value is invalid, it tells you which setting is wrong and doesn't start.

| Section | What it controls |
|---|---|
| `accept_eula` | Must be `true` before the server will start |
| `modal` | Modal profile, app name, region, CPU, memory, and whether Modal may move the server (`nonpreemptible`) |
| `jvm` | Java heap size, the recommended garbage-collector flags, and your own extra Java options |
| `server` | Idle shutdown, how often the world is backed up, how many backups to keep, the daily restart |
| `players` | Operators (admins) and whitelisted players, applied on every start |
| `minecraft` | Minecraft version, Fabric versions and the list of server mods |
| `properties` | Every Minecraft [`server.properties`](https://minecraft.wiki/w/Server.properties) setting, grouped and commented: server list, who can join, gameplay, world generation, performance, chat, resource pack |

A few examples:

```yaml
players:
  operators: [Steve]       # Steve becomes an admin
  whitelist: [Steve, Alex] # only these two can join...

properties:
  white-list: true         # ...once the whitelist is on
  difficulty: peaceful     # peaceful, easy, normal or hard
  max-players: 10
```

```yaml
modal:
  region: eu-west          # host it near players in Europe
```

```yaml
modal:
  cpu: 3                   # a bigger machine for more players
  memory_gb: 12
jvm:
  heap_gb: 9               # keep it 2 GB below memory_gb
```

Values in `properties` are applied on every start, so set them here, not on the server. A few are managed for you and rejected if you add them: `server-port`, `server-ip`, rcon, query and the management server, because the Modal tunnel depends on them. If you misspell a property name, `./mc start` warns you. Changes to `minecraft` (version or mods) rebuild the server image, which takes a few minutes the first time.

## Commands

| Command | What it does |
|---|---|
| `./mc start` | Start the server and print its address |
| `./mc status` | Show status, address and player count |
| `./mc stop` | Save the world and shut down |
| `./mc cmd "op Steve"` | Run any server console command |
| `./mc logs` | Follow the server log |
| `./mc backup` | Download the newest world snapshot to `./backups` |
| `./mc deploy` | Upload changes without starting (`start` already does this) |

To use a Modal profile other than your active one, set `modal.profile` in `config.yaml`.

## Things to know

- **The address changes every time the server starts**, and also when Modal moves it or at the 23-hour restart. Modal assigns a random port to raw TCP tunnels. Check `./mc status` and share the new address.
- **Pick the region closest to your players** (`modal.region` in `config.yaml`). Raw TCP goes through Modal's nearest relay. In Asia that relay is in Tokyo, so `jp` gives lower ping than `ap-southeast`, even from Southeast Asia: about 100 ms versus 200 ms from Indonesia.
- **The server is public.** Anyone with the address can try to join. To restrict it, list players under `players.whitelist` and set `white-list: true` under `properties`.
- **Cracked or offline launchers** (TLauncher, Legacy Launcher) need `online-mode: false` under `properties`. Usernames are then not verified, so anyone can join as anyone, including an operator. Add an authentication mod such as [EasyAuth](https://modrinth.com/mod/easyauth) if you do this. Decide before the world is used: switching changes player UUIDs, so inventories and stats don't carry over.
- **At most 5 minutes of play can be lost** if the machine dies without warning. Lower `server.snapshot_every_minutes` to narrow that.

## Updating Minecraft or mods

Run `./mc backup` first. Then, in `config.yaml`, change `minecraft.version`, `minecraft.fabric_loader` and the `minecraft.mods` links (get versions built for the new release from Modrinth). Then run `./mc stop` and `./mc start`.

## How it works

`server.py` reads `config.yaml` and defines one Modal function, `serve`, that runs on a single container:

1. It restores the newest world snapshot from the Volume onto local disk. If snapshots exist but none can be read, it refuses to start, so it never silently creates a new world.
2. It opens a raw TCP tunnel to port 25565 and starts the server, then publishes the address to a Modal Dict.
3. It polls a Modal Queue for console commands from `./mc` and checks the player count every minute.
4. It snapshots the world with `save-off`, `save-all flush`, a `tar` and `zstd` archive, then `save-on`.
5. On idle, `./mc stop`, the 23-hour limit or a Modal interrupt, it stops the game cleanly and takes a final snapshot.

Not affiliated with Mojang, Microsoft or Modal.
