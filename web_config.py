"""Minimal web editor for config.json (podcast feeds, music_dir, albums, settings).

Runs a stdlib HTTP server in a daemon thread. One page, one form.
Each of the 12 rows per section is a knob position; an empty row is saved
as null so slot N always maps to knob position N.

Only podcasts, albums, music_dir and the SETTINGS keys are touched; every
other key in config.json is preserved. Writes are atomic and keep
config.json.bak. Feeds, albums and timeouts apply live; RESTART_SETTINGS are
read once at startup, so changing them shows a "restart required" banner with
a restart button (when running inside the player).

/log shows the tail of podcast.log (next to this file), or this process's
recent log lines if that file does not exist.
"""

import html
import json
import os
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs

from config import DEFAULTS, MAX_SLOTS, Config, ensure_config, validate
from music_manager import natural_sort_key
from utils import log, recent_log_lines

MAX_BODY_BYTES = 64 * 1024

# Settings the editor exposes.
SETTINGS = ("check_interval_hours", "debug_mode", "download_timeout", "rss_timeout")
# The subset the player reads only at startup (timeouts are read live from Config).
RESTART_SETTINGS = ("check_interval_hours", "debug_mode")
# Changes on every process start (os.execv keeps the PID), so the
# "restarting" page can tell the new process from the old one.
BOOT_ID = uuid.uuid4().hex
# Offered in the menu: divisors of 24, so checks stay evenly spaced on round
# clock hours. Any 1-24 is accepted, so a hand-edited value can be kept.
CHECK_INTERVALS = (1, 2, 3, 4, 6, 8, 12, 24)
TIMEOUT_RANGE = (1, 600)  # seconds

LOG_FILE = Path(__file__).resolve().parent / "podcast.log"
LOG_LINES = 500
LOG_TAIL_BYTES = 256 * 1024

CSS = """
body{font:15px/1.4 system-ui,sans-serif;max-width:820px;margin:1.5em auto;padding:0 1em;color:#222}
h1{font-size:1.3em}h2{font-size:1.05em;margin-top:1.6em}
table{width:100%;border-collapse:collapse}td{padding:2px 3px}
td.n{width:1.6em;color:#888;text-align:right}
input,select{width:100%;box-sizing:border-box;font:inherit;padding:3px}
.msg{padding:.5em .8em;margin:1em 0}.ok{background:#e6f4e6}.err{background:#fbe5e5}
.hint{color:#777;font-size:.9em}button{font:inherit;padding:.4em 1.6em;margin:1.5em 0}
.msg button{margin:.5em 0 0}nav{float:right;margin-top:.3em}
details{margin-top:1em}summary{cursor:pointer;color:#555}
label{display:block;margin:.5em 0}label input[inputmode=numeric]{width:6em}
label input[type=checkbox]{width:auto}select.short{width:auto}
textarea{width:100%;height:70vh;box-sizing:border-box;font:12px/1.35 ui-monospace,monospace;white-space:pre}
"""


def _slots(items: list) -> list:
    """Pad/trim a config list to exactly MAX_SLOTS entries (None = empty)."""
    items = list(items or [])[:MAX_SLOTS]
    return items + [None] * (MAX_SLOTS - len(items))


def _trim(items: list) -> list:
    """Drop trailing empty slots."""
    while items and items[-1] is None:
        items.pop()
    return items


def _settings(data: dict, keys: tuple = SETTINGS) -> dict:
    return {k: data.get(k, DEFAULTS[k]) for k in keys}


def read_log() -> tuple:
    """(source description, last LOG_LINES lines) from podcast.log or the in-memory buffer."""
    try:
        with open(LOG_FILE, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - LOG_TAIL_BYTES))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        if size > LOG_TAIL_BYTES:
            lines = lines[1:]  # first line is probably cut
        return str(LOG_FILE), lines[-LOG_LINES:]
    except FileNotFoundError:
        return f"recent lines from this process ({LOG_FILE.name} not found)", recent_log_lines()
    except OSError as ex:
        return f"recent lines from this process (cannot read {LOG_FILE.name}: {ex})", recent_log_lines()


def _list_folders(music_dir: str) -> list:
    try:
        return sorted(
            (d.name for d in Path(music_dir).expanduser().iterdir() if d.is_dir()),
            key=natural_sort_key,
        )
    except OSError:
        return []


class ConfigEditor:
    """Reads, validates and atomically writes config.json."""

    def __init__(self, config_path: str, on_saved: Optional[Callable] = None,
                 on_restart: Optional[Callable] = None):
        self.path = Path(config_path)
        self.on_saved = on_saved
        self.on_restart = on_restart
        self._lock = threading.Lock()
        # Settings as the running player loaded them (it reads them only at startup)
        try:
            self.applied_settings = _settings(self.load(), RESTART_SETTINGS)
        except (OSError, ValueError):
            self.applied_settings = None

    def restart_pending(self) -> bool:
        """True if config.json has settings the running player has not loaded yet."""
        if self.applied_settings is None:
            return False
        try:
            return _settings(self.load(), RESTART_SETTINGS) != self.applied_settings
        except (OSError, ValueError):
            return False

    def load(self) -> dict:
        with open(self.path) as f:
            return json.load(f)

    def form_values(self) -> dict:
        """Current config as the values the form shows."""
        data = self.load()
        return {
            "music_dir": data.get("music_dir", DEFAULTS["music_dir"]),
            "podcasts": [
                {"name": p.get("name", ""), "rss_url": p.get("rss_url", "")} if p else None
                for p in _slots(data.get("podcasts"))
            ],
            "albums": [
                {"folder": a.get("folder", ""), "name": a.get("name", "")} if a else None
                for a in _slots(data.get("albums"))
            ],
            "settings": _settings(data),
        }

    @staticmethod
    def parse_form(form: dict, current_settings: Optional[dict] = None) -> tuple:
        """Turn POSTed fields into (values, errors).

        A setting left at its current config.json value is kept as is, even if
        it is outside what the form allows, so a hand-edited value never blocks
        saving other changes.
        """

        def get(key):
            return form.get(key, [""])[0].strip()

        errors = []
        podcasts, albums = [], []
        for n in range(1, MAX_SLOTS + 1):
            name, url = get(f"p{n}_name"), get(f"p{n}_url")
            if not name and not url:
                podcasts.append(None)
                continue
            podcasts.append({"name": name, "rss_url": url})
            if not name:
                errors.append(f"Podcast {n}: name is missing")
            if not url.startswith(("http://", "https://")):
                errors.append(f"Podcast {n}: feed URL must start with http:// or https://")
        for n in range(1, MAX_SLOTS + 1):
            folder, aname = get(f"a{n}_folder"), get(f"a{n}_name")
            if not folder and not aname:
                albums.append(None)
                continue
            albums.append({"folder": folder, "name": aname})
            if not folder:
                errors.append(f"Album {n}: pick a folder")

        music_dir = get("music_dir")  # empty = use the default
        if not any(podcasts):
            errors.append("At least one podcast is required")

        settings = {"debug_mode": "debug_mode" in form}
        labels = {
            "check_interval_hours": "Check interval",
            "download_timeout": "Download timeout",
            "rss_timeout": "Feed timeout",
        }
        for key, label in labels.items():
            raw = get(key)
            if current_settings is not None and key in current_settings \
                    and raw == str(current_settings[key]):
                settings[key] = current_settings[key]
                continue
            try:
                value = int(raw)
            except ValueError:
                settings[key] = raw
                errors.append(f"{label} must be a whole number")
                continue
            settings[key] = value
            if key == "check_interval_hours":
                if not 1 <= value <= 24:
                    errors.append(f"{label} must be 1–24 hours")
            elif not TIMEOUT_RANGE[0] <= value <= TIMEOUT_RANGE[1]:
                errors.append(f"{label} must be {TIMEOUT_RANGE[0]}–{TIMEOUT_RANGE[1]} seconds")

        values = {"music_dir": music_dir, "podcasts": podcasts, "albums": albums, "settings": settings}
        return values, errors

    def save(self, values: dict):
        """Merge values into config.json and write it atomically."""
        with self._lock:
            data = self.load()
            if values["music_dir"]:
                data["music_dir"] = values["music_dir"]
            else:
                data.pop("music_dir", None)
            data["podcasts"] = _trim(list(values["podcasts"]))
            albums = []
            for a in values["albums"]:
                if a and not a["name"]:
                    a = {"folder": a["folder"]}  # name defaults to folder
                albums.append(a)
            # All slots empty -> [] so the player auto-discovers folders
            data["albums"] = _trim(albums)
            data.update(values["settings"])
            validate(data)

            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(text, encoding="utf-8")
            if self.path.exists():
                bak = self.path.with_suffix(".json.bak")
                bak.write_bytes(self.path.read_bytes())
            os.replace(tmp, self.path)

        log("INFO", "Config saved via web editor")
        if self.on_saved:
            self.on_saved()


def _e(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def _head(title: str) -> list:
    return [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>{_e(title)}</title><style>{CSS}</style></head><body>",
    ]


def render_page(values: dict, errors: list = None, saved: bool = False,
                restart_pending: bool = False, can_restart: bool = False) -> str:
    e = _e
    out = _head("KnobFM settings") + [
        "<nav><a href='/log'>Logs</a></nav><h1>KnobFM settings</h1>",
    ]
    if restart_pending:
        out.append(
            "<div class='msg ok'>" + ("Saved. Podcasts and albums are applied now. " if saved else "")
            + "Changed settings take effect after a restart."
        )
        if can_restart:
            out.append(
                "<form method='post' action='/restart'>"
                "<button type='submit'>Restart player</button></form>"
            )
        else:
            out.append(" Restart the player to apply them.")
        out.append("</div>")
    elif saved:
        out.append("<div class='msg ok'>Saved. Changes are applied now.</div>")
    if errors:
        items = "".join(f"<li>{e(x)}</li>" for x in errors)
        out.append(f"<div class='msg err'>Not saved:<ul>{items}</ul></div>")

    out.append("<form method='post' action='/'>")

    out.append("<h2>Podcasts</h2><table>")
    for n, p in enumerate(values["podcasts"], 1):
        p = p or {}
        out.append(
            f"<tr><td class='n'>{n}</td>"
            f"<td style='width:32%'><input name='p{n}_name' value='{e(p.get('name'))}' placeholder='Name'></td>"
            f"<td><input name='p{n}_url' value='{e(p.get('rss_url'))}' placeholder='Feed URL'></td></tr>"
        )
    out.append("</table>")

    music_dir = values["music_dir"]
    folders = _list_folders(music_dir or DEFAULTS["music_dir"])
    out.append("<h2>Music</h2>")
    out.append(
        f"<p>Music folder <input name='music_dir' value='{e(music_dir)}'></p>"
        "<p class='hint'>Leave empty to use the default (~/music). "
        "Save after changing the music folder to refresh the folder lists. "
        "Leave every album empty to use the first 12 folders alphabetically.</p>"
    )
    if not folders:
        out.append("<p class='msg err'>No subfolders found in the music folder.</p>")

    out.append("<table>")
    for n, a in enumerate(values["albums"], 1):
        a = a or {}
        current = a.get("folder", "")
        opts = ["<option value=''>(empty)</option>"]
        if current and current not in folders:
            opts.append(f"<option value='{e(current)}' selected>{e(current)} (missing)</option>")
        for f in folders:
            sel = " selected" if f == current else ""
            opts.append(f"<option value='{e(f)}'{sel}>{e(f)}</option>")
        out.append(
            f"<tr><td class='n'>{n}</td>"
            f"<td><select name='a{n}_folder'>{''.join(opts)}</select></td>"
            f"<td style='width:35%'><input name='a{n}_name' value='{e(a.get('name'))}' placeholder='Display name (optional)'></td></tr>"
        )
    out.append("</table>")

    st = values["settings"]
    interval = st["check_interval_hours"]
    opts = []
    for h in sorted({*CHECK_INTERVALS, interval} if isinstance(interval, int) else CHECK_INTERVALS):
        sel = " selected" if h == interval else ""
        opts.append(f"<option value='{h}'{sel}>{h} hour{'s' if h != 1 else ''}</option>")
    lo, hi = TIMEOUT_RANGE
    span = f"<span class='hint'>({lo}–{hi})</span>"
    checked = " checked" if st["debug_mode"] else ""
    out.append(
        "<h2>Settings</h2>"
        f"<label>Check for new episodes every <select class='short' name='check_interval_hours'>{''.join(opts)}</select></label>"
        "<p class='hint'>Checks run on the full hour. The check interval and debug logging take effect after a restart.</p>"
        f"<details{' open' if errors else ''}><summary>Advanced</summary>"
        f"<label><input type='checkbox' name='debug_mode'{checked}> Debug logging</label>"
        f"<label>Feed timeout <input type='text' inputmode='numeric' name='rss_timeout' value='{e(st['rss_timeout'])}'> seconds {span}</label>"
        f"<label>Download timeout <input type='text' inputmode='numeric' name='download_timeout' value='{e(st['download_timeout'])}'> seconds {span}</label>"
        "<p><a href='/log'>View logs</a></p>"
        "</details>"
    )

    out.append("<button type='submit'>Save</button></form></body></html>")
    return "".join(out)


# Copy via a selected textarea: navigator.clipboard only exists on HTTPS/localhost
COPY_JS = """
function copyLog(){var t=document.getElementById('log'),b=document.getElementById('copy');
t.focus();t.select();var ok=false;try{ok=document.execCommand('copy')}catch(e){}
if(!ok&&navigator.clipboard){navigator.clipboard.writeText(t.value);ok=true}
b.textContent=ok?'Copied':'Select all and copy manually';
setTimeout(function(){b.textContent='Copy all'},2000)}
var t=document.getElementById('log');t.scrollTop=t.scrollHeight;
"""


def render_log_page(source: str, lines: list) -> str:
    out = _head("KnobFM log") + [
        "<nav><a href='/'>Settings</a></nav><h1>KnobFM log</h1>",
        f"<p class='hint'>Last {len(lines)} lines of {_e(source)}. "
        "<a href='/log'>Refresh</a></p>",
        "<button id='copy' type='button' onclick='copyLog()' style='margin:0 0 .5em'>Copy all</button>",
        f"<textarea id='log' readonly wrap='off'>{_e(chr(10).join(lines))}</textarea>",
        f"<script>{COPY_JS}</script></body></html>",
    ]
    return "".join(out)


# Polls /boot until it answers with a different BOOT_ID: the old process may
# keep serving for a while (e.g. during a long RSS check) before it restarts.
RESTARTING_PAGE = "".join(_head("KnobFM restarting")) + """<h1>Restarting…</h1>
<p>This page reloads when the player is back.</p>
<script>
var old='%s';
function poll(){fetch('/boot',{cache:'no-store'}).then(function(r){return r.ok?r.text():old})
.then(function(t){if(t&&t!==old)location.href='/';else setTimeout(poll,2000)})
.catch(function(){setTimeout(poll,2000)})}
setTimeout(poll,2000);
</script></body></html>""" % BOOT_ID


def _make_handler(editor: ConfigEditor):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: str = "", headers: dict = None):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _page(self, values: dict, errors: list = None, saved: bool = False) -> str:
            return render_page(
                values, errors=errors, saved=saved,
                restart_pending=editor.restart_pending(),
                can_restart=editor.on_restart is not None,
            )

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/log":
                return self._send(200, render_log_page(*read_log()))
            if path == "/boot":
                return self._send(200, BOOT_ID)
            if path != "/":
                return self._send(404, "Not found")
            try:
                values = editor.form_values()
            except (OSError, ValueError) as ex:
                return self._send(500, f"Cannot read config: {html.escape(str(ex))}")
            self._send(200, self._page(values, saved=query == "saved=1"))

        def do_POST(self):
            if self.path == "/restart":
                if not editor.on_restart:
                    return self._send(404, "Not found")
                # A config the player can't load would leave it dead after restart
                try:
                    Config(str(editor.path))
                except Exception as ex:
                    return self._send(409, f"Not restarting, config.json is invalid: {html.escape(str(ex))}")
                log("INFO", "Restart requested via web editor")
                # Answer first: the restart tears down this server
                self._send(200, RESTARTING_PAGE)
                editor.on_restart()
                return
            if self.path != "/":
                return self._send(404, "Not found")
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                return self._send(413, "Too large")
            form = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
            try:
                current = _settings(editor.load())
            except (OSError, ValueError):
                current = None
            values, errors = editor.parse_form(form, current)
            if not errors:
                try:
                    editor.save(values)
                except (OSError, ValueError) as ex:
                    errors = [str(ex)]
            if errors:
                return self._send(400, self._page(values, errors=errors))
            self._send(303, headers={"Location": "/?saved=1"})

        def log_message(self, fmt, *args):
            log("DEBUG", f"web: {self.address_string()} {fmt % args}")

    return Handler


class WebConfigServer:
    """Background HTTP server for the config editor."""

    def __init__(self, port: int, config_path: str = "config.json",
                 on_saved: Optional[Callable] = None, on_restart: Optional[Callable] = None,
                 host: str = "0.0.0.0"):
        self.port = port
        self.host = host
        self.editor = ConfigEditor(config_path, on_saved, on_restart)
        self._server = None

    def start(self):
        if not self.port:
            log("INFO", "Web config editor disabled (web_port = 0)")
            return
        try:
            self._server = ThreadingHTTPServer((self.host, self.port), _make_handler(self.editor))
        except OSError as e:
            log("WARNING", f"Web config editor not started on port {self.port}: {e}")
            return
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True, name="web-config").start()
        log("INFO", f"Web config editor on http://{socket.gethostname()}.local:{self.port}/")

    @property
    def running_port(self) -> Optional[int]:
        """The port actually being served, or None if not running."""
        return self.port if self._server else None

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


if __name__ == "__main__":
    # Standalone: edit config.json without running the player.
    import time

    ensure_config()
    try:
        port = json.loads(Path("config.json").read_text()).get("web_port", DEFAULTS["web_port"])
    except (OSError, ValueError):
        port = DEFAULTS["web_port"]
    server = WebConfigServer(port)
    server.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
