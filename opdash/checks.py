"""Checks that the programs and Python libraries opdash needs are installed.

Run at startup (printed in the console window) and shown in the app (a banner, plus the
Device tab's "System check"). Required pieces stop opdash from starting; optional ones only
disable the features that need them."""
from __future__ import annotations

import importlib
import shutil
import subprocess
import sys

# (import name, pip package, what needs it, required)
PY_LIBS = [
    ("starlette", "starlette", "the web server", True),
    ("uvicorn", "uvicorn", "the web server", True),
    ("numpy", "numpy", "plots and parsing logs", True),
    ("zstandard", "zstandard", "reading drive logs (.zst)", True),
    ("capnp", "pycapnp", "parsing drive logs (rlog / qlog)", False),
]

# (program, what needs it, how to install on Windows, required)
PROGRAMS = [
    ("ffmpeg", "stitching and exporting video", "winget install Gyan.FFmpeg", False),
    ("ffprobe", "reading video lengths (comes with ffmpeg)", "winget install Gyan.FFmpeg", False),
    ("ssh", "syncing drives from your comma over Wi-Fi",
     "Settings > System > Optional features > add OpenSSH Client", False),
]


def _version(cmd: list[str]) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        line = (p.stdout or p.stderr).strip().splitlines()
        return line[0][:80] if line else ""
    except Exception:
        return ""


def run_checks() -> list[dict]:
    out = []
    ok_py = sys.version_info >= (3, 10)
    out.append({"name": "Python", "kind": "python", "ok": ok_py, "required": True,
                "detail": sys.version.split()[0], "needed_for": "opdash itself",
                "fix": "" if ok_py else "Install Python 3.10 or newer from python.org"})
    for mod, pkg, why, req in PY_LIBS:
        try:
            m = importlib.import_module(mod)
            out.append({"name": pkg, "kind": "python", "ok": True, "required": req,
                        "detail": str(getattr(m, "__version__", "")), "needed_for": why, "fix": ""})
        except Exception as e:
            out.append({"name": pkg, "kind": "python", "ok": False, "required": req,
                        "detail": f"{type(e).__name__}: {e}"[:120], "needed_for": why,
                        "fix": f"pip install {pkg}"})
    for prog, why, fix, req in PROGRAMS:
        path = shutil.which(prog)
        ver = _version([prog, "-version"] if prog.startswith("ff") else [prog, "-V"]) if path else ""
        out.append({"name": prog, "kind": "program", "ok": bool(path), "required": req,
                    "detail": ver or (path or "not found on PATH"), "needed_for": why,
                    "fix": "" if path else fix})
    return out


def report(results: list[dict]) -> tuple[str, bool]:
    """Console text, and whether opdash can start (every required piece present)."""
    lines, can_start = [], True
    for r in results:
        if r["ok"]:
            continue
        tag = "MISSING (required)" if r["required"] else "missing"
        lines.append(f"  [{tag}] {r['name']}: needed for {r['needed_for']}.  Fix: {r['fix']}")
        can_start = can_start and not r["required"]
    if not lines:
        return "opdash system check: everything installed.", True
    head = "opdash system check found problems:"
    tail = ("  After installing a program, close and reopen this window so PATH updates."
            if any(r["kind"] == "program" and not r["ok"] for r in results) else "")
    return "\n".join([head] + lines + ([tail] if tail else [])), can_start
