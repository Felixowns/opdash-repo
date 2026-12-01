"""Parse openpilot qlog/rlog files into a flat, plot-ready signal store, and compute
drive statistics (engagement, distance, disengagements, alerts, GPS track).

Every numeric/bool/enum leaf of every logged message becomes a signal named like
PlotJuggler/JotPluggler do: `/carState/vEgo`, `/carControl/actuators/accel`,
`/pandaStates/0/ignitionLine`. Enums and short strings are stored as categories.

Store layout per route & source (cache/<route>/<qlog|rlog>/):
    data.bin    raw little-endian arrays, back to back
    index.json  {"times": {which: [off, n]}, "signals": {path: {...}}, ...}
"""
from __future__ import annotations

import bz2
import json
import math
import re
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from .can_names import describe


# Messages that are huge or not useful as time series.
SKIP_WHICH = {
    "can", "sendcan", "logMessage", "errorLogMessage", "androidLog", "procLog", "thumbnail",
    "qcomGnss", "ubloxRaw", "rawAudioData", "audioData", "boot", "bootLog", "clocks",
    "uiDebug", "userFlag", "livestreamRoadEncodeData", "livestreamWideRoadEncodeData",
    "livestreamDriverEncodeData", "uploaderState", "navThumbnail", "mapRenderState",
}
SKIP_SUFFIX = ("EncodeData",)
MAX_SCALAR_LIST = 16
# model geometry worth keeping even though its lists are long (33 points)
_GEOMETRY_RE = re.compile(r"^/modelV2/(laneLines/[0-3]/[yz]|laneLines/0/x|roadEdges/[01]/[yz]|position/[xyz])$")
MAX_STRUCT_LIST = 8
MAX_DEPTH = 7
MAX_SIGNALS_PER_WHICH = 600
MAX_CATEGORIES = 96
SEG_SECONDS = 60.0

_LOG = None  # capnp schema module, loaded per process
_DBC = None  # dbc.DBC used to decode raw CAN frames, loaded per process


# ---------------------------------------------------------------- schema / reading
def find_log_capnp(schema_dir: Path) -> Path | None:
    cands = sorted(schema_dir.rglob("log.capnp"), key=lambda p: (0 if p.parent.name == "cereal" else 1, len(p.parts)))
    return cands[0] if cands else None


def load_schema(schema_dir: str):
    import capnp  # pycapnp
    try:
        capnp.remove_import_hook()
    except Exception:
        pass
    root = Path(schema_dir)
    log_path = find_log_capnp(root)
    if not log_path:
        raise RuntimeError("No log.capnp found. Sync the schema from the device first (Device tab).")
    imports = sorted({str(p.parent) for p in root.rglob("*.capnp")} | {str(log_path.parent), str(root)},
                     key=len)
    return capnp.load(str(log_path), imports=imports)


def _init_worker(schema_dir: str, dbc_paths: list[str] | None = None):
    global _LOG, _DBC
    _LOG = load_schema(schema_dir)
    if dbc_paths:
        from .dbc import DBC
        _DBC = DBC.load([Path(p) for p in dbc_paths])


def read_bytes(path: Path) -> bytes:
    name = path.name
    with open(path, "rb") as fh:
        if name.endswith(".zst"):
            import zstandard
            dctx = zstandard.ZstdDecompressor()
            chunks = []
            try:
                reader = dctx.stream_reader(fh, read_across_frames=True)
            except TypeError:
                reader = dctx.stream_reader(fh)
            try:
                while True:
                    c = reader.read(1 << 22)
                    if not c:
                        break
                    chunks.append(c)
            except zstandard.ZstdError:
                pass  # truncated tail (segment cut on power loss): keep what we got
            return b"".join(chunks)
        if name.endswith(".bz2"):
            raw = fh.read()
            try:
                return bz2.decompress(raw)
            except (OSError, EOFError):
                d = bz2.BZ2Decompressor()
                try:
                    return d.decompress(raw)
                except Exception:
                    return b""
        return fh.read()


def iter_events(path: Path, raw_can: bool = False):
    """Yield (which, logMonoTime_ns, dict) for each message in a log file.
    With raw_can, `can` events are yielded too, with the raw capnp frame list as body."""
    data = read_bytes(path)
    try:
        events = _LOG.Event.read_multiple_bytes(data, traversal_limit_in_words=2 ** 62)
    except TypeError:
        events = _LOG.Event.read_multiple_bytes(data)
    it = iter(events)
    while True:
        try:
            evt = next(it)
        except StopIteration:
            break
        except Exception:
            break  # truncated message at the end of a segment
        try:
            w = str(evt.which())  # pycapnp 2 returns an enum-like object; str() gives the name
            if raw_can and w == "can":
                yield w, int(evt.logMonoTime), evt.can
                continue
            if w in SKIP_WHICH or w.endswith(SKIP_SUFFIX):
                continue
            body = getattr(evt, w)
            if hasattr(body, "to_dict"):
                try:
                    d = body.to_dict(verbose=True)
                except TypeError:
                    d = body.to_dict()
            elif hasattr(body, "__len__") and not isinstance(body, (str, bytes)):
                # top-level lists such as pandaStates / onroadEvents -> /pandaStates/0/...
                d = []
                for x in list(body)[:MAX_STRUCT_LIST]:
                    if hasattr(x, "to_dict"):
                        try:
                            d.append(x.to_dict(verbose=True))
                        except TypeError:
                            d.append(x.to_dict())
                    else:
                        d.append(x)
            else:
                d = body
            yield w, int(evt.logMonoTime), d
        except Exception:
            continue


# ---------------------------------------------------------------- flattening
def flatten(obj, prefix: str, out: dict, depth: int = 0):
    if depth > MAX_DEPTH:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.startswith("deprecated") or k.endswith("DEPRECATED"):
                continue  # retired schema fields: always default values, just clutter
            flatten(v, f"{prefix}/{k}", out, depth + 1)
    elif isinstance(obj, bool):
        out[prefix] = 1.0 if obj else 0.0
    elif isinstance(obj, (int, float)):
        out[prefix] = float(obj)
    elif isinstance(obj, str):
        if len(obj) <= 120:
            out[prefix] = obj
    elif isinstance(obj, (list, tuple)):
        if not obj:
            return
        first = obj[0]
        if isinstance(first, dict):
            if len(obj) <= MAX_STRUCT_LIST:
                for i, v in enumerate(obj):
                    flatten(v, f"{prefix}/{i}", out, depth + 1)
        elif isinstance(first, (int, float, bool, str)) and len(obj) <= MAX_SCALAR_LIST:
            for i, v in enumerate(obj):
                flatten(v, f"{prefix}/{i}", out, depth + 1)
        elif isinstance(first, (int, float)) and _GEOMETRY_RE.match(prefix):
            # model lane lines / road edges / planned path: 33 points each; keep every other one
            # (indices 0, 2, ... 32) so the radar view and the camera overlay can draw the road ahead
            for i in range(0, len(obj), 2):
                out[f"{prefix}/{i}"] = float(obj[i])
    # bytes / None / others are skipped


def columns_from_events(events) -> dict:
    """events: iterable of (which, mono_ns, dict) -> {which: {"t": [...], "rows": [flat dicts]}}"""
    per = {}
    for which, mono, d in events:
        slot = per.get(which)
        if slot is None:
            slot = per[which] = {"t": [], "rows": []}
        flat = {}
        flatten(d, f"/{which}", flat)
        slot["t"].append(mono)
        slot["rows"].append(flat)
    out = {}
    for which, slot in per.items():
        n = len(slot["t"])
        keys = {}
        for row in slot["rows"]:
            for k in row:
                if k not in keys:
                    keys[k] = None
                    if len(keys) >= MAX_SIGNALS_PER_WHICH:
                        break
        cols = {}
        for k in keys:
            vals = [row.get(k) for row in slot["rows"]]
            if any(isinstance(v, str) for v in vals):
                cols[k] = ("cat", [v if isinstance(v, str) else None for v in vals])
            else:
                arr = np.full(n, np.nan)
                for i, v in enumerate(vals):
                    if v is not None:
                        arr[i] = v
                cols[k] = ("num", arr)
        out[which] = {"t": np.asarray(slot["t"], dtype=np.int64), "cols": cols}
    return out


MAX_BUS = 191   # 0-127 received, 128-191 echoes of what openpilot sent; 192+ are rejected/blocked


def _collect_can(events, frames: dict):
    """Pass non-CAN events through; stash raw CAN frames into frames[(bus, addr)] = ([t], [bytes])."""
    for w, mono, body in events:
        if w != "can":
            yield w, mono, body
            continue
        for c in body:
            try:
                bus = int(c.src)
                if bus > MAX_BUS:
                    continue
                slot = frames.get((bus, int(c.address)))
                if slot is None:
                    slot = frames[(bus, int(c.address))] = ([], [])
                slot[0].append(mono)
                slot[1].append(bytes(c.dat))
            except Exception:
                continue


def _frames_to_arrays(frames: dict) -> dict:
    out = {}
    for key, (ts, dats) in frames.items():
        size = max(len(d) for d in dats)
        if size == 0:
            continue
        if any(len(d) != size for d in dats):
            dats = [d.ljust(size, b"\0") for d in dats]
        data = np.frombuffer(b"".join(dats), dtype=np.uint8).reshape(len(dats), size)
        out[key] = (np.asarray(ts, dtype=np.int64), data)
    return out


def parse_segment(path: str) -> dict:
    frames: dict = {}
    out = columns_from_events(_collect_can(iter_events(Path(path), raw_can=True), frames))
    if frames:
        from .dbc import decode_frames
        dec = decode_frames(_frames_to_arrays(frames), _DBC)
        out["__meta__"] = dec.pop("__meta__")
        out.update(dec)
    return out


def car_identity(path: Path, schema_dir: Path) -> dict:
    """Fingerprint + brand from the first carParams message in a log (e.g. HYUNDAI_SONATA_LF)."""
    global _LOG
    if _LOG is None:
        _LOG = load_schema(str(schema_dir))
    for w, _, d in iter_events(path):
        if w == "carParams" and isinstance(d, dict):
            fp = d.get("carFingerprint") or ""
            return {"fingerprint": str(fp), "brand": str(d.get("brand") or d.get("carName") or "")}
    return {}


def can_addresses(path: Path, schema_dir: Path) -> dict[int, set[int]]:
    """Addresses seen per bus in one log file (used to pick the right DBC)."""
    global _LOG
    if _LOG is None:
        _LOG = load_schema(str(schema_dir))
    seen: dict[int, set[int]] = {}
    for w, _, body in iter_events(path, raw_can=True):
        if w != "can":
            continue
        for c in body:
            b = int(c.src)
            if b < 128:
                seen.setdefault(b, set()).add(int(c.address))
    return seen


# ---------------------------------------------------------------- store
class SignalStore:
    def __init__(self, root: Path):
        self.root = root
        self.index = json.loads((root / "index.json").read_text())

    def _arr(self, off, n, dtype):
        # Plain reads, not a memory map: on Windows a mapped (or open) data.bin can't be
        # replaced, which made re-parsing a drive that had been viewed fail with
        # "Access is denied". The OS file cache keeps repeated reads fast.
        itemsize = np.dtype(dtype).itemsize
        with open(self.root / "data.bin", "rb") as fh:
            fh.seek(off)
            buf = fh.read(n * itemsize)
        return np.frombuffer(buf, dtype=dtype)

    def times(self, which: str) -> np.ndarray | None:
        t = self.index["times"].get(which)
        return None if t is None else self._arr(t[0], t[1], "<f8")

    def get(self, path: str):
        s = self.index["signals"].get(path)
        if not s:
            return None
        t = self.times(s["which"])
        v = self._arr(s["off"], s["n"], s["dtype"])
        return t, v

    def get_valid(self, path: str):
        r = self.get(path)
        if r is None:
            return None
        t, v = r
        v = v.astype(np.float64)
        m = ~np.isnan(v)
        return t[m], v[m]

    def labels(self, path: str):
        s = self.index["signals"].get(path)
        return s.get("labels") if s else None

    def label_at(self, path: str, code: float):
        lab = self.labels(path)
        if lab is None or math.isnan(code):
            return None
        i = int(code)
        return lab[i] if 0 <= i < len(lab) else None

    def signal_list(self):
        out = []
        for p, s in self.index["signals"].items():
            d = {"path": p, "n": s["valid"], "kind": "cat" if "labels" in s else "num"}
            for k in ("labels", "unit", "values"):
                if k in s:
                    d[k] = s[k]
            if p.startswith("/can/"):
                parts = p.split("/")
                if len(parts) == 5:
                    desc = describe(parts[3], parts[4], s.get("comment"))
                    mod = describe(parts[3])
                    if desc:
                        d["desc"] = desc
                    if mod:
                        d["module"] = mod
            out.append(d)
        out.sort(key=lambda d: d["path"])
        return out


def _signature(files: list[Path]) -> list:
    return [[f"{f.parent.name}/{f.name}", f.stat().st_size] for f in files]


def build_store(segs: dict, out_dir: Path, schema_dir: Path, source: str = "qlog",
                job=None, workers: int | None = None, dbc_paths: list[Path] | None = None) -> SignalStore:
    files = []
    for num, kinds in segs.items():
        if source in kinds:
            files.append((num, kinds[source]))
    if not files:
        other = "rlog" if source == "qlog" else "qlog"
        raise RuntimeError(f"No {source} files downloaded for this route" +
                           (f" (try {other})" if any(other in k for k in segs.values()) else ""))
    sig = _signature([f for _, f in files]) + [[f"dbc:{Path(p).name}", Path(p).stat().st_size]
                                                for p in (dbc_paths or [])]
    idx_path = out_dir / "index.json"
    if idx_path.exists():
        try:
            if json.loads(idx_path.read_text()).get("signature") == sig:
                return SignalStore(out_dir)
        except Exception:
            pass

    if job:
        job.update(0.01, f"Parsing {len(files)} {source} segments")
    results: dict[int, dict] = {}
    workers = workers or max(1, min(len(files), (os.cpu_count() or 2) - 1, 8))
    meta: dict = {}
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                             initargs=(str(schema_dir), [str(p) for p in (dbc_paths or [])])) as ex:
        futs = {ex.submit(parse_segment, str(f)): num for num, f in files}
        done = 0
        for fut in futs:
            num = futs[fut]
            try:
                r = fut.result()
                meta.update(r.pop("__meta__", {}))
                results[num] = r
            except Exception as e:
                results[num] = {}
                print(f"segment {num} failed: {e}")
            done += 1
            if job:
                job.update(0.02 + 0.85 * done / len(files), f"Parsed segment {num} ({done}/{len(files)})")

    write_store(results, out_dir, sig, meta, dbc=[Path(p).stem for p in (dbc_paths or [])])
    store = SignalStore(out_dir)
    if job:
        job.update(0.95, "Computing drive stats")
    return store


def write_store(results: dict[int, dict], out_dir: Path, signature=None, meta: dict | None = None,
                dbc: list | None = None):
    """Merge per-segment columns into one store. results: {seg_num: {which: {"t", "cols"}}}"""
    out_dir.mkdir(parents=True, exist_ok=True)
    # time zero: chosen so that segment k starts at ~60*k seconds (keeps video in sync)
    t0 = None
    for num in sorted(results):
        firsts = [int(w["t"][0]) for w in results[num].values() if len(w["t"])]
        if firsts:
            t0 = min(firsts) - int(num * SEG_SECONDS * 1e9)
            break
    if t0 is None:
        raise RuntimeError("No messages could be read from these logs.")

    whiches = sorted({w for r in results.values() for w in r})
    tmp = out_dir / "data.bin.tmp"
    index = {"times": {}, "signals": {}, "t0_ns": t0, "signature": signature, "built": time.time(),
             "segments": sorted(results), "dbc": dbc or []}
    off = 0
    with open(tmp, "wb") as fh:
        def put(arr: np.ndarray):
            nonlocal off
            b = np.ascontiguousarray(arr).tobytes()
            pad = (-off) % 8
            if pad:
                fh.write(b"\0" * pad)
                off += pad
            start = off
            fh.write(b)
            off += len(b)
            return start

        for which in whiches:
            parts = [(num, results[num][which]) for num in sorted(results) if which in results[num]]
            t = np.concatenate([(p["t"] - t0) / 1e9 for _, p in parts]).astype("<f8")
            order = np.argsort(t, kind="stable")
            t = t[order]
            index["times"][which] = [put(t), len(t)]
            keys = []
            for _, p in parts:
                for k in p["cols"]:
                    if k not in keys:
                        keys.append(k)
            for k in keys:
                kind = None
                for _, p in parts:
                    if k in p["cols"]:
                        kind = "cat" if p["cols"][k][0] == "cat" or kind == "cat" else (kind or "num")
                if kind == "cat":
                    vals: list = []
                    for _, p in parts:
                        n = len(p["t"])
                        c = p["cols"].get(k)
                        if c is None:
                            vals.extend([None] * n)
                        elif c[0] == "cat":
                            vals.extend(c[1])
                        else:
                            vals.extend([None if math.isnan(x) else str(x) for x in c[1]])
                    labels = []
                    lut = {}
                    codes = np.full(len(vals), np.nan, dtype="<f4")
                    too_many = False
                    for i, v in enumerate(vals):
                        if v is None:
                            continue
                        c = lut.get(v)
                        if c is None:
                            if len(labels) >= MAX_CATEGORIES:
                                too_many = True
                                break
                            c = lut[v] = len(labels)
                            labels.append(v)
                        codes[i] = c
                    if too_many:
                        continue  # free text (e.g. log strings) – not plottable
                    codes = codes[order]
                    index["signals"][k] = {"which": which, "off": put(codes), "n": len(codes), "dtype": "<f4",
                                           "labels": labels, "valid": int((~np.isnan(codes)).sum())}
                else:
                    arrs = []
                    for _, p in parts:
                        c = p["cols"].get(k)
                        arrs.append(c[1] if c is not None else np.full(len(p["t"]), np.nan))
                    v = np.concatenate(arrs)[order]
                    v32 = v.astype("<f4")
                    with np.errstate(invalid="ignore", over="ignore"):
                        scale = np.nanmax(np.abs(v)) if np.any(~np.isnan(v)) else 0.0
                        err = np.nanmax(np.abs(v - v32.astype(np.float64))) if scale else 0.0
                    keep64 = (not np.isfinite(scale)) or scale > 1e6 or (scale and err / scale > 1e-7 and scale > 10)
                    arr = v.astype("<f8") if keep64 else v32
                    index["signals"][k] = {"which": which, "off": put(arr), "n": len(arr),
                                           "dtype": "<f8" if keep64 else "<f4",
                                           "valid": int((~np.isnan(v)).sum())}
                    if meta and k in meta:
                        index["signals"][k].update(meta[k])
    for attempt in range(10):          # Windows: antivirus / an old reader can hold it briefly
        try:
            os.replace(tmp, out_dir / "data.bin")
            break
        except PermissionError:
            if attempt == 9:
                raise
            import gc
            gc.collect()
            time.sleep(0.5 + attempt * 0.5)
    (out_dir / "index.json").write_text(json.dumps(index))


# ---------------------------------------------------------------- stats
def _first(store: SignalStore, paths):
    for p in paths:
        r = store.get_valid(p)
        if r is not None and len(r[0]):
            return p, r
    return None, None


def _step_at(t_src, v_src, t_query):
    """Zero-order hold of v_src sampled at t_query."""
    i = np.searchsorted(t_src, t_query, side="right") - 1
    i = np.clip(i, 0, len(v_src) - 1)
    out = v_src[i].astype(np.float64)
    out[t_query < t_src[0]] = np.nan
    return out


def _cat_changes(store, path):
    r = store.get_valid(path)
    if r is None:
        return []
    t, v = r
    lab = store.labels(path) or []
    out = []
    prev = None
    for ti, vi in zip(t, v):
        s = lab[int(vi)] if 0 <= int(vi) < len(lab) else None
        if s != prev:
            out.append((float(ti), s))
            prev = s
    return out


GPS_MAX_ACCURACY_M = 50.0     # drop fixes the receiver itself says are worse than this
GPS_MAX_SPEED_MS = 90.0       # ~200 mph: anything faster between two fixes is a glitch
STATS_VERSION = 2             # bump when compute_stats changes; old stats are recomputed


def _haversine(lat1, lon1, lat2, lon2) -> float:
    r = math.pi / 180
    a = math.sin((lat2 - lat1) * r / 2) ** 2 + math.cos(lat1 * r) * math.cos(lat2 * r) * math.sin((lon2 - lon1) * r / 2) ** 2
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(a)))


def compute_stats(store: SignalStore) -> dict:
    tmin, tmax = math.inf, -math.inf
    for w in store.index["times"]:
        t = store.times(w)
        if t is not None and len(t):
            tmin, tmax = min(tmin, float(t[0])), max(tmax, float(t[-1]))
    if not math.isfinite(tmin):
        tmin = tmax = 0.0
    stats: dict = {"t_start": tmin, "t_end": tmax, "duration_s": max(0.0, tmax - tmin), "stats_version": STATS_VERSION}

    def cat_first(paths):
        for p in paths:
            ch = [c for c in _cat_changes(store, p) if c[1]]
            if ch:
                return ch[0][1]
        return None

    stats["car"] = cat_first(["/carParams/carFingerprint"])
    stats["brand"] = cat_first(["/carParams/brand", "/carParams/carName"])
    stats["version"] = cat_first(["/initData/version"])
    stats["branch"] = cat_first(["/initData/gitBranch"])
    stats["commit"] = (cat_first(["/initData/gitCommit"]) or "")[:10] or None
    stats["dongle_id"] = cat_first(["/initData/dongleId"])
    stats["openpilot_long"] = None
    r = store.get_valid("/carParams/openpilotLongitudinalControl")
    if r is not None and len(r[1]):
        stats["openpilot_long"] = bool(r[1][0])

    # wall clock start. The device's own clock can be wrong at the start of a drive (after a reboot
    # with no internet it falls back to a fixed date until it syncs), so GPS time wins when the two
    # disagree; GPS fixes report their own satellite time.
    wall = None
    r = store.get_valid("/initData/wallTimeNanos")
    if r is not None and len(r[1]) and r[1][0] > 1.5e18:
        wall = r[1][0] / 1e6 - (r[0][0] - tmin) * 1000
    gps = None
    for p in ("/gpsLocationExternal/unixTimestampMillis", "/gpsLocation/unixTimestampMillis"):
        r = store.get_valid(p)
        if r is not None:
            ok = (r[1] > 1.5e12) & (r[1] < 4e12)
            if ok.any():
                i = int(np.argmax(ok))
                gps = r[1][i] - (r[0][i] - tmin) * 1000
                break
    if gps is not None and (wall is None or abs(gps - wall) > 120_000):
        wall = gps
    stats["start_unix_ms"] = wall

    # speed / distance
    _, sp = _first(store, ["/carState/vEgo"])
    if sp is not None:
        t, v = sp
        stats["distance_m"] = float(np.trapezoid(np.abs(v), t)) if hasattr(np, "trapezoid") else float(np.trapz(np.abs(v), t))
        stats["max_speed_ms"] = float(np.nanmax(v))
        moving = v > 0.5
        stats["moving_s"] = float(np.sum(np.diff(t)[moving[:-1]])) if len(t) > 1 else 0.0
    else:
        stats["distance_m"] = stats["max_speed_ms"] = stats["moving_s"] = None

    # engagement
    eng_path, eng = _first(store, ["/selfdriveState/enabled", "/controlsState/enabled"])
    intervals, diseng = [], []
    if eng is not None:
        t, v = eng
        on = v > 0.5
        start = None
        for i in range(len(t)):
            if on[i] and start is None:
                start = t[i]
            elif not on[i] and start is not None:
                intervals.append([float(start), float(t[i])])
                start = None
        if start is not None:
            intervals.append([float(start), float(t[-1])])
        eng_time = sum(e - s for s, e in intervals)
        stats["engaged_s"] = eng_time
        stats["engaged_pct"] = 100.0 * eng_time / stats["duration_s"] if stats["duration_s"] else 0.0
        if sp is not None:
            st, sv = sp
            e_at = _step_at(t, on.astype(float), st)
            e_at = np.nan_to_num(e_at)
            dt = np.diff(st, prepend=st[0])
            stats["engaged_distance_m"] = float(np.sum(np.abs(sv) * dt * e_at))
        # disengagement causes
        alert_path = "/selfdriveState/alertText1" if store.get("/selfdriveState/alertText1") else "/controlsState/alertText1"
        alert_changes = [c for c in _cat_changes(store, alert_path) if c[1]]

        def pressed(path, at):
            r = store.get_valid(path)
            if r is None:
                return False
            m = (r[0] >= at - 0.6) & (r[0] <= at + 0.1)
            return bool(np.any(r[1][m] > 0.5))

        for s, e in intervals:
            if e >= t[-1] - 0.01:
                continue
            cause = "other"
            if pressed("/carState/brakePressed", e) or pressed("/carState/regenBraking", e):
                cause = "brake"
            elif pressed("/carState/gasPressed", e):
                cause = "gas"
            elif pressed("/carState/steeringPressed", e):
                cause = "steering"
            else:
                r = store.get_valid("/carState/cruiseState/enabled")
                if r is not None:
                    m = (r[0] >= e - 0.6) & (r[0] <= e + 0.3)
                    if np.any(r[1][m] < 0.5):
                        cause = "cruise off"
            near = [a for a in alert_changes if e - 5 <= a[0] <= e + 1]
            diseng.append({"t": e, "cause": cause, "alert": near[-1][1] if near else None})
    else:
        stats["engaged_s"] = stats["engaged_pct"] = stats["engaged_distance_m"] = None
    stats["engaged_intervals"] = intervals
    stats["disengagements"] = diseng
    stats["engagements"] = len(intervals)

    # alerts (deduplicated change points)
    alerts = []
    for p, sp2 in (("/selfdriveState/alertText1", "/selfdriveState/alertText2"),
                   ("/controlsState/alertText1", "/controlsState/alertText2")):
        ch = _cat_changes(store, p)
        if ch:
            sub = dict(_cat_changes(store, sp2))
            status = _cat_changes(store, p.rsplit("/", 1)[0] + "/alertStatus")
            for t_, txt in ch:
                if txt:
                    st = [s for (ts, s) in status if ts <= t_ + 0.05]
                    alerts.append({"t": t_, "text": txt, "sub": sub.get(t_), "status": st[-1] if st else None})
            break
    stats["alerts"] = alerts[:2000]

    # lane changes
    lc = []
    for t_, s in _cat_changes(store, "/modelV2/meta/laneChangeState"):
        if s == "laneChangeStarting":
            d = _cat_changes(store, "/modelV2/meta/laneChangeDirection")
            dd = [x for (ts, x) in d if ts <= t_ + 0.05]
            lc.append({"t": t_, "dir": dd[-1] if dd else None})
    stats["lane_changes"] = lc

    # gps track (<= ~1 Hz). Only real fixes: before the receiver locks on (often the first
    # 15-120 s of a drive) it still publishes positions, with hasFix=0, 0 satellites and
    # horizontalAccuracy = 4294967 m ("unknown"); those are what made the map jump.
    track = []
    gps_quality = None
    for base in ("/gpsLocationExternal", "/gpsLocation"):
        la, lo = store.get_valid(base + "/latitude"), store.get_valid(base + "/longitude")
        if la is None or lo is None or not len(la[0]):
            continue
        t = la[0]
        lat = la[1]
        lon = _step_at(lo[0], lo[1], t)
        ok = (np.abs(lat) > 0.01) & (np.abs(lon) > 0.01) & (np.abs(lat) <= 90)
        fix = store.get_valid(base + "/hasFix")
        if fix is not None and len(fix[0]):
            ok &= np.nan_to_num(_step_at(fix[0], fix[1], t)) > 0.5
        acc = store.get_valid(base + "/horizontalAccuracy")
        if acc is not None and len(acc[0]):
            ok &= np.nan_to_num(_step_at(acc[0], acc[1], t), nan=1e9) < GPS_MAX_ACCURACY_M
        n_all = int(len(t))
        t, lat, lon = t[ok], lat[ok], lon[ok]
        # backstop: drop any point that would need an impossible speed from the last kept one
        if len(t) > 1:
            keep_ok = [0]
            for i in range(1, len(t)):
                j = keep_ok[-1]
                d = _haversine(lat[j], lon[j], lat[i], lon[i])
                if d / max(t[i] - t[j], 1e-3) <= GPS_MAX_SPEED_MS or d < 30:
                    keep_ok.append(i)
            t, lat, lon = t[keep_ok], lat[keep_ok], lon[keep_ok]
        if not len(t):
            continue
        keep = [0]
        for i in range(1, len(t)):
            if t[i] - t[keep[-1]] >= 1.0:
                keep.append(i)
        e_at = _step_at(eng[0], (eng[1] > 0.5).astype(float), t[keep]) if eng is not None else np.zeros(len(keep))
        track = [[round(float(t[i]), 2), round(float(lat[i]), 6), round(float(lon[i]), 6), int(e_at[j] > 0.5)]
                 for j, i in enumerate(keep)]
        gps_quality = {"source": base.strip("/"), "samples": n_all, "good": int(len(t)),
                       "first_fix_s": round(float(t[0] - tmin), 1)}
        break
    stats["gps_quality"] = gps_quality
    stats["gps"] = track

    # device health
    r = store.get_valid("/deviceState/maxTempC")
    stats["max_temp_c"] = float(np.nanmax(r[1])) if r is not None and len(r[1]) else None
    return stats


def values_at(store: SignalStore, t: float, prefix: str = "", limit: int = 5000) -> dict:
    """Zero-order-hold value of every signal under `prefix` at time t."""
    out = {}
    for p, s in store.index["signals"].items():
        if prefix and not p.startswith(prefix):
            continue
        tt = store.times(s["which"])
        if tt is None or not len(tt) or t < tt[0]:
            continue
        i = int(np.searchsorted(tt, t, side="right")) - 1
        v = float(store._arr(s["off"], s["n"], s["dtype"])[i])
        if math.isnan(v):
            continue
        if "labels" in s:
            iv = int(v)
            out[p] = s["labels"][iv] if 0 <= iv < len(s["labels"]) else None
        elif "values" in s and float(v).is_integer() and str(int(v)) in s["values"]:
            out[p] = s["values"][str(int(v))]
        else:
            out[p] = round(v, 6)
        if len(out) >= limit:
            break
    return out
