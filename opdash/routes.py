"""Local drive library.

Layout inside the storage folder (chosen in the Device tab):

    <storage>/<dongle id>/<route>/<segment #>/rlog.zst, qcamera.ts, fcamera.hevc ...
    <storage>/<dongle id>/<route>/video/     stitched videos per camera (+ .json sync maps)
    <storage>/<dongle id>/<route>/clips/     exported clips
    <storage>/<dongle id>/<route>/.opdash/   parsed logs and stats (safe to delete, rebuilt on demand)

A route is identified in the app by the key "<dongle id>:<route>", e.g.
"fe18f736cb0d7813:0000002a--5f2c7e1d3b". Drives whose device is unknown go under "unknown".
"""
from __future__ import annotations

import json
import os
import re
import shutil
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import kind_of

SEG_RE = re.compile(r"^(?P<route>.+)--(?P<num>\d+)$")
NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
UNKNOWN = "unknown"
SCAN_WORKERS = 16


def split_segment(name: str) -> tuple[str, int]:
    m = SEG_RE.match(name)
    if not m:
        raise ValueError(name)
    return m.group("route"), int(m.group("num"))


def valid_name(s: str) -> bool:
    return bool(s) and bool(NAME_RE.match(s)) and s not in (".", "..")


def make_key(dongle: str, route: str) -> str:
    return f"{dongle or UNKNOWN}:{route}"


def parse_key(key: str) -> tuple[str, str] | None:
    if ":" not in key:
        return None
    dongle, route = key.split(":", 1)
    if not (valid_name(dongle) and valid_name(route)):
        return None
    return dongle, route


class Library:
    def __init__(self, root: Path):
        self.root = Path(root)

    # ---------- paths
    def route_dir(self, key: str) -> Path:
        p = parse_key(key)
        if not p:
            raise ValueError(f"bad route key {key!r}")
        return self.root / p[0] / p[1]

    def seg_dir(self, key: str, num: int) -> Path:
        return self.route_dir(key) / str(num)

    def parsed_dir(self, key: str) -> Path:
        return self.route_dir(key) / ".opdash"

    def video_dir(self, key: str) -> Path:
        return self.route_dir(key) / "video"

    def clips_dir(self, key: str) -> Path:
        return self.route_dir(key) / "clips"

    # ---------- camera segments deleted after stitching (kept outside .opdash so
    # clearing parsed data never forgets them; sync uses it to avoid re-downloading)
    def pruned(self, key: str) -> dict[str, list[int]]:
        p = self.route_dir(key) / "pruned.json"
        try:
            return {k: sorted(set(v)) for k, v in json.loads(p.read_text()).items()}
        except Exception:
            return {}

    def add_pruned(self, key: str, camera: str, segs: list[int]):
        cur = self.pruned(key)
        cur[camera] = sorted(set(cur.get(camera, [])) | set(segs))
        (self.route_dir(key) / "pruned.json").write_text(json.dumps(cur))

    def stitched(self, key: str) -> dict[str, list[int]]:
        """Segments covered by each camera's stitched video (from the video/*.json sync maps)."""
        out: dict[str, set] = {}
        vdir = self.video_dir(key)
        if vdir.exists():
            for j in vdir.glob("*.json"):
                try:
                    meta = json.loads(j.read_text())
                    if not (vdir / (j.stem + ".mp4")).exists():
                        continue
                    out.setdefault(meta["camera"], set()).update(s["seg"] for s in meta.get("segments", []))
                except Exception:
                    continue
        return {k: sorted(v) for k, v in out.items()}

    # ---------- scanning
    def _route_dirs(self):
        if not self.root.exists():
            return
        for dongle_dir in self.root.iterdir():
            if not dongle_dir.is_dir() or not valid_name(dongle_dir.name):
                continue
            for rdir in dongle_dir.iterdir():
                if rdir.is_dir() and valid_name(rdir.name) and "--" in rdir.name:
                    yield make_key(dongle_dir.name, rdir.name), rdir

    def segment_files(self, key: str) -> dict[int, dict[str, Path]]:
        out: dict[int, dict[str, Path]] = {}
        rdir = self.route_dir(key)
        if not rdir.exists():
            return out
        for sdir in rdir.iterdir():
            if not (sdir.is_dir() and sdir.name.isdigit()):
                continue
            files = {}
            for f in sdir.iterdir():
                k = kind_of(f.name)
                if k and f.suffix != ".part":
                    files[k] = f
            if files:
                out[int(sdir.name)] = files
        return dict(sorted(out.items()))

    def _scan_route(self, rdir: Path) -> dict | None:
        """One drive's files. Every folder is listed once, and sizes and times come with the
        listing, so there is no extra round trip per file on a network share. "sig" changes
        whenever something route_summary() looks at changes."""
        def ls(path):
            with os.scandir(path) as it:
                return [(e.name, e.is_dir(), e.stat()) for e in it]
        try:
            top = ls(rdir)
            rdir_mtime = rdir.stat().st_mtime
        except FileNotFoundError:       # deleted or moved while scanning
            return None
        segs, seen = {}, []
        mtime, size, has_cache = 0.0, 0, False
        for name, is_dir, st in top:
            if not is_dir:
                if name == "pruned.json":
                    seen.append((name, st.st_size, st.st_mtime_ns))
                continue
            has_cache = has_cache or name in (".opdash", "video")
            if not (name.isdigit() or name in (".opdash", "video")):
                continue
            try:
                inside = ls(rdir / name)
            except FileNotFoundError:
                continue
            files = {}
            for f, _, fst in inside:
                k = kind_of(f)
                if name.isdigit():
                    if not k:
                        continue
                    files[k] = rdir / name / f
                    mtime, size = max(mtime, fst.st_mtime), size + fst.st_size
                elif name == ".opdash" and f != "stats.json":
                    continue
                seen.append((f"{name}/{f}", fst.st_size, fst.st_mtime_ns))
            if files:
                segs[int(name)] = files
        if not (segs or has_cache):
            return None
        mtime = mtime or rdir_mtime
        return {"segments": dict(sorted(segs.items())), "mtime": mtime, "bytes": size,
                "sig": [mtime, sorted(seen)]}

    def map_routes(self, fn) -> dict:
        """{key: fn(key, drive)} for every drive. Drives are read in parallel: nearly all of the
        time goes to waiting for the disk or the network."""
        def one(item):
            key, rdir = item
            r = self._scan_route(rdir)
            return key, None if r is None else fn(key, r)
        with ThreadPoolExecutor(SCAN_WORKERS, thread_name_prefix="scan") as pool:
            return {k: v for k, v in pool.map(one, list(self._route_dirs())) if v is not None}

    def scan(self) -> dict:
        return self.map_routes(lambda key, r: r)

    def exists(self, key: str) -> bool:
        try:
            return self.route_dir(key).exists()
        except ValueError:
            return False

    # ---------- drives deleted on purpose (kept in the storage folder, outside any drive, so
    # syncing from the device or comma's servers doesn't bring them back)
    def _deleted_file(self) -> Path:
        return self.root / "deleted.json"

    def deleted(self) -> dict[str, dict]:
        try:
            d = json.loads(self._deleted_file().read_text())
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def deleted_routes(self) -> set[str]:
        """Route names (without device id), so a drive also stays deleted if it was filed under
        "unknown" when it was deleted."""
        return {k.split(":", 1)[1] for k in self.deleted() if ":" in k}

    def _write_deleted(self, d: dict):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._deleted_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1, sort_keys=True))
        tmp.replace(self._deleted_file())

    def mark_deleted(self, key: str, info: dict):
        d = self.deleted()
        d[key] = info
        self._write_deleted(d)

    def undelete(self, keys) -> int:
        """Take drives off the deleted list. Accepts keys or plain route names."""
        d = self.deleted()
        names = {k.split(":", 1)[-1] for k in keys}
        gone = [k for k in d if k in keys or k.split(":", 1)[-1] in names]
        for k in gone:
            del d[k]
        if gone:
            self._write_deleted(d)
        return len(gone)

    # ---------- moving things in
    def adopt_segment_dir(self, src: Path, key: str, num: int, move: bool = True) -> int:
        """Put the files of one segment folder into the library. Returns files placed."""
        dst = self.seg_dir(key, num)
        dst.mkdir(parents=True, exist_ok=True)
        n = 0
        for f in src.iterdir():
            if not f.is_file() or not kind_of(f.name):
                continue
            out = dst / f.name
            if out.exists() and out.stat().st_size == f.stat().st_size:
                if move:
                    f.unlink()
                continue
            (shutil.move if move else shutil.copy2)(str(f), str(out))
            n += 1
        return n


def import_folder(src: Path, lib: Library, dongle: str = UNKNOWN, move: bool = False, job=None) -> int:
    """Bring drives already on this computer into the library. Understands:
      <src>/<route>/NNN_rlog.zst            (comma connect downloads / scripts)
      <src>/<route>--N/rlog.zst             (copied straight off the device)
      <src>/<dongle>/<route>/<N>/rlog.zst   (another opdash library)
    """
    flat = re.compile(r"^(\d+)_(.+)$")
    items: list[tuple[Path, str, int, str]] = []   # (file, key, seg, name)
    src = Path(src).resolve()
    root = lib.root.resolve()
    if root in src.parents:
        raise ValueError("That folder is already inside the storage folder.")
    if src == root:
        move = True   # reorganize drives already sitting in the storage folder, in place

    def scan_dir(d: Path, dongle_id: str):
        files = [f for f in d.iterdir() if f.is_file()]
        m = SEG_RE.match(d.name)
        if m and any(kind_of(f.name) for f in files):
            key = make_key(dongle_id, m.group("route"))
            items.extend((f, key, int(m.group("num")), f.name) for f in files)
            return True
        hit = False
        for f in files:
            fm = flat.match(f.name)
            if fm and kind_of(fm.group(2)):
                items.append((f, make_key(dongle_id, d.name), int(fm.group(1)), fm.group(2)))
                hit = True
        subs = [s for s in d.iterdir() if s.is_dir() and s.name.isdigit()]
        for s in subs:
            for f in s.iterdir():
                if f.is_file() and kind_of(f.name):
                    items.append((f, make_key(dongle_id, d.name), int(s.name), f.name))
                    hit = True
        return hit

    for d in sorted(p for p in src.iterdir() if p.is_dir()):
        if d.name.startswith(".") or d.resolve() == root:
            continue
        if not scan_dir(d, dongle):
            # maybe a <dongle> folder full of routes
            for r in sorted(p for p in d.iterdir() if p.is_dir()):
                scan_dir(r, d.name if valid_name(d.name) else dongle)

    n = 0
    for i, (f, key, num, name) in enumerate(items):
        out = lib.seg_dir(key, num) / name
        if out.resolve() == f.resolve():
            continue
        if out.exists() and out.stat().st_size == f.stat().st_size:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        (shutil.move if move else shutil.copy2)(str(f), str(out))
        n += 1
        if move:
            try:  # tidy up emptied source folders
                f.parent.rmdir()
            except OSError:
                pass
        if job:
            job.update((i + 1) / len(items), f"{key} / {num} / {name}")
    return n


def route_summary(key: str, r: dict, lib: Library) -> dict:
    segs = r["segments"]
    kinds = defaultdict(int)          # segment files actually on disk
    for files in segs.values():
        for k in files:
            kinds[k] += 1
    stitched = lib.stitched(key)
    pruned = lib.pruned(key)
    # a segment counts as present if any of its data is here: files on disk, or footage that lives
    # on inside a stitched video after its segment files were cleaned up
    present = set(segs)
    for v in list(stitched.values()) + list(pruned.values()):
        present.update(v)
    nums = sorted(present)
    have = dict(kinds)                # per kind: segments available (on disk or inside the stitched video)
    for cam, sl in stitched.items():
        have[cam] = len(set(sl) | {n for n, f in segs.items() if cam in f})
    stats = None
    sp = lib.parsed_dir(key) / "stats.json"
    if sp.exists():
        try:
            stats = json.loads(sp.read_text())
        except Exception:
            stats = None
    dongle, route = parse_key(key)
    return {
        "id": key,
        "dongle": dongle,
        "route": route,
        "segments": len(nums),
        "first_seg": nums[0] if nums else 0,
        "last_seg": nums[-1] if nums else 0,
        "missing": sorted(set(range(nums[-1] + 1)) - present) if nums else [],
        "kinds": dict(kinds),
        "have": have,
        "stitched": {k: len(v) for k, v in stitched.items()},
        "mtime": r["mtime"],
        "bytes": r["bytes"],
        "stats": stats,
        "path": str(lib.route_dir(key)),
        "pruned": {k: len(v) for k, v in pruned.items()},
    }
