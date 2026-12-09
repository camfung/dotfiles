#!/usr/bin/env python3
"""LAN Port Index — self-hosted service-discovery start page.

Scans listening TCP ports, probes each for a ``/.well-known/lanindex.json`` spec,
merges a hand-maintained TOML registry, and serves a dashboard on :8888. Card
links are built client-side from the host the browser used, so a single bookmark
reaches every service over Tailscale / LAN. Stdlib only — no dependencies.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import signal
import subprocess
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from time import monotonic, time

SPEC_PATH = "/.well-known/lanindex.json"
SCHEMA = "lanindex/v1"
DEFAULT_PORT = 8888
REGISTRY_FILE = Path(
    os.environ.get("LANINDEX_REGISTRY", Path.home() / ".config" / "lanindex" / "registry.toml")
)
COMMANDS_FILE = Path(
    os.environ.get("LANINDEX_COMMANDS", Path.home() / ".config" / "lanindex" / "commands.json")
)
CACHE_TTL = 10.0       # seconds the discovery result is reused
PROBE_TIMEOUT = 0.4    # seconds per port probe
MAX_PROBE_WORKERS = 24

# Any of these means "not a conforming HTTP service" — a probe must never crash
# discovery. BadStatusLine (e.g. an SSH banner) is an HTTPException, not OSError.
PROBE_ERRORS = (urllib.error.URLError, OSError, ValueError, http.client.HTTPException)

FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    b'<text y=".9em" font-size="90">\xf0\x9f\xa7\xad</text></svg>'
)

SELF_SPEC = {
    "schema": SCHEMA,
    "name": "LAN Port Index",
    "description": "Service-discovery start page",
    "category": "infra",
    "icon": "🧭",
    "href": "/",
}


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def _listening_sockets() -> dict[int, set[int]]:
    """Map each LISTEN-ing TCP port to the inode(s) of its socket(s)."""
    ports: dict[int, set[int]] = {}
    for proc in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc) as fh:
                next(fh)  # header
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != "0A":  # 0A == LISTEN
                        continue
                    port = int(parts[1].rsplit(":", 1)[1], 16)
                    ports.setdefault(port, set()).add(int(parts[9]))
        except (OSError, IndexError, ValueError):
            continue
    return ports


def _inode_to_pid() -> dict[int, int]:
    """Map socket inode -> owning pid by walking /proc/<pid>/fd symlinks.

    Best-effort: other users' fd dirs are unreadable without root, so those
    sockets simply resolve to no pid (no process info, no kill button)."""
    out: dict[int, int] = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            for fd in os.scandir(f"/proc/{pid}/fd"):
                try:
                    target = os.readlink(fd.path)
                except OSError:
                    continue
                if target.startswith("socket:["):
                    try:
                        out.setdefault(int(target[8:-1]), pid)
                    except ValueError:
                        continue
        except OSError:
            continue
    return out


_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


def _proc_info(pid: int) -> tuple[str | None, str | None, int | None, list[str] | None, str | None]:
    """(comm, cmdline, rss_bytes, argv, cwd) for a pid, best-effort.

    argv (NUL-split, unjoined) + cwd are what's needed to relaunch the process;
    cwd is only readable for our own processes, which is exactly the set we want
    to be able to restart."""
    base = Path("/proc") / str(pid)
    try:
        comm = (base / "comm").read_text().strip()
    except OSError:
        comm = None
    argv: list[str] | None = None
    cmdline: str | None = None
    try:
        parts = [a.decode("utf-8", "replace") for a in (base / "cmdline").read_bytes().split(b"\x00") if a]
        argv = parts or None
        cmdline = " ".join(parts) or None
    except OSError:
        pass
    try:
        # statm field 1 (0-indexed) is resident pages
        rss = int((base / "statm").read_text().split()[1]) * _PAGE_SIZE
    except (OSError, IndexError, ValueError):
        rss = None
    try:
        cwd = os.readlink(base / "cwd")
    except OSError:
        cwd = None
    return comm, cmdline, rss, argv, cwd


def _pid_for_port(port: int) -> int | None:
    """Fresh (uncached) resolution of which pid owns a listening port."""
    inodes = _listening_sockets().get(port, set())
    inode_pid = _inode_to_pid()
    return next((inode_pid[i] for i in inodes if i in inode_pid), None)


def _probe_spec(port: int) -> dict | None:
    """Return the parsed spec if the port serves a valid lanindex.json, else None."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{SPEC_PATH}", headers={"User-Agent": "lanindex"}
    )
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read(65_536).decode("utf-8", "replace"))
    except PROBE_ERRORS:
        return None
    if isinstance(data, dict) and data.get("name"):
        return data
    return None


def _http_title(port: int) -> str | None:
    """None => not reachable HTTP on loopback. "" => HTTP but no <title>."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"User-Agent": "lanindex"})
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
    except PROBE_ERRORS:
        return None
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    return m.group(1).strip() if m else ""


def _check_health(port: int, path: str) -> bool | None:
    if not path:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=PROBE_TIMEOUT) as r:
            return 200 <= r.status < 400
    except PROBE_ERRORS:
        return False


def _load_registry() -> dict[int, dict]:
    if not REGISTRY_FILE.exists():
        return {}
    try:
        with open(REGISTRY_FILE, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    out: dict[int, dict] = {}
    for entry in data.get("service", []):
        if isinstance(entry.get("port"), int):
            out[entry["port"]] = entry
    return out


def _resolve(port: int, reg: dict, inodes: set[int], inode_pid: dict[int, int]) -> dict | None:
    spec = _probe_spec(port)
    if spec:
        svc = {**spec, **reg, "source": "spec"}
    elif reg:
        svc = {**reg, "source": "registry"}
    else:
        title = _http_title(port)
        if title is None:  # non-HTTP / not on loopback → noise, drop it
            return None
        svc = {"name": title or f"Service :{port}", "source": "unknown"}

    clickable = bool(reg.get("http", True)) if reg else True
    href = svc.get("href", "/")
    pid = next((inode_pid[i] for i in inodes if i in inode_pid), None)
    comm, cmdline, rss, argv, cwd = (
        _proc_info(pid) if pid is not None else (None, None, None, None, None)
    )
    return {
        "port": port,
        "name": svc.get("name", f"Service :{port}"),
        "description": svc.get("description", ""),
        "category": svc.get("category", "other"),
        "icon": svc.get("icon", ""),
        "href": href if href.startswith("/") else "/" + href,
        "tags": svc.get("tags", []),
        "source": svc["source"],
        "clickable": clickable,
        "healthy": _check_health(port, svc.get("health", "")) if clickable else None,
        "pid": pid,
        "process": comm,
        "cmdline": cmdline,
        "rss": rss,
        "cmd": argv,
        "cwd": cwd,
    }


def discover(self_port: int) -> list[dict]:
    registry = _load_registry()
    sockets = _listening_sockets()
    inode_pid = _inode_to_pid()
    ports = sorted((set(sockets) | set(registry)) - {self_port})
    with ThreadPoolExecutor(max_workers=MAX_PROBE_WORKERS) as ex:
        results = list(
            ex.map(
                lambda p: _resolve(p, registry.get(p, {}), sockets.get(p, set()), inode_pid),
                ports,
            )
        )
    services = [s for s in results if s]
    STORE.learn(services)
    return services


class _Cache:
    def __init__(self) -> None:
        self._lock = Lock()
        self._data: list[dict] = []
        self._ts = 0.0

    def services(self, self_port: int) -> list[dict]:
        with self._lock:
            if self._data and monotonic() - self._ts < CACHE_TTL:
                return self._data
        data = discover(self_port)  # slow work outside the lock
        with self._lock:
            self._data, self._ts = data, monotonic()
        return data

    def invalidate(self) -> None:
        with self._lock:
            self._ts = 0.0


CACHE = _Cache()


# --------------------------------------------------------------------------- #
# Learned start commands
# --------------------------------------------------------------------------- #
class _CommandStore:
    """Remembers the argv + cwd of services seen running, so they can be
    relaunched from the dashboard after they exit.

    Learned automatically from ``/proc`` during discovery — only for processes
    we own (cwd is unreadable otherwise). Keyed by port; the last command to own
    a port wins. Persisted to JSON so the catalogue survives restarts."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()
        self._data = self._read()

    def _read(self) -> dict[str, dict]:
        try:
            with open(self._path, "rb") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {}
        svcs = data.get("services") if isinstance(data, dict) else None
        return svcs if isinstance(svcs, dict) else {}

    def _write(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"services": self._data}, indent=2))
        os.replace(tmp, self._path)  # atomic swap — never a half-written file

    def learn(self, services: list[dict]) -> None:
        """Upsert every launchable service (has argv + cwd). Writes only when the
        stored command actually changes, so a steady state costs no disk I/O."""
        changed = False
        with self._lock:
            for s in services:
                argv, cwd, port = s.get("cmd"), s.get("cwd"), s.get("port")
                if not argv or not cwd or port is None:
                    continue
                key = str(port)
                prev = self._data.get(key)
                name = s.get("name") or f"Service :{port}"
                if prev and prev.get("cmd") == argv and prev.get("cwd") == cwd and prev.get("name") == name:
                    prev["last_seen"] = int(time())
                    continue
                self._data[key] = {
                    "port": port,
                    "name": name,
                    "cmd": argv,
                    "cwd": cwd,
                    "saved_at": prev.get("saved_at", int(time())) if prev else int(time()),
                    "last_seen": int(time()),
                }
                changed = True
            if changed:
                self._write()

    def list(self, live_ports: set[int]) -> list[dict]:
        """Stored services, down ones first (those are the startable ones)."""
        with self._lock:
            items = list(self._data.values())
        out = [
            {
                "port": e["port"],
                "name": e.get("name", f"Service :{e['port']}"),
                "cmd": e.get("cmd", []),
                "cwd": e.get("cwd", ""),
                "last_seen": e.get("last_seen"),
                "running": e["port"] in live_ports,
            }
            for e in items
        ]
        out.sort(key=lambda x: (x["running"], x["name"].lower()))
        return out

    def get(self, port: int) -> dict | None:
        with self._lock:
            return self._data.get(str(port))


STORE = _CommandStore(COMMANDS_FILE)


# --------------------------------------------------------------------------- #
# Web server
# --------------------------------------------------------------------------- #
INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>LAN Port Index</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🧭</text></svg>">
  <link rel="apple-touch-icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🧭</text></svg>">
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body { font-family: -apple-system, system-ui, sans-serif; margin: 0;
           background: #0f1116; color: #eaeaf2; }
    header { padding: 24px 28px 8px; }
    h1 { font-size: 24px; margin: 0; font-weight: 600; }
    .host { color: #6b7088; font-size: 13px; margin-top: 4px; }
    .host code { color: #9bb4ff; }
    h2 { font-size: 12px; color: #8a8fa3; text-transform: uppercase;
         letter-spacing: 0.06em; margin: 24px 28px 10px; font-weight: 600; }
    .grid { display: grid; gap: 14px; padding: 0 28px;
            grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); }
    .card { position: relative; background: #181a23; border: 1px solid #262838;
            border-radius: 10px; transition: border-color .12s, background .12s; }
    .card:hover { border-color: #5b8def; background: #1c1f2b; }
    .card.dead { opacity: 0.55; }
    .card-link { display: flex; gap: 12px; align-items: flex-start; text-decoration: none;
                 color: inherit; padding: 14px 16px; }
    div.card-link { cursor: default; }
    .kill { position: absolute; top: 8px; right: 8px; width: 24px; height: 24px; padding: 0;
            font-size: 13px; line-height: 1; cursor: pointer; border-radius: 6px;
            background: #2a1416; color: #f87171; border: 1px solid #5a2226;
            opacity: 0.35; transition: opacity .12s, background .12s, color .12s; }
    .card:hover .kill { opacity: 1; }
    .kill:hover { background: #7a1f24; color: #fff; }
    .kill:disabled { opacity: 0.4; cursor: wait; }
    .icon { font-size: 26px; line-height: 1; flex: none; }
    .body { min-width: 0; flex: 1; }
    .name { font-size: 15px; font-weight: 600; display: flex; align-items: center; gap: 7px; }
    .desc { font-size: 12.5px; color: #a0a4b8; margin-top: 3px;
            overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .meta { font-size: 11px; color: #6b7088; margin-top: 7px; display: flex; gap: 8px; flex-wrap: wrap; }
    .port { color: #9bb4ff; font-variant-numeric: tabular-nums; }
    .proc { color: #8a8fa3; font-variant-numeric: tabular-nums; }
    .mem { color: #c8a14a; font-variant-numeric: tabular-nums; }
    .dot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
    .dot.up { background: #4ade80; } .dot.down { background: #f87171; } .dot.unk { background: #4b5066; }
    .src { border: 1px solid #2c2f40; border-radius: 4px; padding: 1px 5px; font-size: 10px;
           text-transform: uppercase; letter-spacing: .04em; }
    .src.spec { color: #4ade80; border-color: #244a33; }
    .src.registry { color: #9bb4ff; border-color: #283a5a; }
    .src.unknown { color: #c8a14a; border-color: #4a3f24; }
    .tag { background: #21243a; border-radius: 4px; padding: 1px 6px; }
    .empty { color: #6b7088; padding: 40px 28px; }
    footer { color: #4b5066; font-size: 11px; padding: 28px; }
    .launch { display: flex; gap: 8px; align-items: center; margin-top: 12px; flex-wrap: wrap; }
    .launch select { background: #181a23; color: #eaeaf2; border: 1px solid #262838;
                     border-radius: 7px; padding: 6px 10px; font: inherit; font-size: 13px;
                     max-width: 340px; }
    .launch select:disabled { opacity: .5; }
    #start-btn { background: #14301c; color: #4ade80; border: 1px solid #245a33;
                 border-radius: 7px; padding: 6px 13px; font: inherit; font-size: 13px;
                 cursor: pointer; transition: background .12s, color .12s; }
    #start-btn:hover:not(:disabled) { background: #1c5a2c; color: #fff; }
    #start-btn:disabled { opacity: .4; cursor: not-allowed; }
    #launch-msg { font-size: 12px; color: #8a8fa3; }
  </style>
</head>
<body>
  <header>
    <h1>🧭 LAN Port Index</h1>
    <div class="host">reachable as <code id="host">…</code> · <span id="count">scanning…</span></div>
    <div class="launch">
      <select id="svc-select" aria-label="Saved service to start"><option value="">loading…</option></select>
      <button id="start-btn" disabled>▶ Start</button>
      <span id="launch-msg"></span>
    </div>
  </header>
  <main id="main"><div class="empty">Scanning ports…</div></main>
  <footer>auto-refreshes every 15s · links inherit this host</footer>
  <script>
    const SRC_RANK = { spec: 0, registry: 1, unknown: 2 };
    function esc(s) { const d = document.createElement('div'); d.textContent = s ?? ''; return d.innerHTML; }
    function dotClass(h) { return h === true ? 'up' : h === false ? 'down' : 'unk'; }
    function fmtBytes(n) {
      if (!n) return '';
      const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0;
      while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
      return n.toFixed(n < 10 && i > 0 ? 1 : 0) + ' ' + u[i];
    }

    function card(s) {
      const url = `${location.protocol}//${location.hostname}:${s.port}${s.href}`;
      const tag = s.clickable ? 'a' : 'div';
      const attrs = s.clickable ? ` href="${esc(url)}"` : '';
      const tags = (s.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
      const proc = s.pid
        ? `<span class="proc" title="${esc(s.cmdline || '')}">${esc(s.process || '?')}·${s.pid}</span>`
        : '';
      const mem = s.rss
        ? `<span class="mem" title="resident memory (RSS)">${fmtBytes(s.rss)}</span>`
        : '';
      const kill = s.pid
        ? `<button class="kill" title="Kill ${esc(s.process || 'process')} (pid ${s.pid})"
             data-pid="${s.pid}" data-port="${s.port}"
             data-name="${esc(s.process || ('pid ' + s.pid))}">✕</button>`
        : '';
      return `<div class="card${s.clickable ? '' : ' dead'}">
        <${tag} class="card-link"${attrs}>
          <div class="icon">${esc(s.icon) || '📦'}</div>
          <div class="body">
            <div class="name"><span class="dot ${dotClass(s.healthy)}"></span>${esc(s.name)}</div>
            ${s.description ? `<div class="desc">${esc(s.description)}</div>` : ''}
            <div class="meta">
              <span class="port">:${s.port}</span>
              <span class="src ${esc(s.source)}">${esc(s.source)}</span>
              ${proc}
              ${mem}
              ${tags}
            </div>
          </div>
        </${tag}>
        ${kill}
      </div>`;
    }

    function render(services) {
      document.getElementById('host').textContent = location.host;
      document.getElementById('count').textContent =
        services.length + ' service' + (services.length === 1 ? '' : 's');
      const main = document.getElementById('main');
      if (!services.length) { main.innerHTML = '<div class="empty">No services found.</div>'; return; }
      const groups = {};
      for (const s of services) (groups[s.category] = groups[s.category] || []).push(s);
      const cats = Object.keys(groups).sort((a, b) => (a === 'other') - (b === 'other') || a.localeCompare(b));
      main.innerHTML = cats.map(cat => {
        const items = groups[cat].sort((a, b) =>
          (SRC_RANK[a.source] - SRC_RANK[b.source]) || a.name.localeCompare(b.name));
        return `<h2>${esc(cat)}</h2><div class="grid">${items.map(card).join('')}</div>`;
      }).join('');
    }

    async function refresh() {
      try {
        const r = await fetch('/api/services', { cache: 'no-store' });
        render(await r.json());
      } catch (e) { document.getElementById('count').textContent = 'scan failed'; }
    }

    async function kill(pid, port, name, btn) {
      if (!confirm(`Kill ${name} (pid ${pid}) on :${port}?\nSends SIGTERM.`)) return;
      btn.disabled = true;
      try {
        const r = await fetch('/api/kill', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ pid, port }),
        });
        if (!r.ok) {
          const e = await r.json().catch(() => ({}));
          alert('Kill failed: ' + (e.error || ('HTTP ' + r.status)));
        }
      } catch (e) {
        alert('Kill request failed: ' + e);
      } finally {
        setTimeout(refresh, 400);  // give the process a moment to exit
      }
    }

    document.getElementById('main').addEventListener('click', (e) => {
      const btn = e.target.closest('.kill');
      if (!btn) return;
      e.preventDefault();
      kill(Number(btn.dataset.pid), Number(btn.dataset.port), btn.dataset.name, btn);
    });

    function renderSaved(saved) {
      const sel = document.getElementById('svc-select');
      const startBtn = document.getElementById('start-btn');
      const startable = saved.filter(s => !s.running);
      if (!saved.length) {
        sel.innerHTML = '<option value="">no saved services yet</option>';
        sel.disabled = true; startBtn.disabled = true;
        return;
      }
      const prev = sel.value;
      sel.disabled = false;
      sel.innerHTML = saved.map(s =>
        `<option value="${s.port}"${s.running ? ' disabled' : ''}>` +
        `${esc(s.name)} :${s.port}${s.running ? ' · running' : ''}</option>`).join('');
      if (prev && saved.some(s => String(s.port) === prev && !s.running)) sel.value = prev;
      else if (startable.length) sel.value = String(startable[0].port);
      startBtn.disabled = !startable.length;
    }

    async function refreshSaved() {
      try {
        const r = await fetch('/api/saved', { cache: 'no-store' });
        renderSaved(await r.json());
      } catch (e) { /* keep last-known select contents */ }
    }

    async function startSelected() {
      const sel = document.getElementById('svc-select');
      const startBtn = document.getElementById('start-btn');
      const msg = document.getElementById('launch-msg');
      const port = Number(sel.value);
      if (!port) return;
      startBtn.disabled = true; msg.textContent = 'starting…';
      try {
        const r = await fetch('/api/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ port }),
        });
        if (r.ok) { msg.textContent = 'started :' + port; }
        else {
          const e = await r.json().catch(() => ({}));
          msg.textContent = 'failed: ' + (e.error || ('HTTP ' + r.status));
        }
      } catch (e) {
        msg.textContent = 'request failed';
      } finally {
        setTimeout(() => { refresh(); refreshSaved(); }, 1200);
        setTimeout(() => { msg.textContent = ''; }, 4000);
      }
    }

    document.getElementById('start-btn').addEventListener('click', startSelected);

    refresh(); refreshSaved();
    setInterval(() => { refresh(); refreshSaved(); }, 15000);
  </script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "lanindex"
    self_port = DEFAULT_PORT

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/api/services":
            body = json.dumps(CACHE.services(self.self_port)).encode()
            self._send(200, body, "application/json")
        elif path == "/api/saved":
            live = set(_listening_sockets()) - {self.self_port}
            self._send(200, json.dumps(STORE.list(live)).encode(), "application/json")
        elif path == "/favicon.ico":
            self._send(200, FAVICON_SVG, "image/svg+xml")
        elif path == SPEC_PATH:
            self._send(200, json.dumps(SELF_SPEC).encode(), "application/json")
        elif path == "/healthz":
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/kill":
            self._handle_kill()
        elif path == "/api/start":
            self._handle_start()
        else:
            self._send(404, b"not found", "text/plain")

    def _handle_kill(self) -> None:
        def fail(status: int, msg: str) -> None:
            self._send(status, json.dumps({"error": msg}).encode(), "application/json")

        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            pid = int(payload["pid"])
            port = int(payload["port"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return fail(400, "expected JSON {pid, port}")

        # Only kill a pid that still owns the named listening port. Guards against
        # PID reuse (the port may have changed owner since the page rendered) and
        # against using this endpoint to kill arbitrary unrelated processes.
        current = _pid_for_port(port)
        if current != pid:
            return fail(409, f"pid {pid} no longer owns :{port} (now {current})")

        sig = signal.SIGKILL if payload.get("force") else signal.SIGTERM
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass  # already gone — treat as success
        except PermissionError:
            return fail(403, "permission denied (process owned by another user)")

        CACHE.invalidate()
        self._send(200, json.dumps({"ok": True, "pid": pid, "signal": sig.name}).encode(),
                   "application/json")

    def _handle_start(self) -> None:
        def fail(status: int, msg: str) -> None:
            self._send(status, json.dumps({"error": msg}).encode(), "application/json")

        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            port = int(payload["port"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return fail(400, "expected JSON {port}")

        # Launch only a *stored* command, never a client-supplied one: the client
        # picks a port, the argv comes from what we learned running on this host.
        entry = STORE.get(port)
        if not entry or not entry.get("cmd"):
            return fail(404, f"no saved command for :{port}")
        if _pid_for_port(port) is not None:
            return fail(409, f":{port} is already running")

        try:
            subprocess.Popen(
                entry["cmd"],
                cwd=entry.get("cwd") or None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # detach — survives the index restarting
            )
        except (OSError, ValueError) as e:
            return fail(500, f"launch failed: {e}")

        CACHE.invalidate()
        self._send(200, json.dumps({"ok": True, "port": port}).encode(), "application/json")

    def log_message(self, format: str, *args) -> None:  # silence per-request logging
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="LAN service-discovery start page")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--bind", default="0.0.0.0", help="bind address (0.0.0.0 = LAN + tailnet)")
    args = ap.parse_args()

    Handler.self_port = args.port
    httpd = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"LAN Port Index on http://{args.bind}:{args.port}  (registry: {REGISTRY_FILE})")
    if args.bind not in ("127.0.0.1", "::1", "localhost"):
        print(f"  WARNING: /api/kill and /api/start are reachable by anyone who can reach "
              f"{args.bind}:{args.port} — no auth. /api/start only launches previously-learned "
              "commands, but restrict the bind address or front it with a tailnet/firewall.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
