"""Talk to the comma device over SSH (system OpenSSH client) and mirror segments.

Everything goes through the user's own `ssh` binary, so whatever key / agent /
~/.ssh/config already works for `ssh comma@<ip>` works here too. Files are pulled
with `tar` streamed over the SSH connection, which needs nothing extra on either side.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import tarfile
import threading
import time
from collections import defaultdict
from pathlib import Path

from .config import FILE_KINDS, Config, kind_of
from .routes import split_segment

SEGMENT_RE = re.compile(r"^.+--\d+$")


class DeviceError(RuntimeError):
    pass


class _RateLimit:
    """Caps how fast a stream is read. Reading slower makes ssh's TCP window fill, so the
    device sends slower too. cap_fn returns MB/s (read every call, so a new setting applies
    mid-copy); 0 or blank = no cap."""

    def __init__(self, cap_fn):
        self.cap_fn = cap_fn
        self.next = time.monotonic()
        self._win = []          # (time, bytes) for the shown rate

    def cap_mb(self) -> float:
        try:
            return max(0.0, float(self.cap_fn() or 0))
        except (TypeError, ValueError):
            return 0.0

    def wait(self, nbytes: int):
        now = time.monotonic()
        self._win.append((now, nbytes))
        while self._win and now - self._win[0][0] > 5:
            self._win.pop(0)
        cap = self.cap_mb() * 1e6
        if not cap:
            self.next = now
            return
        # each chunk books its share of time; never bank more than 0.5 s of idle as a burst
        self.next = max(self.next, now - 0.5) + nbytes / cap
        if self.next > now:
            time.sleep(self.next - now)

    def rate(self) -> float:
        if len(self._win) < 2:
            return 0.0
        span = self._win[-1][0] - self._win[0][0]
        return sum(b for _, b in self._win[1:]) / span if span > 0 else 0.0


class _drain(threading.Thread):
    """Keep reading a pipe (ssh's stderr) in the background, remembering the last lines."""

    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe, self.lines = pipe, []
        self.start()

    def run(self):
        try:
            for raw in iter(self.pipe.readline, b""):
                line = raw.decode(errors="replace").strip()
                if line:
                    self.lines = (self.lines + [line])[-20:]
        except Exception:
            pass

    def last(self) -> str:
        return self.lines[-1] if self.lines else ""


class Device:
    """One comma device reached over SSH. `spec` is its entry in config["devices"]:
    {"id", "name", "host", "user", "port", "ssh_key", "dongle_id", "auto_sync"}."""

    def __init__(self, cfg: Config, spec: dict | None = None):
        self.cfg = cfg
        self.spec = spec or {}
        self.last_info: dict | None = None
        self.last_seen: float | None = None
        self.transferring = False
        self.remote_cache: dict | None = None
        self.skipped: list[str] = []

    @property
    def id(self) -> str:
        return self.spec.get("id", "")

    @property
    def name(self) -> str:
        return self.spec.get("name") or self.spec.get("host") or "device"

    # ---------- ssh plumbing ----------
    def _ssh_argv(self, remote_cmd: str, timeout: int = 6) -> list[str]:
        c, d = self.cfg, self.spec
        if not d.get("host"):
            raise DeviceError("No device IP set. Open the Device tab and enter it.")
        argv = shlex.split(c["ssh_command"]) + [
            "-p", str(d.get("port") or 22),
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={timeout}",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=6",      # ride out a minute of Wi-Fi stalls before giving up
        ]
        if d.get("ssh_key"):
            argv += ["-i", os.path.expanduser(d["ssh_key"])]
        argv += [f'{d.get("user") or "comma"}@{d["host"]}', remote_cmd]
        return argv

    TRANSIENT = ("timed out", "timeout", "not responding", "connection reset", "connection closed",
                 "broken pipe", "send disconnect", "network is unreachable", "no route to host")

    def run(self, remote_cmd: str, timeout: int = 45, tries: int = 3, stdin: bytes | None = None) -> str:
        """Run a command on the device. Wi-Fi hiccups (timeouts, resets) are retried a few times
        with a short pause; real errors (bad key, wrong command) fail at once."""
        last = None
        for attempt in range(tries):
            if attempt:
                time.sleep(3 * attempt)
            try:
                # never let ssh share opdash's console input: on Windows that can hang it
                io = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
                p = subprocess.run(self._ssh_argv(remote_cmd, timeout=10), capture_output=True, timeout=timeout, **io)
            except FileNotFoundError:
                raise DeviceError("`ssh` was not found on this computer. Install OpenSSH client.")
            except subprocess.TimeoutExpired:
                last = "Timed out talking to the device."
                continue
            if p.returncode == 0:
                self.last_seen = time.time()
                return p.stdout.decode(errors="replace")
            err = p.stderr.decode(errors="replace").strip().splitlines()
            last = err[-1] if err else f"ssh exited with {p.returncode}"
            if not any(t in last.lower() for t in self.TRANSIENT):
                raise DeviceError(last)
        raise DeviceError(f"{last} (tried {tries} times; the device may have dropped off Wi-Fi)")

    def reboot(self):
        """Reboot the comma device. Refused while driving."""
        info = self.info()
        if info.get("onroad"):
            raise DeviceError("The car is on (onroad); not rebooting while driving.")
        try:
            self.run("sudo -n reboot", timeout=15, tries=1)
        except DeviceError as e:
            # the connection usually dies as the device goes down: that's success
            if not any(t in str(e).lower() for t in self.TRANSIENT + ("closed by remote host", "exit")):
                raise
        self.last_info = None
        return {"ok": True}

    def wifi(self) -> dict:
        """Which band / channel / signal the device's Wi-Fi is on."""
        out = self.run("nmcli -t -f IN-USE,SSID,CHAN,FREQ,RATE,SIGNAL dev wifi 2>/dev/null | grep '^\\*'; "
                       "dmesg 2>/dev/null | tail -300 | grep -c 'CH_WIDTH changed' || true", timeout=30)
        lines = [l for l in out.splitlines() if l.strip()]
        res = {"raw": out.strip(), "ssid": None, "channel": None, "freq_mhz": None, "signal": None, "band": None,
               "width_warnings_recent": None}
        for l in lines:
            if l.startswith("*:"):
                parts = l.split(":")
                if len(parts) >= 6:    # *:SSID:CHAN:FREQ:RATE:SIGNAL
                    res.update(ssid=parts[1], channel=parts[2], freq_mhz=int(parts[3].split()[0] or 0),
                               signal=int(parts[5] or 0))
                    res["band"] = "5 GHz" if res["freq_mhz"] >= 4900 else "2.4 GHz"
            elif l.strip().isdigit():
                res["width_warnings_recent"] = int(l.strip())
        return res

    # ---------- diagnostics ----------
    DIAG_SCRIPT = r"""
S() { echo; echo "## $1"; }
S "time / load"; date; uptime; cat /proc/loadavg
S "memory"; free -m 2>/dev/null || head -5 /proc/meminfo
S "wifi link"; (iw dev wlan0 link || sudo -n iw dev wlan0 link) 2>&1 | head -20
S "wifi power save"; (iw dev wlan0 get power_save || sudo -n iw dev wlan0 get power_save) 2>&1
S "wifi quality"; cat /proc/net/wireless 2>/dev/null
S "networkmanager"; nmcli -t -f DEVICE,STATE,CONNECTION dev 2>&1 | head; nmcli -t -f IN-USE,SSID,CHAN,FREQ,RATE,SIGNAL dev wifi 2>&1 | grep '^\*' | head -3
S "traffic over 5 s (bytes/s rx tx per interface)"
a=$(awk 'NR>2{gsub(":","",$1); print $1, $2, $10}' /proc/net/dev); sleep 5; b=$(awk 'NR>2{gsub(":","",$1); print $1, $2, $10}' /proc/net/dev)
join <(echo "$a" | sort) <(echo "$b" | sort) | awk '{rx=($4-$2)/5; tx=($5-$3)/5; if (rx>1000||tx>1000) printf "%-8s rx %8.0f KB/s  tx %8.0f KB/s\n", $1, rx/1024, tx/1024}'
S "busy processes"; top -bn1 -o %CPU 2>/dev/null | sed -n '7,20p' || ps -eo pid,pcpu,pmem,comm --sort=-pcpu | head -15
S "openpilot upload / cleanup"; ps -eo pid,etime,pcpu,args | grep -E 'uploader|deleter|athena|loggerd' | grep -v grep
S "disk"; df -h /data 2>/dev/null; cat /proc/pressure/io 2>/dev/null; vmstat 1 3 2>/dev/null
S "sshd"; ps -eo pid,etime,args | grep -E '[s]shd' | head; ss -tn state established '( sport = :22 )' 2>/dev/null | tail -n +2 | wc -l | sed 's/^/ssh connections: /'
S "listing the drives folder (what opdash does first)"
cd /data/media/0/realdata 2>/dev/null && { s=$(date +%s.%N); n=$(find . -mindepth 2 -maxdepth 2 -type f | wc -l); e=$(date +%s.%N); echo "$n files, $(ls | wc -l) segment folders, took $(echo "$e - $s" | bc 2>/dev/null || awk "BEGIN{print $e-$s}") s"; }
S "kernel: recent wifi / network messages"; (dmesg 2>/dev/null || sudo -n dmesg 2>/dev/null) | grep -iE 'wlan|wifi|cnss|ath|qca|wcn|deauth|disassoc|beacon|roam|link (is )?down' | tail -25
"""

    def diagnose(self) -> dict:
        """Read-only checks: ping from this computer, then a fixed script on the device."""
        import platform
        out = {"host": self.spec.get("host"), "ping": None, "ping_big": None, "bulk": [], "device": None,
               "ssh_seconds": None, "error": None}
        host = self.spec.get("host") or ""
        if host:
            win = platform.system() == "Windows"
            cmd = ["ping", "-n", "30", "-w", "1000", host] if win else ["ping", "-c", "30", "-i", "0.5", "-W", "1", host]
            try:
                p = subprocess.run(cmd, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
                out["ping"] = p.stdout.decode(errors="replace").strip()[-1500:]
            except Exception as e:
                out["ping"] = f"ping failed: {e}"
            # full-size packets that may not be split up: shows MTU / Wi-Fi problems small pings hide
            big = ["ping", "-n", "10", "-w", "1000", "-f", "-l", "1472", host] if win else \
                  ["ping", "-c", "10", "-i", "0.3", "-W", "1", "-M", "do", "-s", "1472", host]
            try:
                p = subprocess.run(big, capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
                out["ping_big"] = p.stdout.decode(errors="replace").strip()[-900:]
            except Exception as e:
                out["ping_big"] = f"ping failed: {e}"
            # bulk data from the device (like a file listing or a copy), timed here
            for size in (64_000, 1_000_000, 8_000_000):
                t = time.time()
                try:
                    got = len(self.run(f"head -c {size} /dev/zero | tr '\\0' x", timeout=60, tries=1))
                    out.setdefault("bulk", []).append(f"{size/1e6:.2f} MB requested: got {got/1e6:.2f} MB in {time.time()-t:.1f} s")
                except DeviceError as e:
                    out.setdefault("bulk", []).append(f"{size/1e6:.2f} MB requested: FAILED after {time.time()-t:.1f} s ({e})")
        t0 = time.time()
        try:
            out["device"] = self.run("bash -s", timeout=120, tries=1, stdin=self.DIAG_SCRIPT.encode())
        except DeviceError as e:
            out["error"] = str(e)
        out["ssh_seconds"] = round(time.time() - t0, 1)
        return out

    # ---------- info ----------
    def info(self) -> dict:
        root = shlex.quote(self.cfg["remote_root"])
        script = (
            "P=/data/params/d; "
            "for k in DongleId Version GitBranch GitCommit GitRemote IsOnroad HardwareSerial; do "
            "printf '%s=' $k; tr -d '\\n' < $P/$k 2>/dev/null; echo; done; "
            f"echo DF=$(df -B1 {root} 2>/dev/null | tail -1 | awk '{{print $2\" \"$4}}'); "
            "echo UPTIME=$(cut -d' ' -f1 /proc/uptime); "
            "for z in /sys/class/thermal/thermal_zone*; do "
            "echo TZ=$(cat $z/type 2>/dev/null):$(cat $z/temp 2>/dev/null); done; "
            "echo MODEL=$(tr -d '\\0' < /sys/firmware/devicetree/base/model 2>/dev/null)"
        )
        out = self.run(script)
        kv = {}
        zones = {}
        for line in out.splitlines():
            if line.startswith("TZ="):
                name, _, val = line[3:].rpartition(":")
                try:
                    zones[name or "zone"] = int(val) / 1000.0
                except ValueError:
                    pass
            elif "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        total, free = (kv.get("DF", "") + " 0 0").split()[:2]
        temp_c, temp_zone = self._hottest(zones)
        info = {
            "online": True,
            "dongle_id": kv.get("DongleId", ""),
            "version": kv.get("Version", ""),
            "branch": kv.get("GitBranch", ""),
            "commit": kv.get("GitCommit", "")[:10],
            "remote": kv.get("GitRemote", ""),
            "onroad": kv.get("IsOnroad", "") == "1",
            "model": kv.get("MODEL", ""),
            "disk_total": int(total or 0),
            "disk_free": int(free or 0),
            "uptime_s": float(kv.get("UPTIME") or 0),
            "max_temp_c": temp_c,
            "max_temp_zone": temp_zone,
            "temps": zones,
            "checked": time.time(),
        }
        self.last_info = info
        return info

    @staticmethod
    def _hottest(zones: dict) -> tuple[float | None, str | None]:
        """Hottest real sensor. Some Qualcomm thermal zones never report a measurement and sit at
        a placeholder (125 °C, 0 °C or negative); skip those, prefer CPU/GPU/memory zones."""
        real = {n: t for n, t in zones.items() if 1 < t < 120}
        if not real:
            return None, None
        main = {n: t for n, t in real.items() if any(k in n.lower() for k in ("cpu", "gpu", "ddr", "mem", "soc"))}
        pool = main or real
        name = max(pool, key=pool.get)
        return pool[name], name

    # ---------- listing ----------
    def list_remote(self) -> dict:
        """Return {route_id: {segments: {seg_num: {kind: size}}, mtime}} for the device."""
        root = shlex.quote(self.cfg["remote_root"])
        out = self.run(f"cd {root} 2>/dev/null && find . -mindepth 2 -maxdepth 2 -type f -printf '%P\\t%s\\t%T@\\n'",
                       timeout=60)
        locked = set()
        rows = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            rel, size, mtime = parts
            if "/" not in rel:
                continue
            seg, fname = rel.split("/", 1)
            if fname.endswith(".lock"):           # file still being written
                locked.add((seg, fname[:-5]))
                continue
            rows.append((seg, fname, int(size), float(mtime)))
        routes: dict = {}
        for seg, fname, size, mtime in rows:
            if not SEGMENT_RE.match(seg) or (seg, fname) in locked:
                continue
            kind = kind_of(fname)
            if not kind:
                continue
            route, num = split_segment(seg)
            r = routes.setdefault(route, {"segments": defaultdict(dict), "mtime": 0.0, "bytes": defaultdict(int)})
            r["segments"][num][kind] = {"name": fname, "size": size}
            r["mtime"] = max(r["mtime"], mtime)
            r["bytes"][kind] += size
        for r in routes.values():
            r["segments"] = {k: dict(v) for k, v in sorted(r["segments"].items())}
            r["bytes"] = dict(r["bytes"])
        return routes

    # ---------- transfer ----------
    def pull(self, job, wanted: list[tuple[str, str, int]], dest_for):
        """Stream files [(segment_dir, filename, size)] into dest_for(segment_dir)/<filename>."""
        if not wanted:
            return 0
        self.transferring = True
        try:
            return self._pull(job, wanted, dest_for)
        finally:
            self.transferring = False

    DROP_RETRIES = 4          # reconnect this many times when Wi-Fi drops mid-copy
    DROP_WAIT_S = (10, 20, 40, 60)

    def _pull(self, job, wanted, dest_for):
        """Copy files, reconnecting after a dropped connection. Finished files are kept; only the
        file that was in flight is copied again."""
        total = sum(s for *_, s in wanted) or 1
        state = {"bytes": 0}
        self.skipped = []
        remaining = list(wanted)
        attempt = 0
        while remaining:
            try:
                remaining = self._pull_once(job, remaining, dest_for, total, state)
            except DeviceError as e:
                attempt += 1
                if attempt > self.DROP_RETRIES:
                    raise DeviceError(f"{e} Gave up after {self.DROP_RETRIES} reconnects; files already copied are "
                                      f"kept and the next sync continues from there.")
                wait = self.DROP_WAIT_S[min(attempt - 1, len(self.DROP_WAIT_S) - 1)]
                for left in range(wait, 0, -1):
                    if job:
                        job.update(state["bytes"] / total, f"{e} Reconnecting in {left} s "
                                                           f"(try {attempt}/{self.DROP_RETRIES}); copied files are kept")
                    time.sleep(1)
        self.last_seen = time.time()
        if self.skipped and job:
            job.update(1.0, f"Copied {state['bytes']/1e6:.0f} MB; {len(self.skipped)} file(s) were deleted on the device "
                            f"before they could be copied (its storage is nearly full)")
        return state["bytes"]

    def _pull_once(self, job, wanted, dest_for, total, state):
        """One ssh+tar pass per chunk of files. Raises DeviceError (after trimming `wanted` to
        what is still missing) only when the connection itself breaks. Files that vanished from
        the device (openpilot deletes old drives when storage runs low) are skipped, not retried."""
        root = shlex.quote(self.cfg["remote_root"])
        done: set = set()
        limiter = _RateLimit(lambda: self.cfg["sync_limit_mbps"])
        chunks = [wanted[i:i + 40] for i in range(0, len(wanted), 40)]  # keep the command line short
        for ch in chunks:
            names = " ".join(shlex.quote(f"{s}/{f}") for s, f, _ in ch)
            # --ignore-failed-read: a file deleted on the device is a warning, the rest still comes
            argv = self._ssh_argv(f"cd {root} && tar --ignore-failed-read -cf - {names}", timeout=10)
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            errlog = _drain(proc.stderr)          # read stderr as it comes so it can never fill and block ssh
            tmp = None
            in_flight = 0
            got_in_chunk: set = set()
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    for member in tf:
                        if not member.isfile():
                            continue
                        parts = Path(member.name).parts
                        if len(parts) != 2 or ".." in parts:
                            continue
                        out_dir = dest_for(parts[0])
                        out_dir.mkdir(parents=True, exist_ok=True)
                        tmp = out_dir / (parts[1] + ".part")
                        in_flight = 0
                        src = tf.extractfile(member)
                        with open(tmp, "wb") as fh:
                            while True:
                                buf = src.read(256 << 10)
                                if not buf:
                                    break
                                limiter.wait(len(buf))
                                fh.write(buf)
                                in_flight += len(buf)
                                state["bytes"] += len(buf)
                                self.last_seen = time.time()   # data is flowing = device is online
                                if job:
                                    job.update(state["bytes"] / total,
                                               f"{parts[0]}/{parts[1]}  ·  {state['bytes']/1e6:.0f} / {total/1e6:.0f} MB"
                                               f"  ·  {limiter.rate()/1e6:.1f} MB/s" + (f" (cap {limiter.cap_mb():g})" if limiter.cap_mb() else ""))
                        os.replace(tmp, out_dir / parts[1])
                        tmp = None
                        done.add((parts[0], parts[1]))
                        got_in_chunk.add((parts[0], parts[1]))
            except (tarfile.TarError, ConnectionError, EOFError) as e:   # stream cut off (a full disk etc. still raises)
                state["bytes"] -= in_flight          # that file will be copied again
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
                try:
                    proc.kill()
                except Exception:
                    pass
                proc.wait(timeout=30)
                errlog.join(timeout=5)
                why = errlog.last() or f"{type(e).__name__}: {e}"
                print(f"[opdash] copy from {self.name} broke off: {why}")
                wanted[:] = [w for w in wanted if (w[0], w[1]) not in done]
                raise DeviceError(f"The copy broke off ({why}).")
            finally:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            errlog.join(timeout=5)
            missing = [(a, b) for a, b, _ in ch if (a, b) not in got_in_chunk]
            msg = errlog.last()
            if proc.returncode not in (0, None) and not got_in_chunk and any(
                    x in (msg or "").lower() for x in ("connection", "timed out", "broken pipe", "reset", "closed", "not responding")):
                print(f"[opdash] copy from {self.name} failed: {msg}")
                wanted[:] = [w for w in wanted if (w[0], w[1]) not in done]
                raise DeviceError(f"The connection to the device dropped ({msg}).")
            if missing:
                # gone from the device (deleted to free space) or unreadable: don't retry them
                self.skipped.extend(f"{a}/{b}" for a, b in missing)
                print(f"[opdash] {len(missing)} file(s) no longer on {self.name}: {', '.join(f'{a}/{b}' for a, b in missing[:5])}"
                      + (f" ({msg})" if msg else ""))
                for m in missing:
                    done.add(m)
            elif proc.returncode not in (0, None) and msg:
                print(f"[opdash] tar warning from {self.name}: {msg}")
        return []

    def fetch_schema(self, dest: Path):
        """Copy every .capnp file in the device's openpilot checkout, so logs are parsed with
        exactly the schema (fork, version) that wrote them."""
        op = shlex.quote(self.cfg["openpilot_dir"])
        cmd = (f"cd {op} && find . -name '*.capnp' -not -path './third_party/*' "
               f"-not -path '*/node_modules/*' -not -path './.git/*' | tar -cf - -T -")
        argv = self._ssh_argv(cmd)
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        n = 0
        tmp_root = dest.with_name(dest.name + ".new")
        if tmp_root.exists():
            import shutil
            shutil.rmtree(tmp_root)
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                for m in tf:
                    if m.isfile() and m.name.endswith(".capnp") and ".." not in Path(m.name).parts:
                        out = tmp_root / Path(m.name)
                        out.parent.mkdir(parents=True, exist_ok=True)
                        out.write_bytes(tf.extractfile(m).read())
                        n += 1
        except tarfile.TarError:
            pass
        proc.wait(timeout=30)
        if n == 0:
            err = proc.stderr.read().decode(errors="replace").strip()
            raise DeviceError("No .capnp schema files found in " + self.cfg["openpilot_dir"] +
                              (f" ({err.splitlines()[-1]})" if err else ""))
        import shutil
        if dest.exists():
            shutil.rmtree(dest)
        tmp_root.rename(dest)
        return n


def fetch_dbc(dev: "Device", dest: Path) -> int:
    """Copy opendbc's .dbc files from the device's openpilot checkout into dest/ (flat)."""
    op = shlex.quote(dev.cfg["openpilot_dir"])
    cmd = (f"cd {op} && find . -name '*.dbc' -path '*opendbc*' -not -path './.git/*' "
           f"-not -path '*/test*' | tar -cf - -T -")
    proc = subprocess.Popen(dev._ssh_argv(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            for m in tf:
                name = Path(m.name).name
                if m.isfile() and name.endswith(".dbc") and "/" not in name and "\\" not in name:
                    (dest / name).write_bytes(tf.extractfile(m).read())
                    n += 1
    except tarfile.TarError:
        pass
    proc.wait(timeout=30)
    if n == 0:
        err = proc.stderr.read().decode(errors="replace").strip()
        raise DeviceError("No .dbc files found on the device" + (f" ({err.splitlines()[-1]})" if err else ""))
    return n


_PLATFORM_DBC_PY = r"""
import json, os, sys
fp = os.environ["OPDASH_FP"]
for p in (".", "opendbc_repo", "openpilot", "openpilot/opendbc_repo"):
    if os.path.isdir(p):
        sys.path.insert(0, os.path.abspath(p))
out = None
try:
    from opendbc.car.values import PLATFORMS
    plat = PLATFORMS.get(fp)
    if plat is not None:
        out = plat.config.dbc_dict
except Exception as e:
    print(json.dumps({"error": f"{type(e).__name__}: {e}"})); sys.exit(0)
if out is None:
    print(json.dumps({"error": "unknown fingerprint " + fp})); sys.exit(0)
print(json.dumps({"dbc": {str(getattr(k, "value", k)): v for k, v in dict(out).items() if v}}))
"""


def platform_dbc(dev: "Device", fingerprint: str) -> dict[str, str]:
    """Which DBC files openpilot itself uses for a car, asked from the device's opendbc
    (opendbc/car/<brand>/values.py), e.g. {"pt": "hyundai_kia_generic", "radar": "..."}."""
    import json
    op = shlex.quote(dev.cfg["openpilot_dir"])
    py = ("PY=python3; for c in /usr/local/venv/bin/python3 /data/openpilot/.venv/bin/python3; do "
          "[ -x $c ] && PY=$c && break; done; ")
    cmd = (f"cd {op} && {py} OPDASH_FP={shlex.quote(fingerprint)} $PY -c {shlex.quote(_PLATFORM_DBC_PY)}")
    out = dev.run(cmd, timeout=60).strip().splitlines()
    res = json.loads(out[-1]) if out else {"error": "no output"}
    if "error" in res:
        raise DeviceError(f"opendbc lookup failed: {res['error']}")
    return res["dbc"]


def fetch_named_dbc(dev: "Device", names: list[str], dest: Path) -> list[str]:
    """Copy specific DBC files (incl. ones generated at build time) from the device."""
    op = shlex.quote(dev.cfg["openpilot_dir"])
    expr = " -o ".join(f"-name {shlex.quote(n + '.dbc')}" for n in names)
    cmd = f"cd {op} && find . \\( {expr} \\) -not -path './.git/*' | tar -cf - -T -"
    proc = subprocess.Popen(dev._ssh_argv(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    dest.mkdir(parents=True, exist_ok=True)
    got = []
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            for m in tf:
                name = Path(m.name).name
                if m.isfile() and name.endswith(".dbc") and name[:-4] in names:
                    (dest / name).write_bytes(tf.extractfile(m).read())
                    got.append(name[:-4])
    except tarfile.TarError:
        pass
    proc.wait(timeout=30)
    return got


OPENDBC_REPO = "commaai/opendbc"           # https://github.com/commaai/opendbc
OPENDBC_DBC_DIR = "opendbc/dbc"


def fetch_dbc_github(dest: Path, branch: str = "master") -> int:
    """Download the .dbc files from commaai/opendbc on GitHub (fallback when the device is
    offline). Note: DBCs generated at build time (*_generated.dbc) aren't in the repo."""
    import json
    import urllib.request
    api = f"https://api.github.com/repos/{OPENDBC_REPO}/contents/{OPENDBC_DBC_DIR}?ref={branch}"
    req = urllib.request.Request(api, headers={"User-Agent": "opdash", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        items = json.load(r)
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for it in items:
        name = it.get("name", "")
        if it.get("type") != "file" or not name.endswith(".dbc") or "/" in name or "\\" in name:
            continue
        with urllib.request.urlopen(it["download_url"], timeout=20) as r:
            (dest / name).write_bytes(r.read())
        n += 1
    if n == 0:
        raise DeviceError(f"No .dbc files found in github.com/{OPENDBC_REPO}/{OPENDBC_DBC_DIR}")
    return n


def plan_sync(remote: dict, lib, dongle: str, kinds: list[str], routes: list[str] | None = None):
    """Work out which remote files are missing locally (or differ in size).
    `routes` may hold plain route names or "<dongle>:<route>" keys."""
    from .routes import make_key
    wanted = []
    want = {r.split(":", 1)[-1] for r in routes} if routes else None
    for route, r in remote.items():
        if want is not None and route not in want:
            continue
        key = make_key(dongle, route)
        pruned = lib.pruned(key) if lib.exists(key) else {}
        for num, files in r["segments"].items():
            for kind, meta in files.items():
                if kind not in kinds:
                    continue
                if num in pruned.get(kind, ()):
                    continue  # already stitched into the route video and deleted on purpose
                local = lib.seg_dir(key, num) / meta["name"]
                if local.exists() and local.stat().st_size == meta["size"]:
                    continue
                wanted.append((f"{route}--{num}", meta["name"], meta["size"]))
    return wanted


ALL_KINDS = list(FILE_KINDS)
