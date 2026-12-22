"""
Playlist Hotkey
Press a key anywhere in Windows and the song Spotify is playing right now is
added to the playlist you picked.

Sections:  settings -> Spotify -> global hotkey -> window
"""
import base64
import ctypes
import hashlib
import io
import json
import os
import queue
import secrets
import ssl
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageOps, ImageTk

APP = "Playlist Hotkey"
WINDOWS = sys.platform == "win32"

# ----------------------------------------------------------------- settings

CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home() / ".config") / "PlaylistHotkey"
CONFIG_FILE = CONFIG_DIR / "config.json"
DEFAULTS = {
    "client_id": "",
    "refresh_token": "",
    "playlist_id": "",
    "playlist_name": "",
    "hotkey": {"mods": ["Ctrl", "Alt"], "vk": 0x53},  # Ctrl + Alt + S
    "skip_duplicates": True,
    "sound": True,
}


class Config(dict):
    def __init__(self):
        super().__init__(json.loads(json.dumps(DEFAULTS)))
        self._lock = threading.Lock()
        try:
            saved = json.loads(CONFIG_FILE.read_text("utf-8"))
            self.update({k: v for k, v in saved.items() if k in DEFAULTS})
        except (OSError, ValueError, AttributeError):
            pass

    def save(self, **changes):
        with self._lock:
            self.update(changes)
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            tmp = CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self, indent=2), "utf-8")
            tmp.replace(CONFIG_FILE)


# ------------------------------------------------------------------ Spotify

API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com"
PORT = 8888
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
SCOPES = ("user-read-currently-playing playlist-read-private "
          "playlist-read-collaborative playlist-modify-public playlist-modify-private")


class SpotifyError(Exception):
    """Message is always something we can show to the user."""


class SignInNeeded(SpotifyError):
    pass


# Built once: loading Windows' certificates for every request is slow
WEB = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def http(method, url, headers=None, body=None):
    """Returns (status, headers, bytes). Only raises when there is no reply."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with WEB.open(req, timeout=15) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()
    except OSError as e:
        raise SpotifyError("Can't reach Spotify. Check your internet connection.") from e


def as_json(raw):
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


class Spotify:
    def __init__(self, cfg):
        self.cfg = cfg
        self.token, self.expires = "", 0
        self.auth_lock = threading.Lock()
        self.scan_lock = threading.Lock()
        self.contents = {}  # playlist id -> (snapshot id, set of song uris)

    # -- signing in (Authorization Code with PKCE, so no client secret) --

    def sign_in(self, client_id, cancel):
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        reply = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                ok = url.path == "/callback" and q.get("state") == state
                if ok:
                    reply.update(q)
                done = ok and "code" in q
                self.send_response(200 if ok else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                msg = "You're connected" if done else "Sign-in didn't finish"
                self.wfile.write(
                    f"<title>{APP}</title><body style='background:#14121A;color:#F3EFF8;"
                    "font:18px Segoe UI,sans-serif;display:grid;place-content:center;"
                    f"height:90vh;text-align:center'><h1>{msg}</h1>"
                    f"<p>You can close this tab and go back to {APP}.</p>".encode())

            def log_message(self, *_):
                pass

        try:
            server = HTTPServer(("127.0.0.1", PORT), Handler)
        except OSError:  # port busy; Spotify accepts any loopback port with PKCE
            server = HTTPServer(("127.0.0.1", 0), Handler)
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        with server:
            webbrowser.open(f"{ACCOUNTS}/authorize?" + urllib.parse.urlencode({
                "client_id": client_id, "response_type": "code",
                "redirect_uri": redirect, "scope": SCOPES, "state": state,
                "code_challenge_method": "S256", "code_challenge": challenge}))
            server.timeout = 0.5
            deadline = time.time() + 300
            while not reply:
                if cancel.is_set():
                    raise SpotifyError("Sign-in cancelled.")
                if time.time() > deadline:
                    raise SpotifyError("Sign-in timed out. Try again.")
                server.handle_request()
        if "code" not in reply:
            raise SpotifyError("Spotify sign-in was declined.")
        with self.auth_lock:
            self._get_token(client_id, grant_type="authorization_code",
                            code=reply["code"], redirect_uri=redirect,
                            code_verifier=verifier)

    def _get_token(self, client_id, **form):
        body = urllib.parse.urlencode({"client_id": client_id, **form}).encode()
        status, _, raw = http("POST", f"{ACCOUNTS}/api/token", {
            "Content-Type": "application/x-www-form-urlencoded"}, body)
        data = as_json(raw)
        if status in (400, 401):
            if data.get("error") == "invalid_client":
                raise SignInNeeded("Spotify doesn't recognise that Client ID.")
            raise SignInNeeded("Your Spotify sign-in expired. Connect again.")
        if status != 200:
            raise SpotifyError(f"Spotify is having trouble (error {status}). Try again.")
        self.token = data["access_token"]
        self.expires = time.time() + data.get("expires_in", 3600) - 60
        self.cfg.save(client_id=client_id,
                      refresh_token=data.get("refresh_token") or self.cfg["refresh_token"])

    def _fresh_token(self, rejected=None):
        with self.auth_lock:
            if self.token == rejected or time.time() >= self.expires:
                if not self.cfg["refresh_token"]:
                    raise SignInNeeded("Connect Spotify first.")
                self._get_token(self.cfg["client_id"], grant_type="refresh_token",
                                refresh_token=self.cfg["refresh_token"])
            return self.token

    def sign_out(self):
        with self.auth_lock:
            self.token, self.expires = "", 0
            self.contents.clear()
            self.cfg.save(refresh_token="", playlist_id="", playlist_name="")

    # -- requests --

    def call(self, method, path, params=None, body=None):
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        rejected = None
        for attempt in range(3):
            token = self._fresh_token(rejected)
            status, headers, raw = http(method, url, {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"}, data)
            if status == 401 and attempt < 2:
                rejected = token
                continue
            if status == 429:
                try:
                    wait = int(headers.get("Retry-After", 5))
                except ValueError:
                    wait = 5
                if wait <= 5 and attempt < 2:
                    time.sleep(wait)
                    continue
                raise SpotifyError(f"Spotify asked us to slow down. Try again in {wait} seconds.")
            break
        if status == 204:
            return None
        if 200 <= status < 300:
            return as_json(raw)
        if status == 401:
            raise SignInNeeded("Your Spotify sign-in expired. Connect again.")
        if status == 403:
            raise SpotifyError("Spotify refused that. Check the playlist is yours and that your "
                               "Spotify app is allowed to use this account.")
        if status == 404:
            raise SpotifyError("Spotify can't find that playlist any more.")
        raise SpotifyError(f"Spotify is having trouble (error {status}). Try again.")

    # -- what the app needs --

    def now_playing(self):
        """The current song as a dict, or None when nothing is playing."""
        data = self.call("GET", "/me/player/currently-playing",
                         {"additional_types": "track,episode"})
        item = (data or {}).get("item")
        if not item:
            return None
        # linked_from is the original song when Spotify swaps in a regional copy
        uri = (item.get("linked_from") or {}).get("uri") or item["uri"]
        artists = ", ".join(a["name"] for a in item.get("artists", []))
        album = item.get("album") or item.get("show") or {}
        return {"uri": uri, "title": item["name"],
                "artist": artists or album.get("name", ""),
                "art": pick_image(album.get("images") or item.get("images"), 200),
                "playing": data.get("is_playing", True)}

    def playlists(self):
        """Every playlist this account can add to."""
        me = self.call("GET", "/me")["id"]
        found, offset = [], 0
        while True:
            page = self.call("GET", "/me/playlists", {"limit": 50, "offset": offset})
            for p in page["items"]:
                if p and (p["owner"]["id"] == me or p.get("collaborative")):
                    count = (p.get("items") or p.get("tracks") or {}).get("total")
                    found.append({"id": p["id"], "name": p["name"] or "Untitled playlist",
                                  "count": count, "art": pick_image(p.get("images"), 80)})
            offset += 50
            if not page.get("next"):
                return found

    def songs_in(self, playlist_id):
        """Set of song uris in a playlist. Only re-read when the playlist changed."""
        with self.scan_lock:
            path = f"/playlists/{playlist_id}"
            snapshot = self.call("GET", path, {"fields": "snapshot_id"})["snapshot_id"]
            known = self.contents.get(playlist_id)
            if known and known[0] == snapshot:
                return known[1]
            uris, offset = set(), 0
            while True:
                page = self.call("GET", path + "/items", {
                    "limit": 50, "offset": offset,
                    "fields": "next,items(item(uri),track(uri))"})
                for row in page.get("items", []):
                    song = row.get("item") or row.get("track") or {}
                    uris.add(song.get("uri"))
                offset += 50
                if not page.get("next"):
                    break
            self.contents[playlist_id] = (snapshot, uris)
            return uris

    def add_current(self, playlist_id, skip_duplicates):
        """Returns ("added" | "duplicate", song)."""
        song = self.now_playing()
        if not song:
            raise SpotifyError("Nothing is playing on Spotify right now.")
        if song["uri"].startswith("spotify:local:"):
            raise SpotifyError("That's a local file. Spotify doesn't let apps add those.")
        if skip_duplicates and song["uri"] in self.songs_in(playlist_id):
            return "duplicate", song
        done = self.call("POST", f"/playlists/{playlist_id}/items", body={"uris": [song["uri"]]})
        if playlist_id in self.contents:
            uris = self.contents[playlist_id][1] | {song["uri"]}
            self.contents[playlist_id] = ((done or {}).get("snapshot_id"), uris)
        return "added", song


def pick_image(images, size):
    """Smallest picture that is at least `size` wide."""
    if not images:
        return None
    big = [i for i in images if (i.get("width") or 0) >= size]
    return (min(big, key=lambda i: i["width"]) if big else images[0])["url"]


# ------------------------------------------------------------ global hotkey

MODS = {"Ctrl": (0x0002, (0x11,)), "Alt": (0x0001, (0x12,)),
        "Shift": (0x0004, (0x10,)), "Win": (0x0008, (0x5B, 0x5C))}
MOD_VKS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, *range(0xA0, 0xA6)}
VK_ESCAPE, VK_F12 = 0x1B, 0x7B
MOUSE = (0x04, 0x05, 0x06)  # middle, back and forward buttons
KEY_NAMES = {
    0x04: "Middle Click", 0x05: "Mouse 4", 0x06: "Mouse 5",
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x20: "Space",
    0x21: "Page Up", 0x22: "Page Down", 0x23: "End", 0x24: "Home", 0x25: "Left",
    0x26: "Up", 0x27: "Right", 0x28: "Down", 0x2C: "Print Screen", 0x2D: "Insert",
    0x2E: "Delete", 0x6A: "Num *", 0x6B: "Num +", 0x6D: "Num -", 0x6E: "Num .",
    0x6F: "Num /", 0x90: "Num Lock", 0x91: "Scroll Lock", 0xAD: "Mute",
    0xAE: "Volume Down", 0xAF: "Volume Up", 0xB0: "Next Track", 0xB1: "Previous Track",
    0xB2: "Stop", 0xB3: "Play/Pause", 0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-",
    0xBE: ".", 0xBF: "/", 0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
    **{0x70 + i: f"F{i + 1}" for i in range(24)},
    **{0x60 + i: f"Num {i}" for i in range(10)},
    **{c: chr(c) for c in (*range(0x30, 0x3A), *range(0x41, 0x5B))},
}
# Keys that are fine alone. Anything else would stop you typing that character.
SOLO_OK = {0x13, 0x91, 0xC0, *range(0x21, 0x25), 0x2C, 0x2D, *MOUSE, *range(0x60, 0x70), *range(0x70, 0x88), *range(0xAD, 0xB8)}


# One-click choices shown under the hotkey: (label, virtual key)
QUICK_PICKS = (("Mouse 4", 0x05), ("Mouse 5", 0x06), ("Middle", 0x04), ("F8", 0x77), ("F9", 0x78))


def key_name(vk):
    return KEY_NAMES.get(vk, f"Key {vk}")


def is_down(vk):
    return bool(WINDOWS and ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


def mods_down():
    return [m for m, (_, vks) in MODS.items() if any(is_down(v) for v in vks)]


class GlobalHotkey:
    """Calls on_press when the chosen combination is pressed in any program.

    Keys use Windows' RegisterHotKey. That can't do mouse buttons, so for those
    we check the button about 60 times a second. Unlike a mouse hook, this can't add
    any lag to the pointer.
    """

    WM_HOTKEY, WM_QUIT, NOREPEAT = 0x0312, 0x0012, 0x4000

    def __init__(self, on_press):
        self.on_press = on_press
        self.thread, self.tid = None, 0
        self.stop = None  # set while watching a mouse button

    def set(self, mods, vk):
        """True when Windows gave us the combination."""
        self.clear()
        if not WINDOWS:
            return False
        if vk in MOUSE:
            self.stop = threading.Event()
            threading.Thread(target=self._watch_mouse, daemon=True,
                             args=(mods, vk, self.stop)).start()
            return True
        ready, result = threading.Event(), {}
        self.thread = threading.Thread(target=self._listen, daemon=True,
                                       args=(mods, vk, ready, result))
        self.thread.start()
        ready.wait(3)
        return result.get("ok", False)

    def clear(self):
        if self.stop:
            self.stop.set()
            self.stop = None
        if self.thread and self.thread.is_alive():
            ctypes.windll.user32.PostThreadMessageW(self.tid, self.WM_QUIT, 0, 0)
            self.thread.join(2)
        self.thread = None

    def _watch_mouse(self, mods, vk, stop):
        was_down = True  # a button held while choosing it must be let go first
        while not stop.wait(0.015):
            down = is_down(vk)
            if down and not was_down and set(mods_down()) == set(mods):
                self.on_press()
            was_down = down

    def _listen(self, mods, vk, ready, result):
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # creates the message queue
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        flags = self.NOREPEAT
        for m in mods:
            flags |= MODS[m][0]
        result["ok"] = bool(user32.RegisterHotKey(None, 1, flags, vk))
        ready.set()
        if not result["ok"]:
            return
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY:
                    self.on_press()
        finally:
            user32.UnregisterHotKey(None, 1)


def read_combo(event):
    """(mods, virtual key) for a Tk key press."""
    if WINDOWS:
        return mods_down(), event.keycode
    mods = [m for m, bit in (("Ctrl", 4), ("Alt", 8), ("Shift", 1)) if event.state & bit]
    names = {v.lower(): k for k, v in KEY_NAMES.items()}
    names["escape"] = VK_ESCAPE
    return mods, names.get(event.keysym.lower(), 0x10)


# ------------------------------------------------------------------- window

BG, CARD, RAISED, LINE = "#14121A", "#1E1B27", "#2B2738", "#3A3549"
TEXT, MUTED = "#F3EFF8", "#A79FB8"
ACCENT, ACCENT_HI, ON_ACCENT = "#FF7A59", "#FF9479", "#22100A"
GOOD, WARN = "#7FD6A4", "#FFC46B"
ROWS = 20  # playlists drawn at once; search reaches the rest


def font(size, bold=False):
    return ctk.CTkFont("Segoe UI", size, "bold" if bold else "normal")


def rounded(img, size, radius, behind):
    """Square crop with rounded corners, painted on its background colour."""
    s = size * 2
    img = ImageOps.fit(img.convert("RGB"), (s, s))
    mask = Image.new("L", (s * 2, s * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s * 2 - 1, s * 2 - 1), radius * 4, fill=255)
    out = Image.new("RGB", (s, s), behind)
    out.paste(img, (0, 0), mask.resize((s, s), Image.LANCZOS))
    return out


def blank_art(size, behind):
    """Placeholder cover: three bars, like a paused equaliser."""
    img = Image.new("RGB", (160, 160), RAISED)
    d = ImageDraw.Draw(img)
    for x, h in ((50, 34), (75, 58), (100, 24)):
        d.rounded_rectangle((x, 80 - h // 2, x + 10, 80 + h // 2), 5, fill=MUTED)
    return rounded(img, size, 8, behind)


def app_icon():
    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((8, 8, 248, 248), 56, fill=ACCENT)
    d.rounded_rectangle((114, 66, 142, 190), 14, fill=ON_ACCENT)
    d.rounded_rectangle((66, 114, 190, 142), 14, fill=ON_ACCENT)
    return img


class Overlay:
    """Card at the top right of the screen: cover, song and what happened.

    It floats over other windows, never takes focus and lets clicks through.
    """

    SHOW_MS, FADE_STEPS = 3000, 10

    def __init__(self, root):
        self.root = root
        self.k = k = ctk.ScalingTracker.get_window_scaling(root)
        self.px = lambda n: int(n * k)
        self.timer = None
        self.photo = None  # Tk drops pictures nobody holds on to
        self.token = 0     # which message is on screen, so late covers are ignored
        w = self.win = tk.Toplevel(root, bg=LINE)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        body = tk.Frame(w, bg=CARD)
        body.pack(fill="both", expand=True, padx=1, pady=1)
        self.pic = tk.Label(body, bg=CARD, bd=0)
        self.pic.pack(side="left", padx=(self.px(12), 0), pady=self.px(12))
        box = tk.Frame(body, bg=CARD)
        box.pack(side="left", fill="x", expand=True, padx=self.px(14), pady=self.px(10))

        def label(size, colour, weight="normal"):
            x = tk.Label(box, bg=CARD, fg=colour, anchor="w", justify="left", pady=0,
                         font=("Segoe UI", -self.px(size), weight), wraplength=self.px(250))
            x.pack(fill="x")
            return x
        self.head = label(13, GOOD, "bold")
        self.title = label(16, TEXT, "bold")
        self.sub = label(13, MUTED)

    def show(self, head, title, sub, colour, art=None):
        """Put a message up. Returns a token for set_art()."""
        self.token += 1
        self.head.configure(text=head, fg=colour)
        self.title.configure(text=title)
        self.sub.configure(text=sub)
        if sub:
            self.sub.pack(fill="x")
        else:
            self.sub.pack_forget()
        self.set_art(self.token, art or blank_art(60, CARD))
        if self.timer:
            self.root.after_cancel(self.timer)
        w = self.win
        w.update_idletasks()
        width, height = self.px(360), w.winfo_reqheight()
        self.x = w.winfo_screenwidth() - width - self.px(24)
        self.y = self.px(24)
        w.geometry(f"{width}x{height}+{self.x}+{self.y}")
        w.attributes("-alpha", 0.0)
        w.deiconify()
        self.float_on_top()
        self.fade(1, 1)
        return self.token

    def set_art(self, token, img):
        if token == self.token:
            size = self.px(60)
            self.photo = ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS))
            self.pic.configure(image=self.photo)

    def fade(self, step, way):
        """way 1 fades and slides in, way -1 fades out."""
        amount = step / self.FADE_STEPS
        self.win.attributes("-alpha", 0.97 * amount)
        if way > 0:
            slide = int(self.px(14) * (1 - amount) ** 2)
            self.win.geometry(f"+{self.x}+{self.y - slide}")
        if way > 0 and step == self.FADE_STEPS:
            self.timer = self.root.after(self.SHOW_MS, self.fade, step - 1, -1)
        elif step <= 0:
            self.timer = None
            self.win.withdraw()
        else:
            self.timer = self.root.after(15, self.fade, step + way, way)

    def float_on_top(self):
        self.win.attributes("-topmost", True)
        if not WINDOWS:
            self.win.lift()
            return
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self.win.update_idletasks()
        hwnd = wintypes.HWND(user32.GetParent(self.win.winfo_id()) or self.win.winfo_id())
        # LAYERED | TRANSPARENT (click-through) | TOOLWINDOW | NOACTIVATE
        style = user32.GetWindowLongW(hwnd, -20) | 0x80000 | 0x20 | 0x80 | 0x08000000
        user32.SetWindowLongW(hwnd, -20, style)
        # HWND_TOPMOST with NOSIZE | NOMOVE | NOACTIVATE | SHOWWINDOW
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10 | 0x40)
        try:  # rounded corners on Windows 11; Windows 10 ignores this
            corner = ctypes.c_int(2)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), 4)
        except OSError:
            pass


class Row(ctk.CTkFrame):
    """One playlist in the list."""

    def __init__(self, parent, app):
        super().__init__(parent, fg_color="transparent", corner_radius=10, height=56)
        self.app, self.playlist = app, None
        self.pic = ctk.CTkLabel(self, text="", image=app.blank_small)
        self.pic.pack(side="left", padx=(8, 12), pady=8)
        self.tick = ctk.CTkLabel(self, text="", width=24, text_color=ACCENT, font=font(16, True))
        self.tick.pack(side="right", padx=(4, 12))
        words = ctk.CTkFrame(self, fg_color="transparent")
        words.pack(side="left", fill="x", expand=True)
        self.name = ctk.CTkLabel(words, text="", anchor="w", font=font(14, True),
                                 text_color=TEXT, height=20)
        self.name.pack(fill="x")
        self.count = ctk.CTkLabel(words, text="", anchor="w", font=font(12),
                                  text_color=MUTED, height=16)
        self.count.pack(fill="x")
        for w in (self, self.pic, self.tick, words, self.name, self.count):
            w.bind("<Button-1>", lambda _e: app.choose(self.playlist))
            w.bind("<Enter>", lambda _e: self.paint(True))
            w.bind("<Leave>", lambda _e: self.paint(False))
            w.configure(cursor="hand2")

    def show(self, playlist):
        self.playlist = playlist
        name = playlist["name"]
        self.name.configure(text=name if len(name) < 36 else name[:34] + "…")
        n = playlist["count"]
        self.count.configure(text="" if n is None else f"{n} song{'' if n == 1 else 's'}")
        self.pic.configure(image=self.app.cover(playlist["art"], self))
        self.paint(False)

    def paint(self, hover):
        chosen = self.playlist and self.playlist["id"] == self.app.cfg["playlist_id"]
        self.configure(fg_color=RAISED if chosen or hover else "transparent")
        self.tick.configure(text="✓" if chosen else "")


class App(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=BG)
        self.cfg = Config()
        self.spotify = Spotify(self.cfg)
        self.pool = ThreadPoolExecutor(3)
        self.jobs = 0
        self.song_timer, self.song_time = None, 0
        self.inbox = queue.Queue()  # work threads hand results to the window here
        self.hotkey = GlobalHotkey(lambda: self.inbox.put((self.add_now, ())))
        self.all_playlists, self.covers = [], {}
        self.song, self.song_art = None, None
        self.last_art = (None, None)  # (url, picture) of the latest cover
        self.adding = self.capturing = self.closing = False
        self.cancel = threading.Event()
        self.page = None

        self.title(APP)
        self.geometry("460x760")
        self.minsize(420, 660)
        self.set_icon()
        self.blank_small = ctk.CTkImage(blank_art(40, CARD), size=(40, 40))
        self.blank_big = ctk.CTkImage(blank_art(76, CARD), size=(76, 76))
        self.overlay = Overlay(self)
        self.bind("<KeyPress>", self.on_key)
        self.bind("<FocusOut>", lambda e: e.widget is self and self.stop_capture())
        self.protocol("WM_DELETE_WINDOW", self.quit_app)

        if self.cfg["client_id"] and self.cfg["refresh_token"]:
            self.show_main()
        else:
            self.show_setup()
        self.pump()
        self.poll_song()
        for event in ("<Map>", "<FocusIn>"):
            self.bind(event, self.woke_up, add="+")

    def set_icon(self):
        if not WINDOWS:
            return
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PlaylistHotkey")
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            path = CONFIG_DIR / "icon.ico"
            app_icon().save(path, sizes=[(16, 16), (32, 32), (48, 48), (256, 256)])
            self.iconbitmap(str(path))
        except (OSError, tk.TclError):
            pass  # cosmetic only

    # -- background work: fn runs in a thread, ok/fail run in the window --

    def work(self, fn, ok=None, fail=None):
        self.jobs += 1

        def job():
            try:
                result = fn()
            except SpotifyError as e:
                self.inbox.put((fail or self.problem, (e,)))
            except Exception as e:  # keep the app alive, and say what happened
                err = SpotifyError(f"Something unexpected went wrong: {e!r}")
                self.inbox.put((fail or self.problem, (err,)))
            else:
                if ok:
                    self.inbox.put((ok, (result,)))
            finally:
                self.inbox.put((self.job_done, ()))
        self.pool.submit(job)

    def job_done(self):
        self.jobs -= 1

    def pump(self):
        try:
            while True:
                fn, args = self.inbox.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        finally:
            if not self.closing:
                self.after(40 if self.jobs else 100, self.pump)

    def problem(self, err):
        if isinstance(err, SignInNeeded):
            self.show_setup(str(err))
        elif self.page == "main":
            self.say(str(err), WARN)

    def say(self, text, colour=MUTED):
        self.status.configure(text=text, text_color=colour)

    def quit_app(self):
        self.closing = True
        self.cancel.set()
        self.hotkey.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.destroy()

    def fresh_page(self, name):
        self.stop_capture()
        if self.page:
            self.body.destroy()
        self.page = name
        self.body = ctk.CTkFrame(self, fg_color="transparent")
        self.body.pack(fill="both", expand=True, padx=20, pady=18)
        return self.body

    def button(self, parent, text, command, main=False, **kw):
        look = (dict(fg_color=ACCENT, hover_color=ACCENT_HI, text_color=ON_ACCENT,
                     text_color_disabled=ON_ACCENT) if main else
                dict(fg_color=RAISED, hover_color=LINE, text_color=TEXT))
        return ctk.CTkButton(parent, text=text, command=command, corner_radius=10,
                             font=font(14, True), **{"height": 38, **look, **kw})

    # -- setup page --

    def show_setup(self, message=""):
        self.hotkey.clear()
        page = self.fresh_page("setup")
        ctk.CTkLabel(page, text="Connect Spotify", font=font(26, True), text_color=TEXT,
                     anchor="w").pack(fill="x", pady=(8, 2))
        ctk.CTkLabel(page, text="You only do this once. It takes about two minutes.",
                     font=font(14), text_color=MUTED, anchor="w").pack(fill="x", pady=(0, 16))

        def step(n, title, text):
            card = ctk.CTkFrame(page, fg_color=CARD, corner_radius=14)
            card.pack(fill="x", pady=(0, 10))
            ctk.CTkLabel(card, text=f"{n}.  {title}", font=font(15, True), text_color=TEXT,
                         anchor="w").pack(fill="x", padx=16, pady=(12, 0))
            ctk.CTkLabel(card, text=text, font=font(13), text_color=MUTED, anchor="w",
                         justify="left", wraplength=370).pack(fill="x", padx=16, pady=(2, 10))
            return card

        one = step(1, "Create a Spotify app",
                   "Sign in to the developer dashboard and choose Create app. "
                   "Any name and description will do. Tick Web API.")
        self.button(one, "Open dashboard", lambda: webbrowser.open(
            "https://developer.spotify.com/dashboard")).pack(fill="x", padx=16, pady=(0, 14))
        two = step(2, "Add this redirect URI", "Paste it into Redirect URIs, press Add, then Save.")
        line = ctk.CTkFrame(two, fg_color=BG, corner_radius=10)
        line.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkLabel(line, text=REDIRECT, font=font(13), text_color=TEXT).pack(
            side="left", padx=12, pady=8)
        copy = self.button(line, "Copy", None, width=70, height=30)

        def do_copy():
            self.clipboard_clear()
            self.clipboard_append(REDIRECT)
            copy.configure(text="Copied")
        copy.configure(command=do_copy)
        copy.pack(side="right", padx=6)
        three = step(3, "Paste the Client ID", "It's on your new app's page in the dashboard.")
        entry = ctk.CTkEntry(three, height=40, corner_radius=10, fg_color=BG, border_color=LINE,
                             text_color=TEXT, font=font(14))
        entry.pack(fill="x", padx=16, pady=(0, 14))
        entry.insert(0, self.cfg["client_id"])

        note = ctk.CTkLabel(page, text=message, font=font(13), text_color=WARN,
                            wraplength=400, justify="left", anchor="w")
        waiting = False

        def failed(err):
            nonlocal waiting
            waiting = False
            if self.page == "setup" and note.winfo_exists():
                go.configure(text="Connect")
                note.configure(text=str(err), text_color=WARN)

        def connect():
            nonlocal waiting
            if waiting:
                self.cancel.set()
                return
            client_id = entry.get().strip()
            if len(client_id) != 32 or not client_id.isalnum():
                note.configure(text="A Client ID is 32 letters and numbers. Copy it again?",
                               text_color=WARN)
                return
            waiting = True
            self.cancel.clear()
            go.configure(text="Cancel")
            note.configure(text="Waiting for you to approve in the browser…", text_color=MUTED)
            self.work(lambda: self.spotify.sign_in(client_id, self.cancel),
                      lambda _r: self.show_main(), failed)

        go = self.button(page, "Connect", connect, main=True, height=46)
        go.pack(fill="x", pady=(4, 6))
        note.pack(fill="x")
        entry.bind("<Return>", lambda _e: connect())

    # -- main page --

    def show_main(self):
        page = self.fresh_page("main")
        self.song = self.song_art = None

        card = ctk.CTkFrame(page, fg_color=CARD, corner_radius=16)
        card.pack(fill="x")
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=14, pady=14)
        self.art = ctk.CTkLabel(top, text="", image=self.blank_big)
        self.art.pack(side="left", padx=(0, 14))
        words = ctk.CTkFrame(top, fg_color="transparent")
        words.pack(side="left", fill="x", expand=True)
        self.song_title = ctk.CTkLabel(words, text="Nothing playing", font=font(17, True),
                                       text_color=TEXT, anchor="w", justify="left", wraplength=290)
        self.song_title.pack(fill="x")
        self.song_artist = ctk.CTkLabel(words, text="Play something on Spotify", font=font(13),
                                        text_color=MUTED, anchor="w", justify="left",
                                        wraplength=290)
        self.song_artist.pack(fill="x")

        keys = ctk.CTkFrame(page, fg_color="transparent")
        keys.pack(fill="x", pady=(16, 0))
        ctk.CTkLabel(keys, text="Press to add this song", font=font(15, True), text_color=TEXT,
                     anchor="w").pack(fill="x")
        line = ctk.CTkFrame(keys, fg_color="transparent")
        line.pack(fill="x", pady=(8, 0))
        self.keycaps = ctk.CTkFrame(line, fg_color="transparent", height=42)
        self.keycaps.pack(side="left")
        self.change = self.button(line, "Change", self.toggle_capture, width=90)
        self.change.pack(side="right")
        picks = ctk.CTkFrame(keys, fg_color="transparent")
        picks.pack(fill="x", pady=(10, 0))
        self.picks = {}
        for i, (label, vk) in enumerate(QUICK_PICKS):
            picks.grid_columnconfigure(i, weight=1, uniform="pick")
            b = ctk.CTkButton(picks, text=label, width=10, height=30, corner_radius=8,
                              fg_color="transparent", hover_color=RAISED, border_width=1,
                              border_color=LINE, text_color=MUTED, font=font(13),
                              command=lambda v=vk: self.pick_hotkey([], v))
            b.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 6, 0))
            self.picks[vk] = b

        ctk.CTkLabel(page, text="Add it to", font=font(15, True), text_color=TEXT,
                     anchor="w").pack(fill="x", pady=(18, 8))
        find = ctk.CTkFrame(page, fg_color="transparent")
        find.pack(fill="x")
        self.search = ctk.CTkEntry(find, placeholder_text="Search your playlists", height=38,
                                   corner_radius=10, fg_color=CARD, border_color=LINE,
                                   text_color=TEXT, placeholder_text_color=MUTED, font=font(14))
        self.search.pack(side="left", fill="x", expand=True)
        self.search.bind("<KeyRelease>", lambda _e: self.fill_list())
        self.button(find, "Refresh", self.load_playlists, width=80).pack(side="left", padx=(8, 0))

        # bottom items go in first so the list takes whatever height is left
        foot = ctk.CTkFrame(page, fg_color="transparent")
        foot.pack(side="bottom", fill="x")
        self.status = ctk.CTkLabel(foot, text="", font=font(13), text_color=MUTED, anchor="w",
                                   justify="left", wraplength=410)
        self.status.pack(fill="x", pady=(8, 4))
        self.add_button = self.button(foot, "Add now", self.add_now, main=True, height=44)
        self.add_button.pack(fill="x", pady=(0, 10))
        opts = ctk.CTkFrame(foot, fg_color="transparent")
        opts.pack(fill="x")
        for text, key in (("Skip duplicates", "skip_duplicates"), ("Sound", "sound")):
            var = ctk.BooleanVar(value=self.cfg[key])
            ctk.CTkSwitch(opts, text=text, variable=var, font=font(13), text_color=TEXT,
                          progress_color=ACCENT, fg_color=LINE, button_color=TEXT,
                          button_hover_color=TEXT, switch_width=34, switch_height=18,
                          command=lambda k=key, v=var: self.cfg.save(**{k: v.get()})
                          ).pack(side="left", padx=(0, 16))
        ctk.CTkButton(opts, text="Sign out", width=60, height=28, fg_color="transparent",
                      hover_color=RAISED, text_color=MUTED, font=font(13),
                      command=self.sign_out).pack(side="right")

        self.list = ctk.CTkScrollableFrame(page, fg_color=CARD, corner_radius=14,
                                           scrollbar_button_color=LINE,
                                           scrollbar_button_hover_color=MUTED)
        self.list.pack(fill="both", expand=True, pady=(10, 0))
        self.rows = []
        self.list_note = ctk.CTkLabel(self.list, text="Loading your playlists…", font=font(13),
                                      text_color=MUTED)
        self.list_note.pack(pady=16)

        self.use_hotkey(self.cfg["hotkey"])
        self.load_playlists()

    def sign_out(self):
        self.spotify.sign_out()
        self.show_setup()

    # -- playlists --

    def load_playlists(self):
        def loaded(result):
            if self.page != "main":
                return
            self.all_playlists = result
            if self.cfg["playlist_id"] not in {p["id"] for p in result}:
                self.cfg.save(playlist_id="", playlist_name="")
            self.fill_list()
            self.read_ahead()

        def failed(err):
            if self.page == "main":
                self.list_note.configure(text="Couldn't load your playlists. Press Refresh.")
            self.problem(err)
        self.work(self.spotify.playlists, loaded, failed)

    def fill_list(self):
        words = self.search.get().lower().split()
        hits = [p for p in self.all_playlists if all(w in p["name"].lower() for w in words)]
        hits.sort(key=lambda p: p["id"] != self.cfg["playlist_id"])  # chosen one first
        shown = hits[:ROWS]
        self.list_note.pack_forget()
        while len(self.rows) < len(shown):
            self.rows.append(Row(self.list, self))
        for i, row in enumerate(self.rows):
            row.pack_forget()
            if i < len(shown):
                row.show(shown[i])
                row.pack(fill="x", pady=1)
        if not self.all_playlists:
            note = "No playlists yet. Make one in Spotify, then press Refresh."
        elif not hits:
            note = "No playlist matches that search."
        elif len(hits) > ROWS:
            note = f"{len(hits) - ROWS} more. Search to find them."
        else:
            return
        self.list_note.configure(text=note)
        self.list_note.pack(pady=16)

    def choose(self, playlist):
        self.cfg.save(playlist_id=playlist["id"], playlist_name=playlist["name"])
        for row in self.rows:
            if row.playlist:
                row.paint(False)
        self.say(f"Songs will go to {playlist['name']}.")
        self.read_ahead()

    def read_ahead(self):
        """Learn the playlist's songs early so the first key press is quick."""
        pid = self.cfg["playlist_id"]
        if pid and self.cfg["skip_duplicates"]:
            self.work(lambda: self.spotify.songs_in(pid))

    def cover(self, url, row):
        """Cached picture; downloads it the first time and fills it in later."""
        if not url:
            return self.blank_small
        if url not in self.covers:
            self.covers[url] = self.blank_small

            def ready(img):
                self.covers[url] = ctk.CTkImage(img, size=(40, 40))
                for r in self.rows if self.page == "main" else ():
                    if r.playlist and r.playlist["art"] == url:
                        r.pic.configure(image=self.covers[url])
            self.work(lambda: fetch_art(url, 40), ready, lambda _e: None)
        return self.covers[url]

    # -- current song --

    def poll_song(self):
        """Keep the song card current. Does nothing at all while minimized."""
        if self.song_timer:
            self.after_cancel(self.song_timer)
            self.song_timer = None
        if self.closing or self.state() != "normal":
            return  # woke_up() starts it again
        self.song_time = time.time()
        if self.page == "main":
            self.work(self.spotify.now_playing, self.show_song, self.poll_failed)
        in_use = self.focus_displayof() is not None
        self.song_timer = self.after(5000 if in_use else 15000, self.poll_song)

    def woke_up(self, event):
        if event.widget is self and time.time() - self.song_time > 2:
            self.poll_song()

    def poll_failed(self, err):
        if isinstance(err, SignInNeeded) and self.page == "main":
            self.problem(err)

    def show_song(self, song):
        if self.page != "main" or song == self.song:
            return
        self.song = song
        if not song:
            self.song_title.configure(text="Nothing playing")
            self.song_artist.configure(text="Play something on Spotify")
            self.art.configure(image=self.blank_big)
            self.song_art = None
            return
        title = song["title"] if len(song["title"]) < 64 else song["title"][:62] + "…"
        artist = song["artist"] if len(song["artist"]) < 64 else song["artist"][:62] + "…"
        self.song_title.configure(text=title)
        self.song_artist.configure(text=artist if song["playing"] else f"{artist}  (paused)")
        url = song["art"]
        if url == self.song_art:
            return
        self.song_art = url
        self.art.configure(image=self.blank_big)
        if url:
            def ready(img):
                self.last_art = (url, img)
                if self.page == "main" and self.song_art == url:
                    self.art.configure(image=ctk.CTkImage(img, size=(76, 76)))
            self.work(lambda: fetch_art(url, 76), ready, lambda _e: None)

    # -- adding --

    def add_now(self):
        if self.page != "main" or self.adding:
            return
        pid, name = self.cfg["playlist_id"], self.cfg["playlist_name"]
        if not pid:
            self.say("Pick a playlist first.", WARN)
            self.overlay.show("Not added", "Pick a playlist first", f"Open {APP} and choose one.", WARN)
            return
        self.adding = True
        self.add_button.configure(text="Adding…", state="disabled")

        def done(result):
            what, song = result
            self.finish_add()
            self.show_song(song)
            if what == "added":
                self.report("Added to " + name, song["title"], song["artist"], GOOD, song["art"])
                for p in self.all_playlists:
                    if p["id"] == pid and p["count"] is not None:
                        p["count"] += 1
                for row in self.rows if self.page == "main" else ():
                    if row.playlist and row.playlist["id"] == pid:
                        row.show(row.playlist)
            else:
                self.report("Already in " + name, song["title"], song["artist"], WARN, song["art"])

        def failed(err):
            self.finish_add()
            self.report("Couldn't add the song", str(err), "", WARN)
            if isinstance(err, SignInNeeded):
                self.problem(err)
        self.work(lambda: self.spotify.add_current(pid, self.cfg["skip_duplicates"]), done, failed)

    def finish_add(self):
        self.adding = False
        if self.page == "main":
            self.add_button.configure(text="Add now", state="normal")

    def report(self, head, title, sub, colour, art=None):
        if self.page == "main":
            self.say(f"{head}: {title}" + (f" by {sub}" if sub else ""), colour)

        def short(text, n):
            return text if len(text) <= n else text[:n - 1] + "…"
        ready = self.last_art[1] if art and art == self.last_art[0] else None
        token = self.overlay.show(short(head, 60), short(title, 110), short(sub, 60), colour, ready)
        if art and not ready:
            self.work(lambda: fetch_art(art, 76),
                      lambda img: self.overlay.set_art(token, img), lambda _e: None)
        if self.cfg["sound"] and WINDOWS:
            import winsound
            winsound.MessageBeep(winsound.MB_OK if colour == GOOD else winsound.MB_ICONHAND)

    # -- choosing the hotkey --

    def draw_keys(self, names, hint=""):
        for w in self.keycaps.winfo_children():
            w.destroy()
        for n in names:
            ctk.CTkLabel(self.keycaps, text=n, font=font(15, True), text_color=TEXT,
                         fg_color=RAISED, corner_radius=8, height=38, width=44).pack(
                side="left", padx=(0, 6))
        if hint:
            ctk.CTkLabel(self.keycaps, text=hint, font=font(14), text_color=ACCENT,
                         height=38).pack(side="left")

    def use_hotkey(self, combo):
        ok = self.hotkey.set(combo["mods"], combo["vk"])
        names = [*combo["mods"], key_name(combo["vk"])]
        self.draw_keys(names)
        for vk, b in self.picks.items():
            on = not combo["mods"] and vk == combo["vk"]
            b.configure(border_color=ACCENT if on else LINE, text_color=TEXT if on else MUTED)
        if not ok:
            self.say(f"{' + '.join(names)} is taken by another program. Press Change to pick "
                     "a different key." if WINDOWS else "The hotkey only works on Windows.", WARN)
        return ok

    def toggle_capture(self):
        if self.capturing:
            self.stop_capture()
            return
        self.capturing = True
        self.hotkey.clear()  # so the current combination can be pressed again
        self.focus_set()
        self.change.configure(text="Cancel")
        self.draw_keys([], "Press a key or mouse button…")
        self.watch_for_mouse({vk: True for vk in MOUSE})

    def watch_for_mouse(self, before):
        """While choosing a hotkey, notice a fresh click of a usable mouse button."""
        if not self.capturing or self.closing:
            return
        now = {vk: is_down(vk) for vk in MOUSE}
        for vk in MOUSE:
            if now[vk] and not before[vk]:
                self.pick_hotkey(mods_down(), vk)
                return
        self.after(15, self.watch_for_mouse, now)

    def stop_capture(self):
        if self.capturing:
            self.capturing = False
            self.change.configure(text="Change")
            self.use_hotkey(self.cfg["hotkey"])

    def on_key(self, event):
        if not self.capturing:
            return None
        mods, vk = read_combo(event)
        if vk in MOD_VKS:
            return "break"
        if vk == VK_ESCAPE and not mods:
            self.stop_capture()
            return "break"
        if vk == VK_F12 and not mods:
            self.say("Windows keeps F12 for itself. Try another key.", WARN)
            return "break"
        if not set(mods) - {"Shift"} and vk not in SOLO_OK:
            self.say("Add Ctrl, Alt or Win to that key, or you couldn't type it any more. "
                     "F keys and mouse buttons work alone.", WARN)
            return "break"
        self.pick_hotkey(mods, vk)
        return "break"

    def pick_hotkey(self, mods, vk):
        """Switch to this combination, or keep the old one if it's taken."""
        combo = {"mods": mods, "vk": vk}
        name = " + ".join([*mods, key_name(vk)])
        self.capturing = False
        self.change.configure(text="Change")
        if self.use_hotkey(combo):
            self.cfg.save(hotkey=combo)
            self.say(f"{name} now adds the current song.")
        else:
            self.use_hotkey(self.cfg["hotkey"])
            self.say(f"{name} is taken by another program, so your old hotkey is still on.", WARN)


def fetch_art(url, size):
    status, _, raw = http("GET", url)
    if status != 200:
        raise SpotifyError("No picture")
    return rounded(Image.open(io.BytesIO(raw)), size, 8, CARD)


def main():
    ctk.set_appearance_mode("dark")
    # The toolkit checks for theme and display changes up to 33 times a second.
    ctk.AppearanceModeTracker.update_loop_interval = 60_000  # we're always dark
    ctk.ScalingTracker.update_loop_interval = 1000
    if WINDOWS:  # below-normal priority, so games and other programs go first
        ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), 0x4000)
    try:
        App().mainloop()
    except Exception as e:
        # started without a console, so an error would otherwise be invisible
        if WINDOWS:
            ctypes.windll.user32.MessageBoxW(None, repr(e), APP, 0x10)
        raise


if __name__ == "__main__":
    main()
