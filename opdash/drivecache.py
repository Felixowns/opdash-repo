"""The drive list, kept in memory and refreshed in the background.

Building the list means looking at every file of every drive, which takes seconds when the storage
folder is a network share. So requests are always answered from the last known list, and a single
background thread rebuilds it: on a timer, when the page is opened, when a job finishes and on
demand. The list is also saved in the data folder, so it is there right after a restart, and it
stays available while the share is offline.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import zlib
from pathlib import Path

from .routes import Library, parse_key, route_summary

FORMAT = 1              # bump when the rows change shape: an older saved list is then ignored
INTERVAL = 300          # seconds between refreshes when nobody is looking
VIEW_STALE = 30         # opening the list refreshes it if the last try is older than this
THUMB_POINTS = 300      # the list only draws a small trace; the drive page has the full one


def thin_gps(gps: list, limit: int = THUMB_POINTS) -> list:
    """Fewer points for the thumbnail, keeping the ends and every engaged/disengaged change."""
    if len(gps) <= limit:
        return gps
    step = len(gps) / limit
    keep = {int(i * step) for i in range(limit)} | {len(gps) - 1}
    keep.update(i for i in range(1, len(gps)) if gps[i][3] != gps[i - 1][3])
    return [gps[i] for i in sorted(keep)]


def _row(key: str, r: dict, lib: Library) -> dict:
    row = route_summary(key, r, lib)
    if row["stats"] and row["stats"].get("gps"):
        row["stats"]["gps"] = thin_gps(row["stats"]["gps"])
    return row


class DriveCache:
    def __init__(self, get_lib, path: Path):
        self.get_lib = get_lib          # the storage folder can change while running
        self.path = path
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.root = ""
        self.entries: dict[str, dict] = {}      # key -> {"sig", "row"}
        self.removed: set[str] = set()          # deleted while a refresh was looking at the disk
        self.rows_json, self.rows_version = "[]", ""
        self.updated: float | None = None       # last successful refresh
        self.tried = 0.0                        # last refresh started, successful or not
        self.error = ""
        self.running = False
        self._load()

    def start(self):
        self.wake.set()
        threading.Thread(target=self._loop, name="drive-list", daemon=True).start()

    # ---------- used by requests: never touches the storage folder
    def request(self):
        """Refresh soon. If a refresh is running, another follows it, so changes made after it
        passed by are not missed."""
        self.wake.set()

    def response(self, names: dict, known: str = "", poll: bool = False) -> str:
        """The list as JSON text. Leaves out the drives if the caller already has this version.
        A page that is just checking back (poll) doesn't set off a refresh by itself."""
        root = str(self.get_lib().root)
        if not poll and (root != self.root or time.time() - self.tried > VIEW_STALE):
            self.request()
        with self.lock:
            same_root = root == self.root
            meta = {"storage": root, "names": names,
                    "updated": self.updated if same_root else None,
                    "refreshing": self.running or self.wake.is_set(),
                    "error": self.error if same_root else ""}
            rows, rows_version = (self.rows_json, self.rows_version) if same_root else ("[]", "")
        meta["version"] = f"{zlib.crc32(json.dumps([rows_version, root, names], sort_keys=True).encode()):x}"
        if known == meta["version"]:
            return json.dumps({**meta, "unchanged": True})
        return json.dumps(meta)[:-1] + ', "routes": ' + rows + "}"

    def remove(self, key: str):
        """A drive was just deleted: drop it without waiting for a refresh."""
        with self.lock:
            self.removed.add(key)
            if self.entries.pop(key, None):
                self._render()
        self.request()

    # ---------- background
    def _loop(self):
        while True:
            self.wake.wait(INTERVAL)
            with self.lock:
                self.running = True
                self.wake.clear()
                self.removed.clear()
            try:
                self.refresh()
            except Exception as e:
                # e.g. the share is offline: keep showing the last list
                msg = f"{type(e).__name__}: {e}"
                if msg != self.error:
                    print("[opdash] drive list refresh failed:", msg)
                with self.lock:
                    self.error = msg
            finally:
                self.running = False

    def refresh(self):
        self.tried = time.time()
        lib = self.get_lib()
        root = str(lib.root)
        os.scandir(lib.root).close()        # raises if the folder can't be reached, rather than "no drives"
        old = self.entries if root == self.root else {}

        def build(key, r):
            sig = hashlib.sha1(json.dumps(r["sig"]).encode()).hexdigest()
            prev = old.get(key)
            if prev and prev["sig"] == sig:
                return prev
            return {"sig": sig, "row": _row(key, r, lib)}

        new = lib.map_routes(build)
        with self.lock:
            if str(self.get_lib().root) != root:    # storage folder changed meanwhile: look again
                self.wake.set()
                return
            for k in self.removed:
                new.pop(k, None)
            changed = root != self.root or new != self.entries
            self.root, self.entries = root, new
            self.updated, self.error = time.time(), ""
            if changed:
                self._render()
        self._save()

    def _render(self):
        rows = [e["row"] for e in self.entries.values()]
        rows.sort(key=lambda x: -((x["stats"] or {}).get("start_unix_ms") or x["mtime"] * 1000))
        self.rows_json = json.dumps(rows)
        self.rows_version = f"{zlib.crc32(self.rows_json.encode()):x}"

    def _load(self):
        try:
            d = json.loads(self.path.read_text())
            if d["format"] != FORMAT:
                return
            entries = {k: {"sig": e["sig"], "row": e["row"]} for k, e in d["entries"].items() if parse_key(k)}
            self.root, self.updated, self.entries = d["root"], d["updated"], entries
            self._render()
        except FileNotFoundError:
            pass
        except Exception as e:
            print("[opdash] ignoring the saved drive list:", e)
            self.root, self.updated, self.entries = "", None, {}

    def _save(self):
        with self.lock:
            text = json.dumps({"format": FORMAT, "root": self.root, "updated": self.updated, "entries": self.entries})
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(text)
            os.replace(tmp, self.path)
        except OSError as e:
            print("[opdash] could not save the drive list:", e)
