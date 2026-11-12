"""Minimal DBC parser + vectorized CAN decoder (classic CAN and CAN-FD).

Only what's needed to turn raw frames from openpilot logs into time series:
messages, signals (Intel/Motorola, signed/unsigned, factor/offset, unit), value tables
(VAL_) and simple multiplexing (one multiplexer per message).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

BO_RE = re.compile(r"^BO_\s+(\d+)\s+(\w+)\s*:\s*(\d+)\s+(\w+)")
SG_RE = re.compile(r"^\s*SG_\s+(\w+)\s*(M|m\d+)?\s*:\s*(\d+)\|(\d+)@([01])([+-])\s*"
                   r"\(([^,]+),([^)]+)\)\s*\[([^|]*)\|([^\]]*)\]\s*\"([^\"]*)\"")
VAL_RE = re.compile(r"^VAL_\s+(\d+)\s+(\w+)\s+(.*);")
VAL_PAIR = re.compile(r"(-?\d+(?:\.\d+)?)\s+\"([^\"]*)\"")
CM_SG_RE = re.compile(r'^CM_\s+SG_\s+(\d+)\s+(\w+)\s+"((?:[^"\\\\]|\\\\.)*)"\s*;', re.M | re.S)


@dataclass
class Signal:
    name: str
    start: int
    length: int
    little: bool
    signed: bool
    factor: float
    offset: float
    unit: str
    mux: int | None = None          # value of the multiplexer this signal belongs to
    is_mux: bool = False
    values: dict = field(default_factory=dict)   # raw int -> label
    comment: str = ""


@dataclass
class Message:
    id: int
    name: str
    size: int
    signals: list[Signal] = field(default_factory=list)


class DBC:
    def __init__(self):
        self.messages: dict[int, Message] = {}
        self.names: list[str] = []
        # messages that only apply on one bus: files named "<name>.bus<N>.dbc"
        # (e.g. a radar's private CAN, whose IDs mean something else on the car's main bus)
        self.bus_messages: dict[int, dict[int, Message]] = {}

    @classmethod
    def load(cls, paths: list[Path]) -> "DBC":
        db = cls()
        for p in paths:
            p = Path(p)
            m = re.search(r"\.bus(\d+)\.dbc$", p.name, re.I)
            if m:
                part = cls()
                part._parse(p)
                db.bus_messages.setdefault(int(m.group(1)), {}).update(part.messages)
            else:
                db._parse(p)
            db.names.append(p.stem)
        return db

    def lookup(self, bus: int, addr: int) -> "Message | None":
        scoped = self.bus_messages.get(bus)
        if scoped and addr in scoped:
            return scoped[addr]
        return self.messages.get(addr)

    def _parse(self, path: Path):
        cur = None
        text = path.read_text(errors="replace")
        for line in text.splitlines():
            m = BO_RE.match(line)
            if m:
                mid = int(m.group(1)) & 0x1FFFFFFF  # strip the extended-id flag
                cur = Message(mid, m.group(2), int(m.group(3)))
                self.messages[mid] = cur          # later files override earlier ones
                continue
            m = SG_RE.match(line)
            if m and cur is not None:
                mux = m.group(2)
                s = Signal(m.group(1), int(m.group(3)), int(m.group(4)), m.group(5) == "1", m.group(6) == "-",
                           float(m.group(7)), float(m.group(8)), m.group(11),
                           mux=int(mux[1:]) if mux and mux.startswith("m") else None, is_mux=mux == "M")
                cur.signals.append(s)
                continue
            if line.strip() == "":
                cur = None
            m = VAL_RE.match(line)
            if m:
                msg = self.messages.get(int(m.group(1)) & 0x1FFFFFFF)
                if msg:
                    for s in msg.signals:
                        if s.name == m.group(2):
                            s.values = {int(float(a)): b for a, b in VAL_PAIR.findall(m.group(3))}
        self._comments(text)

    def _comments(self, text: str):
        for m in CM_SG_RE.finditer(text):
            msg = self.messages.get(int(m.group(1)) & 0x1FFFFFFF)
            if msg:
                for sg in msg.signals:
                    if sg.name == m.group(2):
                        sg.comment = " ".join(m.group(3).split())

    def ids(self) -> set[int]:
        return set(self.messages)


INVALID_WORDS = {"empty", "invalid", "n/a", "na", "sna", "not available", "unavailable", "error", "init"}


def _extract(data: np.ndarray, sig: Signal) -> np.ndarray:
    """data: uint8 [n, size]. Returns float64 [n] physical values. Raw values whose VAL_ name
    is "empty"/"invalid"/"SNA"/... become NaN, so plots show a gap instead of a fake value."""
    n, size = data.shape
    if sig.little:
        lo, hi = sig.start, sig.start + sig.length - 1
    else:
        # Motorola: start = MSB in "sawtooth" numbering. Convert to a position in the
        # big-endian bit string (bit 0 = MSB of byte 0) and read forward.
        msb = (sig.start // 8) * 8 + (7 - sig.start % 8)
        lo, hi = msb, msb + sig.length - 1
    if hi >= size * 8 or sig.length > 64:
        return np.full(n, np.nan)
    if sig.little:
        b0, b1 = lo // 8, hi // 8
        chunk = data[:, b0:b1 + 1].astype(np.uint64)
        raw = np.zeros(n, dtype=np.uint64)
        for i in range(chunk.shape[1]):
            raw |= chunk[:, i] << np.uint64(8 * i)
        raw >>= np.uint64(lo - 8 * b0)
    else:
        b0, b1 = lo // 8, hi // 8
        chunk = data[:, b0:b1 + 1].astype(np.uint64)
        raw = np.zeros(n, dtype=np.uint64)
        for i in range(chunk.shape[1]):
            raw = (raw << np.uint64(8)) | chunk[:, i]
        total = 8 * (b1 - b0 + 1)
        raw >>= np.uint64(total - 1 - (hi - 8 * b0))
    mask = np.uint64((1 << sig.length) - 1) if sig.length < 64 else np.uint64(0xFFFFFFFFFFFFFFFF)
    raw &= mask
    bad = None
    if sig.values:
        inv = [k for k, v in sig.values.items() if str(v).strip().lower() in INVALID_WORDS]
        if inv:
            bad = np.isin(raw, np.array([k & ((1 << sig.length) - 1) for k in inv], dtype=np.uint64))
    if sig.signed:
        v = raw.astype(np.int64)
        sign = np.int64(1) << np.int64(sig.length - 1)
        v = np.where(v & sign, v - (sign << np.int64(1)), v).astype(np.float64)
    else:
        v = raw.astype(np.float64)
    v = v * sig.factor + sig.offset
    if bad is not None:
        v[bad] = np.nan
    return v


def compress_steps(t: np.ndarray, v: np.ndarray):
    """Keep only samples where the value changes (plus the sample just before each
    change, and the last one). Exact for step/hold plotting, tiny for slow signals."""
    if len(v) < 3:
        return t, v
    eq = (v[1:] == v[:-1]) | (np.isnan(v[1:]) & np.isnan(v[:-1]))
    keep = np.ones(len(v), dtype=bool)
    keep[1:-1] = ~(eq[:-1] & eq[1:])   # drop i when equal to both neighbours
    return t[keep], v[keep]


def decode_frames(frames: dict, dbc: DBC | None, raw_bytes: bool = True) -> dict:
    """frames: {(bus, addr): (t float64[n], data uint8[n, size])}
    Returns {which: {"t": int64 ns-like array, "cols": {path: ("num", arr)}}, ...} with one
    `which` per signal so each keeps only its own change points.
    Also returns per-signal unit / value names at key "__meta__": {path: {"unit", "values"}}."""
    out: dict = {}
    meta: dict = {}
    for (bus, addr), (t, data) in frames.items():
        msg = dbc.lookup(bus, addr) if dbc else None
        if msg is not None:
            mux_sig = next((s for s in msg.signals if s.is_mux), None)
            mux_val = _extract(data, mux_sig) if mux_sig else None
            for s in msg.signals:
                v = _extract(data, s)
                tt = t
                if s.mux is not None and mux_val is not None:
                    sel = mux_val == s.mux
                    if not sel.any():
                        continue
                    tt, v = t[sel], v[sel]
                if np.all(np.isnan(v)):
                    continue
                tt, v = compress_steps(tt, v)
                path = f"/can/{bus}/{msg.name}/{s.name}"
                out[path] = {"t": tt, "cols": {path: ("num", v)}}
                m = {}
                if s.unit:
                    m["unit"] = s.unit
                if s.values:
                    m["values"] = {str(k): v for k, v in s.values.items()}
                if s.comment:
                    m["comment"] = s.comment
                if m:
                    meta[path] = m
        elif raw_bytes:
            # not in the DBC: keep each byte that ever changes, for reverse engineering
            name = f"0x{addr:X}"
            for i in range(data.shape[1]):
                col = data[:, i]
                if col.min() == col.max():
                    continue
                tt, v = compress_steps(t, col.astype(np.float64))
                path = f"/can/{bus}/{name}/b{i}"
                out[path] = {"t": tt, "cols": {path: ("num", v)}}
    out["__meta__"] = meta
    return out


def pick_dbc(seen: dict[int, set[int]], candidates: list[Path]) -> Path | None:
    """Choose the DBC that best explains the addresses seen on the car's buses."""
    best, best_score = None, 0.0
    all_seen = set().union(*seen.values()) if seen else set()
    for p in candidates:
        try:
            ids = DBC.load([p]).ids()
        except Exception:
            continue
        if not ids:
            continue
        hit = len(ids & all_seen)
        score = hit * (hit / len(ids))
        if score > best_score:
            best, best_score = p, score
    return best
