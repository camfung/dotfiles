---
tags:
  - homelab
  - tailscale
  - dashboard
  - service-discovery
---

# LAN Port Index

A self-hosted start page on `:8888` that indexes every service listening on the
host. Conforming services self-describe via a small spec file, so the index knows
what each port is serving without manual upkeep. Stdlib Python, no dependencies.

## Problem

- Many HTTP apps run on one box, reached over Tailscale
- The MagicDNS hostname is hard to remember
- Which app is on which port is hard to remember
- Want: one bookmark → a live index of every service

## How it works

- Dashboard listens on `:8888` (binds `0.0.0.0` → reachable over LAN + tailnet)
- Scans listening TCP ports from `/proc/net/tcp` + `tcp6` (no root)
- Probes each `http://127.0.0.1:<port>/.well-known/lanindex.json`
  - Valid spec → full metadata + health badge (`source: spec`)
  - HTTP but no spec → listed with its `<title>` (`source: unknown`)
  - Non-HTTP (SSH, DBs, …) → dropped as noise
- Merges a hand-maintained registry for things that can't self-describe
- Renders cards grouped by category, auto-refreshing every 15s

### Key trick: host inheritance

- Card links are built **client-side** from `window.location` —
  `http://<the-host-you-used>:<port><href>`
- Reach the dashboard via MagicDNS name, tailscale IP, or LAN IP — every link
  inherits that same host
- So you only ever remember the one `:8888` bookmark; everything else is relative

## Install

Canonical source lives in `~/dotfiles` and installs via the dotfiles installer:

- `scripts/lanindex.py` → symlinked to `~/.local/bin/lanindex`
- `config/systemd/lanindex.service` → symlinked to `~/.config/systemd/user/`
- `config/lanindex/registry.example.toml` → seeds `~/.config/lanindex/registry.toml`

```bash
~/dotfiles/install.sh          # full dotfiles install (includes lanindex)
```

Or, with the symlinks already in place, just enable the service:

```bash
systemctl --user daemon-reload
systemctl --user enable --now lanindex.service
```

Then:

```bash
systemctl --user status lanindex      # check
journalctl --user -u lanindex -f       # logs
loginctl enable-linger "$USER"         # keep running while logged out
```

Run manually instead: `lanindex --port 8888`

## Make a service conform

Serve this JSON at `/.well-known/lanindex.json` on the service's own port:

```json
{
  "schema": "lanindex/v1",
  "name": "Input Tracker",
  "description": "Keyboard/mouse activity charts",
  "category": "monitoring",
  "icon": "⌨️",
  "href": "/",
  "health": "/healthz",
  "tags": ["personal", "metrics"]
}
```

- Required: `schema`, `name`
- Optional: `description`, `category`, `icon` (emoji), `href` (landing path),
  `health` (path probed for a green/red dot), `tags`

### Drop-in handlers

stdlib `http.server`:

```python
LANINDEX = {"schema": "lanindex/v1", "name": "My App", "icon": "📊",
            "category": "tools", "href": "/"}

def do_GET(self):
    if self.path == "/.well-known/lanindex.json":
        body = json.dumps(LANINDEX).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return
    ...
```

Flask:

```python
@app.get("/.well-known/lanindex.json")
def lanindex():
    return {"schema": "lanindex/v1", "name": "My App", "icon": "📊",
            "category": "tools", "href": "/"}
```

FastAPI:

```python
@app.get("/.well-known/lanindex.json")
def lanindex():
    return {"schema": "lanindex/v1", "name": "My App", "icon": "📊",
            "category": "tools", "href": "/"}
```

## Registry — for non-conforming services

For services that can't self-describe (databases, raw file servers), declare them
in `~/.config/lanindex/registry.toml`. See `registry.example.toml`. A registry
entry overrides a spec if both exist; set `http = false` to show a service without
making it a clickable link.

```toml
[[service]]
port = 5432
name = "Postgres"
category = "data"
icon = "🐘"
http = false
```

## Start / restart services from the dashboard

The index remembers how each service was started, so a service that has exited can
be relaunched from the page.

### Learning commands
- Every scan, for each service **we own** with a readable command, the index records:
  - `argv` (from `/proc/<pid>/cmdline`)
  - working directory (`/proc/<pid>/cwd`)
  - name + port
- Keyed by port — the last command to own a port wins
- Persisted to `~/.config/lanindex/commands.json` (override with `$LANINDEX_COMMANDS`)
- Survives restarts, so the catalogue grows over time even for services now down

### Starting one
- Header has a **select box** of saved services + a `▶ Start` button
- Down services sort to the top; running ones are shown but disabled
- Pick one → `Start` → the stored command is spawned in its saved cwd, detached
  (`start_new_session`), then the page refreshes

### Safety
- `/api/start` takes only a **port**, never a command string
- It runs the *stored* argv for that port — a command previously observed running
  on this host, not arbitrary client input
- Refuses if the port is already listening (`409`) or unknown (`404`)
- Same trust model as `/api/kill`: no auth, so keep the bind restricted (see below)

### Endpoints
- `GET /api/saved` — learned commands + a `running` flag per port
- `POST /api/start` `{port}` — launch the stored command for that port

## Files

Canonical copies live in `~/dotfiles` (this dir is the design doc + original drop):

- `lanindex.py` → `~/dotfiles/scripts/lanindex.py` — the whole app
- `registry.example.toml` → `~/dotfiles/config/lanindex/registry.example.toml`
- `lanindex.service` → `~/dotfiles/config/systemd/lanindex.service` — systemd `--user` unit
- `~/.config/lanindex/commands.json` — auto-written catalogue of learned start commands (runtime state, not in dotfiles)
- install wiring → block in `~/dotfiles/install.sh`

## Notes & limits

- Binds `0.0.0.0`: anyone on your LAN or tailnet sees the index. That's the goal —
  restrict with a Tailscale ACL or `--bind` if you need to.
- Probes hit `/` and the spec path with `GET`; fine for normal web apps, but it does
  touch every listening HTTP port once per scan (cached 10s).
- Only finds services answering on `127.0.0.1`. A service bound solely to another
  interface won't be auto-detected — add it to the registry.
- Learned start commands capture `argv` + `cwd` only — **not** environment variables.
  A service that relied on an inherited shell env (exported vars, a sourced venv) may
  behave differently when relaunched. Absolute-path interpreters (e.g. a venv's
  `python`) reproduce fine; bare `python3 -m …` relies on the index's own `PATH`.
