"""HTTP API + static UI."""
from __future__ import annotations

import asyncio
import io
import json
import shutil
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time
import zlib
from pathlib import Path

import numpy as np
from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import logs, video
from .cloud import Cloud, CloudError
from .config import FILE_KINDS, Config
from .device import (Device, DeviceError, fetch_dbc, fetch_dbc_github, fetch_named_dbc, plan_sync,
                     platform_dbc)
from .drivecache import DriveCache
from .jobs import JobQueue
from .routes import SCAN_WORKERS, UNKNOWN, Library, import_folder, make_key, parse_key, route_summary, valid_name

WEB = Path(__file__).resolve().parent.parent / "web"


class App:
    def __init__(self, data_dir: Path):
        self.cfg = Config(data_dir)
        self.devices: dict[str, Device] = {}
        self.reload_devices()
        self.cloud = Cloud(lambda: self.cfg["comma_token"], data_dir / "cloud_cache.json")
        self.cloud_devices_cache: dict | None = None
        self.jobs = JobQueue(workers=2)
        self.sync_jobs = JobQueue(workers=1)   # one transfer over this network at a time
        self.cloud_jobs = JobQueue(workers=1)  # downloads from comma's servers run alongside
        # separate queues so CPU-heavy parsing and disk-heavy stitching overlap
        self.parse_jobs = JobQueue(workers=max(1, int(self.cfg["parse_workers"] or 1)))
        self.video_jobs = JobQueue(workers=max(1, int(self.cfg["video_workers"] or 1)))
        video.PREFERRED_ENCODER = self.cfg.get("video_encoder") or "auto"
        threading.Thread(target=self._detect_encoders, daemon=True).start()
        self.stores: dict[tuple, logs.SignalStore] = {}
        self.drives = DriveCache(lambda: self.lib, data_dir / "drive_list.json")
        for q in (self.jobs, self.sync_jobs, self.cloud_jobs, self.parse_jobs, self.video_jobs):
            q.on_done = self.drives.request
        try:
            self.lib.root.mkdir(parents=True, exist_ok=True)
        except OSError as e:        # e.g. a network share that's offline: start anyway
            print(f"[opdash] storage folder {self.lib.root} can't be reached: {e}")
        self._migrate_old_layout()
        self.drives.start()
        self._auto_thread = threading.Thread(target=self._auto_sync_loop, daemon=True)
        self._auto_thread.start()
        self.jobs.submit("stats", "Update drive stats", self.refresh_all_stats, key="restats")

    def refresh_stats(self, key: str) -> bool:
        """Recompute a drive's stats from its parsed data if they were made by an older opdash."""
        sp = self.lib.parsed_dir(key) / "stats.json"
        try:
            old = json.loads(sp.read_text())
        except Exception:
            return False
        if old.get("stats_version") == logs.STATS_VERSION:
            return False
        st = self.store(key, old.get("source") or "qlog")
        if st is None:
            return False
        new = logs.compute_stats(st)
        for k in ("source", "dbc"):
            if k in old:
                new[k] = old[k]
        sp.write_text(json.dumps(new))
        return True

    def refresh_all_stats(self, job):
        keys = list(self.lib.scan())
        n = 0
        for i, k in enumerate(keys):
            try:
                n += self.refresh_stats(k)
            except Exception as e:
                print("stats refresh failed for", k, e)
            job.update((i + 1) / max(1, len(keys)), f"{n} drives updated")
        return {"updated": n}

    @property
    def lib(self) -> Library:
        return Library(self.cfg.storage)

    def dongle(self) -> str:
        return self.cfg["last_dongle_id"] or UNKNOWN

    # ------------------------------------------------------------ devices on this network
    def reload_devices(self):
        """(Re)build Device objects from config, keeping the live state of ones that still exist."""
        new = {}
        for spec in self.cfg["devices"] or []:
            d = self.devices.get(spec.get("id")) or Device(self.cfg, spec)
            d.spec = spec
            new[spec["id"]] = d
        self.devices = new

    def device(self, dev_id: str | None = None) -> Device:
        if dev_id:
            if dev_id not in self.devices:
                raise DeviceError(f"Unknown device {dev_id!r}")
            return self.devices[dev_id]
        return self.dev

    @property
    def dev(self) -> Device:
        """Default device: the one heard from most recently (else the first one added)."""
        if not self.devices:
            return Device(self.cfg, {})   # raises "No device IP set" when used
        return max(self.devices.values(), key=lambda d: d.last_seen or 0)

    def save_device_spec(self, dev: Device, **changes):
        specs = [dict(s) for s in self.cfg["devices"] or []]
        for s in specs:
            if s.get("id") == dev.id:
                s.update(changes)
        self.cfg.update({"devices": specs})
        self.reload_devices()

    def device_info(self, dev_id: str | None = None) -> dict:
        dev = self.device(dev_id)
        info = dev.info()
        did = info.get("dongle_id")
        if did and did != self.cfg["last_dongle_id"]:
            self.cfg.update({"last_dongle_id": did})
        if did and dev.id and dev.spec.get("dongle_id") != did:
            self.save_device_spec(dev, dongle_id=did)
        return info

    def with_any_device(self, fn):
        """Run fn(device) on whichever device answers (schema / DBC fetches don't care which)."""
        errors = []
        for d in sorted(self.devices.values(), key=lambda d: -(d.last_seen or 0)) or [self.dev]:
            try:
                return fn(d)
            except Exception as e:
                errors.append(f"{d.name}: {e}")
        raise DeviceError("; ".join(errors) or "No device set up")

    def device_names(self) -> dict:
        names = dict(self.cfg["device_names"] or {})
        for d in self.devices.values():
            if d.spec.get("dongle_id") and d.spec.get("name"):
                names[d.spec["dongle_id"]] = d.spec["name"]
        return names

    def _detect_encoders(self):
        try:
            video.detect_encoders()
        except Exception:
            pass

    def _migrate_old_layout(self):
        """opdash 0.1 kept data_dir/library/<route>--N and data_dir/cache/<route>/. Move it in."""
        old_lib, old_cache = self.cfg.data_dir / "library", self.cfg.data_dir / "cache"
        lib = self.lib
        if old_lib.exists():
            from .routes import SEG_RE
            for d in list(old_lib.iterdir()):
                m = SEG_RE.match(d.name) if d.is_dir() else None
                if m:
                    lib.adopt_segment_dir(d, make_key(self.dongle(), m.group("route")), int(m.group("num")))
                    shutil.rmtree(d, ignore_errors=True)
            if not any(old_lib.iterdir()):
                old_lib.rmdir()
        if old_cache.exists():
            for d in list(old_cache.iterdir()):
                if not (d.is_dir() and valid_name(d.name)):
                    continue
                key = make_key(self.dongle(), d.name)
                for sub, dst in (("qlog", lib.parsed_dir(key) / "qlog"), ("rlog", lib.parsed_dir(key) / "rlog"),
                                 ("stats.json", lib.parsed_dir(key) / "stats.json"),
                                 ("video", lib.video_dir(key)), ("clips", lib.clips_dir(key))):
                    if (d / sub).exists() and not dst.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(d / sub), str(dst))
                shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(old_cache, ignore_errors=True)

    # ------------------------------------------------------------ helpers
    def store(self, key: str, source: str) -> logs.SignalStore | None:
        d = self.lib.parsed_dir(key) / source
        if not (d / "index.json").exists():
            return None
        ck = (str(d), (d / "index.json").stat().st_mtime)
        s = self.stores.get(ck)
        if s is None:
            for k in [k for k in self.stores if k[0] == str(d)]:
                self.stores.pop(k)
            s = self.stores[ck] = logs.SignalStore(d)
        return s

    def process_route(self, job, key: str, source: str):
        try:
            import capnp  # noqa: F401
        except ImportError:
            raise RuntimeError("pycapnp is not installed: run `pip install pycapnp`")
        if not logs.find_log_capnp(self.cfg.schema_dir):
            job.update(0.0, "Fetching log schema from device")
            self.with_any_device(lambda d: d.fetch_schema(self.cfg.schema_dir))
        lib = self.lib
        segs = lib.segment_files(key)
        dbc_paths = self.choose_dbc(job, segs, source, key)
        st = logs.build_store(segs, lib.parsed_dir(key) / source, self.cfg.schema_dir, source, job,
                              dbc_paths=dbc_paths, workers=self.parse_cpu_share())
        stats = logs.compute_stats(st)
        stats["source"] = source
        stats["dbc"] = [p.stem for p in dbc_paths]
        lib.parsed_dir(key).mkdir(parents=True, exist_ok=True)
        # the drive's stats come from the log that covers it best (a few rlog segments must not
        # replace stats computed from qlogs of the whole drive)
        if source == self.best_source(key) or not (lib.parsed_dir(key) / "stats.json").exists():
            (lib.parsed_dir(key) / "stats.json").write_text(json.dumps(stats))
        # a drive imported without knowing its device: file it under the dongle id from its logs
        dongle, route = parse_key(key)
        real = stats.get("dongle_id")
        if dongle == UNKNOWN and real and valid_name(real):
            new_key = make_key(real, route)
            src, dst = lib.route_dir(key), lib.route_dir(new_key)
            self.stores.clear()
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                try:
                    src.parent.rmdir()
                except OSError:
                    pass
                key = new_key
        return {"key": key, "signals": len(st.index["signals"])}

    def get_dbcs(self, job) -> dict:
        """DBC files from the device (matches its opendbc version); if it can't be reached,
        from github.com/commaai/opendbc."""
        try:
            job.update(0.0, "Fetching CAN databases (DBC) from device")
            return {"files": self.with_any_device(lambda d: fetch_dbc(d, self.cfg.dbc_dir)), "source": "device"}
        except Exception as e:
            print("DBC fetch from device failed:", e)
        try:
            job.update(0.0, "Downloading CAN databases from github.com/commaai/opendbc")
            return {"files": fetch_dbc_github(self.cfg.dbc_dir), "source": "github.com/commaai/opendbc"}
        except Exception as e:
            print("DBC download from GitHub failed:", e)
            return {"files": 0, "source": None}

    def dbc_files(self) -> list[Path]:
        return sorted(self.cfg.dbc_dir.glob("*.dbc"), key=lambda p: p.name.lower())

    # openpilot's CAN bus numbers for the DBC roles in opendbc's dbc_dict
    ROLE_BUS = {"radar": 1, "cam": 2, "adas": 2}

    def car_identity(self, segs: dict, source: str, key: str | None = None) -> dict:
        if key:
            try:
                st = json.loads((self.lib.parsed_dir(key) / "stats.json").read_text())
                if st.get("car"):
                    return {"fingerprint": st["car"], "brand": st.get("brand") or ""}
            except Exception:
                pass
        for f in segs.values():
            p = f.get("qlog") or f.get(source)
            if p:
                try:
                    ident = logs.car_identity(p, self.cfg.schema_dir)
                    if ident.get("fingerprint"):
                        return ident
                except Exception as e:
                    print("fingerprint read failed:", e)
                break
        return {}

    def openpilot_dbcs(self, job, fingerprint: str) -> dict[str, str] | None:
        """{role: dbc name} that openpilot uses for this car; asked from the device once, then cached."""
        cache = dict(self.cfg["dbc_map"] or {})
        if fingerprint in cache:
            return cache[fingerprint]
        try:
            job.update(0.0, f"Asking the device's opendbc which DBC {fingerprint} uses")
            m = self.with_any_device(lambda d: platform_dbc(d, fingerprint))
        except Exception as e:
            print("platform DBC lookup failed:", e)
            return None
        cache[fingerprint] = m
        self.cfg.update({"dbc_map": cache})
        return m

    def dbc_path(self, job, name: str, bus: int | None) -> Path | None:
        """Local copy of a named DBC, fetched from the device if needed; bus-scoped copy for
        non-main roles (e.g. radar on bus 1) so it can't mislabel the car's main bus."""
        p = self.cfg.dbc_dir / f"{name}.dbc"
        if not p.exists():
            try:
                self.with_any_device(lambda d: fetch_named_dbc(d, [name], self.cfg.dbc_dir))
            except Exception as e:
                print("DBC fetch failed:", e)
        if not p.exists():
            return None
        if bus is None:
            return p
        scoped = self.cfg.dbc_dir / "scoped" / f"{name}.bus{bus}.dbc"
        if not scoped.exists() or scoped.stat().st_mtime < p.stat().st_mtime:
            scoped.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, scoped)
        return scoped

    def custom_dbcs_for(self, fingerprint: str | None) -> list[Path]:
        """Your own DBC files that apply to this car (all of them until you set it up per car)."""
        files = {p.name: p for p in sorted(self.cfg.dbc_custom.glob("*.dbc"))}
        cars = self.cfg["custom_dbc_cars"]
        if cars is None:
            return list(files.values())
        names = list(cars.get("*", [])) + (list(cars.get(fingerprint, [])) if fingerprint else [])
        return [files[n] for n in dict.fromkeys(names) if n in files]

    def known_cars(self) -> list[dict]:
        """Cars seen in parsed drives: fingerprint, how many drives, which devices."""
        cars: dict = {}
        names = self.device_names()
        for key, r in self.lib.scan().items():
            sp = self.lib.parsed_dir(key) / "stats.json"
            try:
                st = json.loads(sp.read_text())
            except Exception:
                continue
            fp = st.get("car")
            if not fp:
                continue
            c = cars.setdefault(fp, {"fingerprint": fp, "drives": 0, "devices": set(), "dbc_used": set()})
            c["drives"] += 1
            dg = parse_key(key)[0]
            c["devices"].add(names.get(dg, dg))
            c["dbc_used"].update(st.get("dbc") or [])
        for fp in (self.cfg["custom_dbc_cars"] or {}):
            if fp != "*" and fp not in cars:
                cars[fp] = {"fingerprint": fp, "drives": 0, "devices": set(), "dbc_used": set()}
        return [{**c, "devices": sorted(c["devices"]), "dbc_used": sorted(c["dbc_used"])}
                for c in sorted(cars.values(), key=lambda c: -c["drives"])]

    def drives_of_car(self, fingerprint: str) -> list[str]:
        out = []
        for key in self.lib.scan():
            try:
                st = json.loads((self.lib.parsed_dir(key) / "stats.json").read_text())
            except Exception:
                continue
            if st.get("car") == fingerprint:
                out.append(key)
        return out

    def choose_dbc(self, job, segs: dict, source: str, key: str | None = None) -> list[Path]:
        """DBC(s) to decode raw CAN: exactly what openpilot uses for this car (auto), or a chosen
        file, plus your custom ones."""
        choice = self.cfg["dbc"] or "auto"
        ident = self.car_identity(segs, source, key)
        fp = ident.get("fingerprint")
        custom = self.custom_dbcs_for(fp)
        if choice == "none":
            return custom
        if not self.dbc_files():
            self.get_dbcs(job)
        files = self.dbc_files()
        if choice != "auto":
            hit = [p for p in files if p.stem == choice or p.name == choice]
            return hit + custom
        if fp:
            m = self.openpilot_dbcs(job, fp)
            if m:
                out = []
                for role, name in sorted(m.items(), key=lambda kv: kv[0] != "pt"):
                    path = self.dbc_path(job, name, None if role == "pt" else self.ROLE_BUS.get(role, 2))
                    if path:
                        out.append(path)
                if out:
                    return out + custom
        # fallback (device offline, very old logs): best address match, but only among DBCs
        # for this car's brand, and never the "_*.dbc" include fragments
        brand = (ident.get("brand") or (fp or "").split("_")[0]).lower()
        cands = [p for p in files if not p.name.startswith("_")]
        if brand:
            alias = {"hyundai": ("hyundai", "kia", "genesis"), "kia": ("hyundai", "kia"), "genesis": ("hyundai",),
                     "gm": ("gm", "cadillac", "chevrolet"), "chrysler": ("chrysler", "fca", "ram"),
                     "volkswagen": ("vw",), "toyota": ("toyota", "lexus")}.get(brand, (brand,))
            own = [p for p in cands if p.name.lower().startswith(alias)]
            cands = own or cands
        first = next((f.get("qlog") or f.get(source) for f in segs.values() if "qlog" in f or source in f), None)
        if first is None or not cands:
            return custom
        job.update(0.0, "Detecting which CAN database matches this car")
        try:
            from .dbc import pick_dbc
            best = pick_dbc(logs.can_addresses(first, self.cfg.schema_dir), cands)
        except Exception as e:
            print("DBC auto-detect failed:", e)
            best = None
        return ([best] if best else []) + custom

    def sync(self, job, routes=None, kinds=None, dev_id=None):
        kinds = kinds or self.cfg["sync_files"]
        dev = self.device(dev_id)
        job.update(0.0, f"Checking {dev.name}")
        dongle = self.device_info(dev.id or None).get("dongle_id") or dev.spec.get("dongle_id") or self.dongle()
        job.update(0.0, f"Listing {dev.name}")
        remote = dev.list_remote()
        dev.remote_cache = {"routes": remote, "at": time.time(), "dongle": dongle}
        lib = self.lib
        if dongle != UNKNOWN:
            # drives filed under "unknown" (imported/migrated before we knew the device) that are
            # on this device belong to it: move them so a sync doesn't download them twice
            for route in remote:
                src, dst = lib.route_dir(make_key(UNKNOWN, route)), lib.route_dir(make_key(dongle, route))
                if src.exists() and not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    self.stores.clear()
        if routes is None:
            # drives deleted on purpose stay deleted; pulling one by name brings it back
            gone = lib.deleted_routes()
            wanted = plan_sync({r: v for r, v in remote.items() if r not in gone}, lib, dongle, kinds, None)
        else:
            wanted = plan_sync(remote, lib, dongle, kinds, routes)
        if not logs.find_log_capnp(self.cfg.schema_dir):
            job.update(0.0, "Fetching log schema")
            try:
                dev.fetch_schema(self.cfg.schema_dir)
            except Exception as e:
                print("schema fetch failed:", e)
        if not wanted:
            job.update(1.0, "Already up to date")
            return {"files": 0, "bytes": 0}

        def dest_for(seg_name: str) -> Path:
            route, num = seg_name.rsplit("--", 1)
            return lib.seg_dir(make_key(dongle, route), int(num))

        n = dev.pull(job, wanted, dest_for)
        touched = sorted({w[0].rsplit("--", 1)[0] for w in wanted})
        # a drive is finished unless it's the newest one and the car is still on
        onroad = bool((dev.last_info or {}).get("onroad"))
        newest = max(remote, key=lambda r: remote[r]["mtime"]) if remote else None
        for r in touched:
            k = make_key(dongle, r)
            done = not (onroad and r == newest)
            if self.cfg["auto_process"]:
                self.schedule_processing(k, done)
            elif any("log" in w[1] for w in wanted if w[0].startswith(r + "--")):
                self.parse_jobs.submit("process", f"Parse {r}", self.process_route, k, "qlog", key=f"process:{k}:qlog")
        job.update(1.0, f"Pulled {len(wanted)} files, {n/1e6:.0f} MB")
        return {"files": len(wanted), "bytes": n}

    # ------------------------------------------------------------ comma cloud
    def cloud_account_devices(self, refresh: bool = False) -> list[dict]:
        c = self.cloud_devices_cache
        if c and not refresh and time.time() - c["at"] < 300:
            return c["devices"]
        devs = self.cloud.devices()
        self.cloud_devices_cache = {"devices": devs, "at": time.time()}
        names = dict(self.cfg["device_names"] or {})
        changed = False
        for d in devs:
            if d["dongle_id"] and d["alias"] and names.get(d["dongle_id"]) != d["alias"]:
                names[d["dongle_id"]] = d["alias"]
                changed = True
        if changed:
            self.cfg.update({"device_names": names})
        return devs

    def _local_has(self, key: str) -> dict[int, set]:
        """Per segment, the file kinds already here (on disk, or living on in a stitched video)."""
        lib = self.lib
        have: dict[int, set] = {}
        if not lib.exists(key):
            return have
        for n, f in lib.segment_files(key).items():
            have.setdefault(n, set()).update(f)
        for cam, segs in list(lib.stitched(key).items()) + list(lib.pruned(key).items()):
            for n in segs:
                have.setdefault(n, set()).add(cam)
        return have

    def _lan_listing(self, dongle: str):
        """If one of this dongle's devices is reachable on the network right now, its drive
        listing ({route: {segments: {n: {kind: size}}}}) and the device; else (None, None).
        A quick TCP check first, so an offline device doesn't stall a cloud sync for minutes."""
        import socket
        for d in self.devices.values():
            if d.spec.get("dongle_id") != dongle or not d.spec.get("host"):
                continue
            try:
                socket.create_connection((d.spec["host"], int(d.spec.get("port") or 22)), timeout=3).close()
            except OSError:
                continue
            try:
                remote = d.list_remote()
            except Exception:
                continue
            d.remote_cache = {"routes": remote, "at": time.time(), "dongle": dongle}
            return remote, d
        return None, None

    def cloud_sync(self, job, dongle: str | None = None, routes=None, kinds=None):
        """Download what the devices uploaded to comma's servers and isn't here yet."""
        kinds = kinds or self.cfg["cloud_sync_files"] or ["qlog", "qcamera"]
        days = max(1, int(self.cfg["cloud_days"] or 30))
        if dongle:
            dongles = [dongle]
        else:
            job.update(0.0, "Asking comma for your devices")
            dongles = self.cfg["cloud_devices"] or [d["dongle_id"] for d in self.cloud_account_devices(True)]
        want = {r.split(":", 1)[-1] for r in routes} if routes else None
        lib = self.lib
        gone = lib.deleted_routes() if want is None else set()
        workers = max(1, min(16, int(self.cfg["cloud_parallel"] or 6)))
        st = {"queued": 0, "done": 0, "failed": 0, "bytes": 0, "t0": time.time(), "planning": True, "phase": ""}
        lock = threading.Lock()
        pending: dict[str, int] = {}          # route key -> files still downloading
        planned: set = set()                  # routes whose file list has been fully queued
        touched: set = set()
        errors: list[str] = []

        def show():
            el = max(1e-3, time.time() - st["t0"])
            q = st["queued"]
            msg = (f"{st['done']}/{q}{'+' if st['planning'] else ''} files · {st['bytes']/1e9:.2f} GB · "
                   f"{st['bytes']/el/1e6:.0f} MB/s · {workers} at once")
            if st["failed"]:
                msg += f" · {st['failed']} failed"
            if st["planning"] and st["phase"]:
                msg += f" · {st['phase']}"
            job.update(st["done"] / q if q else 0.0, msg)

        def route_finished(key):
            if self.cfg["auto_process"]:
                self.schedule_processing(key, True)

        def fetch(dg, route, n, k, meta):
            key = make_key(dg, route)
            dest = lib.seg_dir(key, n) / meta["name"]
            if dest.exists():          # arrived meanwhile (e.g. a device sync over Wi-Fi): don't copy it twice
                with lock:
                    st["done"] += 1
                    pending[key] -= 1
                    done_route = pending[key] == 0 and key in planned
                if done_route and key in touched:
                    route_finished(key)
                return

            def prog(nb):
                with lock:
                    st["bytes"] += nb
            ok = False
            url = meta["url"]
            for attempt in range(4):
                got = 0

                def prog2(nb):
                    nonlocal got
                    got += nb
                    prog(nb)
                try:
                    self.cloud.download(url, dest, prog2)
                    ok = True
                    break
                except Exception as e:
                    with lock:
                        st["bytes"] -= got        # partial file was thrown away
                    if attempt == 3:
                        errors.append(f"{route}/{n}/{meta['name']}: {e}")
                        break
                    if isinstance(e, CloudError) and "download failed (40" in str(e):
                        # signed links expire: get fresh ones for this drive
                        try:
                            fresh = self.cloud.route_files(dg, route, force=True).get(n, {}).get(k)
                        except CloudError:
                            fresh = None
                        if not fresh:
                            errors.append(f"{route}/{n}/{meta['name']}: no longer on comma's servers")
                            break
                        url = fresh["url"]
                    time.sleep(2 * (attempt + 1))
            done_route = False
            with lock:
                st["done"] += 1
                if ok:
                    touched.add(key)
                else:
                    st["failed"] += 1
                pending[key] -= 1
                done_route = pending[key] == 0 and key in planned
            if done_route and key in touched:
                route_finished(key)

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cloud-dl")
        futures = []
        stop_ticker = threading.Event()

        def ticker():
            while not stop_ticker.wait(1.0):
                show()
        threading.Thread(target=ticker, daemon=True).start()
        try:
            for dg in dongles:
                if not valid_name(dg or ""):
                    continue
                if any(d.transferring and d.spec.get("dongle_id") == dg for d in self.devices.values()):
                    continue   # it's being copied over Wi-Fi right now; don't download the same files twice
                # the device itself is on the network: take what it still has from it (faster, and the
                # same files never come from two places at once); the cloud fills in only the rest
                st["phase"] = f"checking whether {self.device_names().get(dg, dg)} is on the network"
                lan, lan_dev = self._lan_listing(dg)
                on_lan: dict = {}          # route -> {kind: [segments]} to pull from the device instead
                st["phase"] = f"listing drives of {self.device_names().get(dg, dg)}"
                croutes = self.cloud.routes(dg, days)
                names = sorted(croutes, key=lambda r: croutes[r]["start_ms"] or 0)
                for i, route in enumerate(names):
                    if (want is not None and route not in want) or route in gone:
                        continue
                    key = make_key(dg, route)
                    src = lib.route_dir(make_key(UNKNOWN, route))
                    if src.exists() and not lib.route_dir(key).exists():
                        lib.route_dir(key).parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(lib.route_dir(key)))
                        self.stores.clear()
                    have = self._local_has(key)
                    cached = self.cloud.cached_files(dg, route)
                    # only ask comma for the file list (5 calls/min) when something might be missing
                    if want is None and cached is not None:
                        missing = [1 for n, f in cached.items() for k in f if k in kinds and k not in have.get(n, ())]
                        age = time.time() - self.cloud.cache.get(f"{dg}|{route}", {}).get("at", 0)
                        end = (croutes[route]["end_ms"] or 0) / 1000
                        settled = time.time() - end > 3 * 86400       # uploads of older drives are done
                        if not missing and (settled or age < 6 * 3600):
                            continue
                    st["phase"] = f"checking {route} ({i + 1}/{len(names)})"
                    files = self.cloud.route_files(dg, route, max_age_s=3600)
                    todo = [(n, k, meta) for n, f in sorted(files.items()) for k, meta in f.items()
                            if k in kinds and k not in have.get(n, ())]
                    if lan is not None and route in lan:
                        dev_segs = lan[route]["segments"]
                        local_side = [(n, k) for n, k, _ in todo if k in dev_segs.get(n, {})]
                        if local_side:
                            for n, k in local_side:
                                on_lan.setdefault(route, {}).setdefault(k, []).append(n)
                            todo = [x for x in todo if (x[0], x[1]) not in set(local_side)]
                            st["lan_files"] = st.get("lan_files", 0) + len(local_side)
                    if not todo:
                        continue
                    with lock:
                        pending[key] = pending.get(key, 0) + len(todo)
                        st["queued"] += len(todo)
                    for n, k, meta in todo:
                        futures.append(pool.submit(fetch, dg, route, n, k, meta))
                    with lock:
                        planned.add(key)
                        finished_now = pending[key] == 0 and key in touched
                    if finished_now:
                        route_finished(key)
                if on_lan and lan_dev is not None:
                    kinds_lan = sorted({k for r in on_lan.values() for k in r})
                    rlist = sorted(on_lan)
                    self.sync_jobs.submit("sync", f"Sync {len(rlist)} route(s) · {lan_dev.name} (instead of comma's servers)",
                                          self.sync, rlist, kinds_lan, lan_dev.id or None,
                                          key=f"sync:{lan_dev.id}:{','.join(rlist)}:{','.join(kinds_lan)}")
                    st.setdefault("lan_names", []).append(lan_dev.name)
            st["planning"] = False
            for f in futures:
                f.result()
        finally:
            st["planning"] = False
            pool.shutdown(wait=True)
            stop_ticker.set()
        lan_msg = (f"; {st['lan_files']} file(s) are on {', '.join(st['lan_names'])} on your network, so they're being "
                   "copied from it instead") if st.get("lan_files") else ""
        if not st["queued"]:
            job.update(1.0, ("Nothing to download from comma" + lan_msg) if lan_msg else "Already up to date")
            return {"files": 0, "bytes": 0, "lan_files": st.get("lan_files", 0)}
        el = max(1e-3, time.time() - st["t0"])
        msg = f"Downloaded {st['done'] - st['failed']} files, {st['bytes']/1e9:.2f} GB from comma ({st['bytes']/el/1e6:.0f} MB/s)" + lan_msg
        if errors:
            msg += f"; {len(errors)} failed (run it again to retry): " + "; ".join(errors[:3])
        job.update(1.0, msg)
        return {"files": st["done"] - st["failed"], "failed": st["failed"], "bytes": st["bytes"], "routes": len(touched)}

    # ------------------------------------------------------------ after download
    def stitch_camera(self, job, key: str, camera: str, h264: bool):
        """Stitch one camera, refusing to overwrite a video whose segments were deleted."""
        lib = self.lib
        segs = {n for n, f in lib.segment_files(key).items() if camera in f}
        pruned = set(lib.pruned(key).get(camera, []))
        vdir = lib.video_dir(key)
        existing = video.video_meta(vdir, camera)
        if pruned:
            if segs - pruned:
                raise RuntimeError(f"{video.CAMERAS[camera]}: some segments were already deleted after "
                                   "stitching, so new segments can't be merged into that video.")
            if h264 and not any(m["codec"] == "h264" for m in existing):
                return video.transcode_h264(job, vdir, camera)
            return next(iter(existing), None)
        return video.stitch(job, lib.segment_files(key), vdir, camera, h264)

    def video_up_to_date(self, key: str, camera: str) -> bool:
        lib = self.lib
        segs = {n for n, f in lib.segment_files(key).items() if camera in f}
        return any(video.covers(m, segs) for m in video.video_meta(lib.video_dir(key), camera))

    def prune(self, job, key: str) -> dict:
        """Delete camera segments whose stitched video is complete and verified. Logs are kept."""
        lib = self.lib
        vdir = lib.video_dir(key)
        freed, removed = 0, {}
        for cam in video.CAMERAS:
            segs = {n: f[cam] for n, f in lib.segment_files(key).items() if cam in f}
            if not segs:
                continue
            good = [m for m in video.video_meta(vdir, cam) if video.covers(m, set(segs)) and video.verified(vdir, m)]
            if not good:
                continue
            for n, f in segs.items():
                freed += f.stat().st_size
                f.unlink()
                try:
                    f.parent.rmdir()   # only succeeds if nothing (e.g. logs) is left in the segment folder
                except OSError:
                    pass
            lib.add_pruned(key, cam, list(segs))
            removed[cam] = len(segs)
            if job:
                job.update(None, f"Removed {len(segs)} {cam} segments")
        return {"removed": removed, "freed_mb": round(freed / 1e6)}

    def reparse(self, job, key: str, source: str = "rlog"):
        """Parse a drive again from scratch (new DBC, new opdash version...). Falls back to qlog
        when the drive has no rlogs."""
        lib = self.lib
        segs = lib.segment_files(key)
        if not any(source in f for f in segs.values()):
            other = "qlog" if source == "rlog" else "rlog"
            if not any(other in f for f in segs.values()):
                return {"key": key, "skipped": "no logs downloaded"}
            source = other
        shutil.rmtree(lib.parsed_dir(key) / source, ignore_errors=True)
        self.stores.clear()
        r = self.process_route(job, key, source)
        return {**r, "source": source}

    def parse_cpu_share(self) -> int:
        """CPU processes for one parse, so parallel parses share the machine instead of fighting."""
        import os
        cpus = max(1, (os.cpu_count() or 2) - 1)
        return max(1, min(8, cpus // max(1, int(self.cfg["parse_workers"] or 1))))

    def stitch_all(self, job, key: str, finished: bool = True):
        """Stitch every downloaded camera of a drive, then (optionally) clean up its segments."""
        lib = self.lib
        segs = lib.segment_files(key)
        cams = [c for c in video.CAMERAS if any(c in f for f in segs.values()) and not self.video_up_to_date(key, c)]
        out = {}
        for i, cam in enumerate(cams):
            job.update(0.05 + 0.85 * i / max(1, len(cams)), f"Stitching {video.CAMERAS[cam]}")
            try:
                self.stitch_camera(job, key, cam, bool(self.cfg["stitch_h264"]) and cam != "qcamera")
            except Exception as e:
                out.setdefault("stitch_errors", {})[cam] = str(e)
        if finished and self.cfg["prune_camera_segments"]:
            job.update(0.95, "Removing stitched camera segments")
            out["pruned"] = self.prune(job, key)
        return {"key": key, "stitched": cams, **out}

    def best_source(self, key: str) -> str:
        """rlog when it covers the drive about as well as the qlog does; otherwise the qlog. Drives
        downloaded from comma's servers often have qlogs for every segment but rlogs for only a few,
        and parsing just those few made the whole drive look a few minutes long."""
        segs = self.lib.segment_files(key)
        n_r = sum(1 for f in segs.values() if any("rlog" in x for x in f))
        n_q = sum(1 for f in segs.values() if any("qlog" in x for x in f))
        return "rlog" if n_r and n_r >= 0.9 * n_q else "qlog"

    def parse_best(self, job, key: str, force: bool = False):
        src = self.best_source(key)
        if force:
            return self.reparse(job, key, src)
        return {**self.process_route(job, key, src), "source": src}

    def schedule_processing(self, key: str, finished: bool = True, force_parse: bool = False) -> list:
        """Queue a drive's parse and its video work separately so they run at the same time.
        Drives with an unknown device stay sequential: parsing may move them to their real device folder."""
        name = key.split(":", 1)[1]
        segs = self.lib.segment_files(key)
        has_logs = any(("rlog" in f or "qlog" in f) for f in segs.values())
        has_cams = any(c in f for f in segs.values() for c in video.CAMERAS)
        if key.startswith(UNKNOWN + ":"):
            return [self.parse_jobs.submit("process", f"Parse + stitch · {name}", self.postprocess, key, finished,
                                           key=f"post:{key}")]
        jobs = []
        if has_logs:
            jobs.append(self.parse_jobs.submit("process", f"Parse · {name}", self.parse_best, key, force_parse,
                                               key=f"parse:{key}"))
        if has_cams:
            jobs.append(self.video_jobs.submit("video", f"Stitch · {name}", self.stitch_all, key, finished,
                                               key=f"stitch:{key}"))
        return jobs

    def postprocess(self, job, key: str, finished: bool = True):
        """Parse the logs, stitch every downloaded camera, optionally delete the camera segments."""
        lib = self.lib
        segs = lib.segment_files(key)
        has = lambda k: any(k in f for f in segs.values())
        out = {}
        if has("rlog") or has("qlog"):
            src = "rlog" if has("rlog") else "qlog"
            job.update(0.02, f"Parsing {src}")
            try:
                r = self.process_route(job, key, src)
                key = r.get("key", key)
            except Exception as e:
                out["parse_error"] = str(e)
        cams = [c for c in video.CAMERAS if has(c) and not self.video_up_to_date(key, c)]
        for i, cam in enumerate(cams):
            job.update(0.5 + 0.4 * i / max(1, len(cams)), f"Stitching {video.CAMERAS[cam]}")
            try:
                self.stitch_camera(job, key, cam, bool(self.cfg["stitch_h264"]) and cam != "qcamera")
            except Exception as e:
                out.setdefault("stitch_errors", {})[cam] = str(e)
        if finished and self.cfg["prune_camera_segments"]:
            job.update(0.95, "Removing stitched camera segments")
            out["pruned"] = self.prune(job, key)
        return {"key": key, **out}

    def move_storage(self, job, new_root: Path):
        old = self.cfg.storage
        new_root.mkdir(parents=True, exist_ok=True)
        if old.resolve() == new_root.resolve():
            return {"moved": 0}
        items = [d for d in old.iterdir() if d.is_dir()] if old.exists() else []
        moved = 0
        for i, d in enumerate(items):
            job.update(i / max(1, len(items)), f"Moving {d.name}")
            dst = new_root / d.name
            if dst.exists():
                # merge route folders
                for r in d.iterdir():
                    if not (dst / r.name).exists():
                        shutil.move(str(r), str(dst / r.name))
                        moved += 1
                shutil.rmtree(d, ignore_errors=True) if not any(d.iterdir()) else None
            else:
                shutil.move(str(d), str(dst))
                moved += 1
        # the deleted-drives list lives beside the drives: merge it into the new folder's
        old_del = Library(old).deleted() if old.exists() else {}
        if old_del:
            new_lib = Library(new_root)
            for k, v in old_del.items():
                new_lib.mark_deleted(k, v)
            try:
                (old / "deleted.json").unlink()
            except OSError:
                pass
        self.stores.clear()
        self.cfg.update({"storage_dir": str(new_root)})
        return {"moved": moved}

    def _auto_sync_loop(self):
        last: dict[str, float] = {}
        while True:
            time.sleep(15)
            c = self.cfg
            every = max(1, int(c["auto_sync_minutes"] or 10)) * 60
            for dev in list(self.devices.values()):
                if not dev.spec.get("auto_sync") or not dev.spec.get("host"):
                    continue
                if time.time() - last.get(dev.id, 0) < every:
                    continue
                last[dev.id] = time.time()
                try:
                    info = self.device_info(dev.id)
                    if c["skip_while_onroad"] and info.get("onroad"):
                        continue
                    self.sync_jobs.submit("sync", f"Auto-sync · {dev.name}", self.sync, None, None, dev.id,
                                          key=f"sync:{dev.id}")
                except DeviceError:
                    pass  # not on the network right now
            if c["cloud_auto_sync"] and c["comma_token"] and time.time() - last.get("cloud", 0) >= max(every, 1800):
                last["cloud"] = time.time()
                self.cloud_jobs.submit("sync", "Auto-sync · comma cloud", self.cloud_sync, key="cloud-sync")


A: App = None  # set in create_app


def _json(req_body: bytes):
    try:
        return json.loads(req_body or b"{}")
    except Exception:
        return {}


def err(msg, code=400):
    return JSONResponse({"error": msg}, status_code=code)


# ------------------------------------------------------------------ endpoints
async def index(request):
    # version the page's own files so a browser never keeps using an old app.js after an update
    html = (WEB / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "app.css"):
        v = int((WEB / name).stat().st_mtime)
        html = html.replace(f"/static/{name}", f"/static/{name}?v={v}")
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


async def get_config(request):
    return JSONResponse({"config": A.cfg.public(), "file_kinds": list(FILE_KINDS), "cameras": video.CAMERAS,
                         "data_dir": str(A.cfg.data_dir), "storage": str(A.cfg.storage),
                         "schema": bool(logs.find_log_capnp(A.cfg.schema_dir))})


async def set_config(request):
    body = _json(await request.body())
    body.pop("storage_dir", None)   # changed through /api/storage so files can be moved
    A.cfg.update(body)
    video.PREFERRED_ENCODER = A.cfg.get("video_encoder") or "auto"
    return JSONResponse({"config": A.cfg.public()})


async def system_check(request):
    from .checks import run_checks
    return JSONResponse({"checks": await asyncio.to_thread(run_checks)})


async def encoders(request):
    refresh = request.query_params.get("refresh") == "1"
    try:
        avail = await asyncio.to_thread(video.detect_encoders, refresh)
        using = video.pick_encoder()
    except Exception as e:
        return JSONResponse({"available": [], "using": None, "error": str(e), "labels": video.ENCODER_LABELS})
    return JSONResponse({"available": avail, "using": using, "labels": video.ENCODER_LABELS,
                         "preferred": video.PREFERRED_ENCODER})


def _dev_or_err(request, body: dict | None = None):
    dev_id = (body or {}).get("device") or request.query_params.get("device") or None
    try:
        return A.device(dev_id), None
    except DeviceError as e:
        return None, err(str(e), 404)


def _device_row(d: Device) -> dict:
    return {**d.spec, "name": d.spec.get("name") or "", "label": d.name, "last_info": d.last_info,
            "last_seen": d.last_seen, "transferring": d.transferring}


async def list_devices(request):
    return JSONResponse({"devices": [_device_row(d) for d in A.devices.values()], "names": A.device_names()})


async def save_device(request):
    b = _json(await request.body())
    host = str(b.get("host") or "").strip()
    if not host:
        return err("Enter the device's IP address.")
    specs = [dict(s) for s in A.cfg["devices"] or []]
    dev_id = b.get("id") or ""
    spec = next((s for s in specs if s["id"] == dev_id), None)
    if spec is None:
        used = {s["id"] for s in specs}
        n = 1
        while f"d{n}" in used:
            n += 1
        spec = {"id": f"d{n}", "dongle_id": "", "auto_sync": False}
        specs.append(spec)
    spec.update({"name": str(b.get("name") or "").strip(), "host": host,
                 "user": str(b.get("user") or "comma").strip(), "port": int(b.get("port") or 22),
                 "ssh_key": str(b.get("ssh_key") or "").strip(), "auto_sync": bool(b.get("auto_sync"))})
    A.cfg.update({"devices": specs})
    A.reload_devices()
    return JSONResponse({"device": _device_row(A.devices[spec["id"]])})


async def delete_device(request):
    dev_id = request.path_params["id"]
    A.cfg.update({"devices": [s for s in A.cfg["devices"] or [] if s.get("id") != dev_id]})
    A.reload_devices()
    return JSONResponse({"ok": True})


async def device_info(request):
    d, e = _dev_or_err(request)
    if e:
        return e
    # While files are streaming the device is plainly online; opening a second SSH
    # connection over a saturated Wi-Fi link is what used to time out and read "offline".
    if d.transferring and d.last_seen and time.time() - d.last_seen < 30:
        info = dict(d.last_info or {})
        info.update({"online": True, "transferring": True, "last_seen": d.last_seen})
        return JSONResponse(info)
    try:
        info = await _threaded(A.device_info, d.id or None)
        return JSONResponse(info)
    except DeviceError as e:
        return JSONResponse({"online": False, "error": str(e), "last": d.last_info,
                             "last_seen": d.last_seen, "transferring": d.transferring})


async def device_routes(request):
    d, e = _dev_or_err(request)
    if e:
        return e
    dongle = d.spec.get("dongle_id") or (d.remote_cache or {}).get("dongle") or A.dongle()
    try:
        remote = await _threaded(d.list_remote)
        d.remote_cache = {"routes": remote, "at": time.time(), "dongle": dongle}
    except DeviceError as ex:
        if not d.remote_cache:
            return err(str(ex), 503)
        remote = d.remote_cache["routes"]
    def on_disk():
        local = A.lib.scan()
        mine = [k for k in (make_key(dongle, rid) for rid in remote) if k in local]
        with ThreadPoolExecutor(SCAN_WORKERS) as pool:
            return local, dict(zip(mine, pool.map(A.lib.stitched, mine))), A.lib.deleted_routes()
    local, all_stitched, gone = await _threaded(on_disk)
    out = []
    for rid, r in remote.items():
        key = make_key(dongle, rid)
        loc = local.get(key, {"segments": {}})
        stitched = {k: set(v) for k, v in all_stitched.get(key, {}).items()}
        have = {k: 0 for k in FILE_KINDS}
        total = {k: 0 for k in FILE_KINDS}
        for num, files in r["segments"].items():
            for k in files:
                total[k] += 1
                if k in loc["segments"].get(num, {}) or num in stitched.get(k, ()):
                    have[k] += 1
        out.append({"id": rid, "key": key, "segments": len(r["segments"]), "mtime": r["mtime"], "bytes": r["bytes"],
                    "have": have, "total": total, "stitched": {k: len(v) for k, v in stitched.items()},
                    "deleted": rid in gone})
    out.sort(key=lambda x: -x["mtime"])
    return JSONResponse({"routes": out, "at": d.remote_cache["at"] if d.remote_cache else None, "dongle": dongle})


async def device_sync(request):
    body = _json(await request.body())
    d, e = _dev_or_err(request, body)
    if e:
        return e
    routes = body.get("routes")
    kinds = body.get("kinds")
    if routes:
        A.lib.undelete(routes)     # pulling a deleted drive by name means you want it back
    title = (f"Sync {len(routes)} route(s)" if routes else "Sync new drives") + f" · {d.name}"
    key = f"sync:{d.id}" if not routes else f"sync:{d.id}:{','.join(routes)}:{','.join(kinds or [])}"
    job = A.sync_jobs.submit("sync", title, A.sync, routes, kinds, d.id or None, key=key)
    return JSONResponse(job.as_dict())


async def device_reboot(request):
    b = _json(await request.body())
    d, e = _dev_or_err(request, b)
    if e:
        return e
    try:
        return JSONResponse(await _threaded(d.reboot))
    except DeviceError as ex:
        return err(str(ex), 409)


async def device_wifi(request):
    d, e = _dev_or_err(request)
    if e:
        return e
    try:
        return JSONResponse(await _threaded(d.wifi))
    except DeviceError as ex:
        return err(str(ex), 503)


async def device_exec(request):
    """Run a shell command on a device over ssh. Off unless the device_shell setting is on; only
    answers this computer, and needs an X-Opdash header (a custom header makes browsers refuse to
    send it from any other website). Every command is logged to device_shell.log."""
    if not A.cfg.get("device_shell"):
        return err("The device shell is turned off (setting device_shell).", 403)
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost") or request.headers.get("x-opdash") != "1":
        return err("forbidden", 403)
    b = _json(await request.body())
    d, e = _dev_or_err(request, b)
    if e:
        return e
    cmd = str(b.get("cmd") or "")
    if not cmd.strip():
        return err("no command")
    timeout = max(5, min(170, int(b.get("timeout") or 60)))
    try:
        with open(A.cfg.data_dir / "device_shell.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {d.name}  $ {cmd}\n")
    except Exception:
        pass

    def work():
        argv = d._ssh_argv(cmd, timeout=10)
        p = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return {"code": p.returncode, "out": p.stdout.decode(errors="replace")[-60000:],
                "err": p.stderr.decode(errors="replace")[-8000:]}
    try:
        return JSONResponse(await _threaded(work))
    except subprocess.TimeoutExpired:
        return err(f"timed out after {timeout} s", 504)


async def device_diag(request):
    d, e = _dev_or_err(request)
    if e:
        return e
    return JSONResponse(await _threaded(d.diagnose))


async def device_schema(request):
    job = A.jobs.submit("schema", "Fetch log schema",
                        lambda j: {"files": A.with_any_device(lambda d: d.fetch_schema(A.cfg.schema_dir))}, key="schema")
    return JSONResponse(job.as_dict())


# ---------------------------------------------------------------- comma cloud
async def cloud_status(request):
    if not A.cfg["comma_token"]:
        return JSONResponse({"token_set": False, "devices": []})
    try:
        me = await _threaded(A.cloud.me)
        devs = await _threaded(A.cloud_account_devices, request.query_params.get("refresh") == "1")
    except CloudError as e:
        return JSONResponse({"token_set": True, "error": str(e), "devices": []})
    lan = {d.spec.get("dongle_id"): d.id for d in A.devices.values() if d.spec.get("dongle_id")}
    for d in devs:
        d["lan_device"] = lan.get(d["dongle_id"])
    return JSONResponse({"token_set": True, "user": {k: me.get(k) for k in ("email", "username", "id", "points")},
                         "devices": devs})


async def cloud_token(request):
    b = _json(await request.body())
    tok = str(b.get("token") or "").strip()
    if tok.lower().startswith("jwt "):
        tok = tok[4:].strip()
    A.cfg.update({"comma_token": tok})
    A.cloud_devices_cache = None
    return JSONResponse({"token_set": bool(tok)})


async def cloud_routes(request):
    dongle = request.query_params.get("dongle", "")
    if not valid_name(dongle):
        return err("bad device id")
    try:
        croutes = await _threaded(A.cloud.routes, dongle, max(1, int(A.cfg["cloud_days"] or 30)))
    except CloudError as e:
        return err(str(e), 503)
    out = []
    gone = A.lib.deleted_routes()
    for route, r in croutes.items():
        key = make_key(dongle, route)
        have = A._local_has(key)
        files = A.cloud.cached_files(dongle, route)
        up = {k: 0 for k in FILE_KINDS}
        got = {k: 0 for k in FILE_KINDS}
        for n in r["segments"]:
            for k in FILE_KINDS:
                if files is not None and k in files.get(n, {}):
                    up[k] += 1
                if k in have.get(n, ()):
                    got[k] += 1
        stitched = {k: len(v) for k, v in A.lib.stitched(key).items()} if A.lib.exists(key) else {}
        out.append({"id": route, "key": key, "segments": len(r["segments"]), "start_ms": r["start_ms"],
                    "end_ms": r["end_ms"], "have": got, "uploaded": up if files is not None else None,
                    "stitched": stitched, "deleted": route in gone})
    out.sort(key=lambda x: -(x["start_ms"] or 0))
    return JSONResponse({"routes": out})


async def cloud_probe(request):
    dongle = request.query_params.get("dongle", "")
    if not valid_name(dongle):
        return err("bad device id")
    return JSONResponse({"probe": await _threaded(A.cloud.probe, dongle, max(1, int(A.cfg["cloud_days"] or 30)))})


async def cloud_sync_ep(request):
    b = _json(await request.body())
    dongle = b.get("dongle") or None
    if dongle and not valid_name(dongle):
        return err("bad device id")
    routes, kinds = b.get("routes"), b.get("kinds")
    if routes:
        A.lib.undelete(routes)     # downloading a deleted drive by name means you want it back
    title = f"Download {len(routes)} drive(s) from comma" if routes else "Download new drives from comma"
    key = "cloud-sync" if not routes else f"cloud-sync:{dongle}:{','.join(routes)}:{','.join(kinds or [])}"
    job = A.cloud_jobs.submit("sync", title, A.cloud_sync, dongle, routes, kinds, key=key)
    return JSONResponse(job.as_dict())


async def list_routes(request):
    """Always answered from memory; ?known=<version> skips the drives if they haven't changed."""
    q = request.query_params
    return Response(A.drives.response(A.device_names(), q.get("known", ""), poll="poll" in q),
                    media_type="application/json")


async def refresh_routes(request):
    A.drives.request()
    return JSONResponse({"refreshing": True})


async def _route_or_404(request):
    rid = request.path_params["route"]
    if not parse_key(rid) or not await _threaded(A.lib.exists, rid):
        return None, err("route not found", 404)
    return rid, None


# Which encodeIdx service in the logs describes each stitched camera's frames (names differ by device)
_ENC_IDX = {"fcamera": ("roadEncodeIdx", "narrowRoadEncodeIdx"), "ecamera": ("wideRoadEncodeIdx",),
            "dcamera": ("driverEncodeIdx", "cabinEncodeIdx"), "qcamera": ("qRoadEncodeIdx", "qNarrowRoadEncodeIdx")}


def video_sync(st) -> dict:
    """{camera: {seg: {"start": route time of the segment's first frame (from its capture
    timestamp), "frames": frame count}}}. A video segment does not start exactly on the log
    minute: the first frame is captured ~1 s after the log rotates, so lining video up by
    segment number alone puts the video ~1 s ahead of the data."""
    t0 = st.index.get("t0_ns")
    if t0 is None:
        return {}
    out = {}
    for cam, svcs in _ENC_IDX.items():
        for svc in svcs:
            num, sid, sof = (st.get(f"/{svc}/{f}") for f in ("segmentNum", "segmentId", "timestampSof"))
            if num is None or sid is None or sof is None:
                continue
            n, i, ts = (np.asarray(x[1], dtype=np.float64) for x in (num, sid, sof))
            m = min(len(n), len(i), len(ts))
            n, i, ts = n[:m], i[:m], ts[:m]
            segs = {}
            for seg in np.unique(n[~np.isnan(n)]).astype(int):
                sel = (n == seg) & ~np.isnan(i) & ~np.isnan(ts) & (ts > 0)
                if not sel.any():
                    continue
                k = np.argmin(np.where(sel, i, np.inf))
                if i[k] > 2:          # this log doesn't have the segment's first frames (qlog decimation etc.)
                    continue
                first = float(ts[k] - i[k] * 5e7)           # back to frame 0 at 20 fps
                segs[int(seg)] = {"start": round((first - t0) / 1e9, 4), "frames": int(np.nanmax(i[sel])) + 1}
            if segs:
                out[cam] = segs
                break
    return out


async def get_route(request):
    rid, lib = await _route_or_404(request)
    if rid is None:
        return lib
    L = A.lib

    def read():
        segs = L.segment_files(rid)
        sts = [f.stat() for fs in segs.values() for f in fs.values()]
        summ = route_summary(rid, {"segments": segs, "mtime": max((s.st_mtime for s in sts), default=0),
                                   "bytes": sum(s.st_size for s in sts)}, L)
        summ["videos"] = video.existing_videos(L.video_dir(rid))
        summ["processed"] = {s: (L.parsed_dir(rid) / s / "index.json").exists() for s in ("qlog", "rlog")}
        clips = L.clips_dir(rid)
        summ["clips"] = sorted(p.name for p in clips.glob("*.mp4")) if clips.exists() else []
        return summ
    summ = await _threaded(read)

    def sync():
        out = {}
        for s in ("qlog", "rlog"):
            st = A.store(rid, s) if summ["processed"][s] else None
            if st:
                try:
                    out[s] = video_sync(st)
                except Exception as e:      # never block opening a drive over this
                    print(f"[opdash] video sync for {rid} {s}: {e}")
        return out
    summ["video_sync"] = await _threaded(sync)
    return JSONResponse(summ)


async def process_route(request):
    rid, _ = await _route_or_404(request)
    if rid is None:
        return _
    source = _json(await request.body()).get("source", "qlog")
    if source not in ("qlog", "rlog"):
        return err("source must be qlog or rlog")
    job = A.parse_jobs.submit("process", f"Parse {source} · {rid}", A.process_route, rid, source,
                        key=f"process:{rid}:{source}")
    return JSONResponse(job.as_dict())


async def signal_list(request):
    rid = request.path_params["route"]
    source = request.query_params.get("source", "qlog")
    st = A.store(rid, source) if parse_key(rid) else None
    if not st:
        return err("not processed", 404)
    return JSONResponse({"signals": st.signal_list(), "t0_ns": st.index["t0_ns"]})


async def signal_data(request):
    """Binary: uint32 n, pad to 8, float64 t[n], float64 v[n] (NaNs removed)."""
    rid = request.path_params["route"]
    source = request.query_params.get("source", "qlog")
    path = request.query_params.get("path", "")
    st = A.store(rid, source) if parse_key(rid) else None
    if not st:
        return err("not processed", 404)
    # decoded CAN keeps NaN ("empty"/"invalid" values) so the plot shows a gap there
    # Revalidate every time against the parse's version: a re-parse changes the data under the
    # same URL, and a long max-age kept showing the old (e.g. half-finished) parse in the browser.
    try:
        ver = (st.root / "index.json").stat().st_mtime_ns
    except OSError:
        ver = 0
    etag = f'"{ver:x}-{zlib.crc32(path.encode()):x}"'
    hdrs = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=hdrs)
    r = st.get(path) if path.startswith("/can/") else st.get_valid(path)
    if r is None:
        return err("no such signal", 404)
    t, v = r
    t, v = np.asarray(t), np.asarray(v, dtype=np.float64)
    buf = struct.pack("<II", len(t), 0) + t.astype("<f8").tobytes() + v.astype("<f8").tobytes()
    return Response(buf, media_type="application/octet-stream", headers=hdrs)


async def signal_window(request):
    """Several signals over [t0, t1], plus the last sample before t0 so values can be held.
    Body: {"source", "t0", "t1", "paths": [...]}. Used by the radar view, which needs ~150 CAN
    signals around the playhead but never the whole drive."""
    rid = request.path_params["route"]
    b = _json(await request.body())
    st = A.store(rid, b.get("source", "qlog")) if parse_key(rid) else None
    if not st:
        return err("not processed", 404)
    t0, t1 = float(b.get("t0", 0)), float(b.get("t1", 0))
    if not t1 > t0 or t1 - t0 > 120:
        return err("window must be 0-120 s")
    paths = [p for p in (b.get("paths") or [])[:400] if isinstance(p, str)]

    def work():
        out = {}
        for p in paths:
            r = st.get(p)
            if r is None:
                continue
            t, v = r
            i0 = max(0, int(np.searchsorted(t, t0, side="right")) - 1)
            i1 = int(np.searchsorted(t, t1, side="right"))
            tt, vv = t[i0:i1], np.asarray(v[i0:i1], dtype=np.float64)
            out[p] = {"t": np.round(tt, 3).tolist(),
                      "v": [None if x != x else round(float(x), 4) for x in vv]}
        return out

    return JSONResponse({"t0": t0, "t1": t1, "signals": await _threaded(work)})


async def export_csv(request):
    rid = request.path_params["route"]
    q = request.query_params
    st = A.store(rid, q.get("source", "qlog")) if parse_key(rid) else None
    if not st:
        return err("not processed", 404)
    paths = [p for p in q.get("paths", "").split(",") if p]
    rate = float(q.get("hz", "20"))
    t0, t1 = float(q.get("start", "nan")), float(q.get("end", "nan"))
    sigs = [(p, st.get_valid(p)) for p in paths]
    sigs = [(p, r) for p, r in sigs if r is not None and len(r[0])]
    if not sigs:
        return err("no signals")
    lo = min(r[0][0] for _, r in sigs) if np.isnan(t0) else t0
    hi = max(r[0][-1] for _, r in sigs) if np.isnan(t1) else t1
    grid = np.arange(lo, hi, 1.0 / rate)

    def gen():
        yield "t," + ",".join(p for p, _ in sigs) + "\n"
        cols = []
        for p, (t, v) in sigs:
            col = logs._step_at(t, v, grid)
            lab = st.labels(p)
            cols.append((col, lab))
        for i in range(0, len(grid), 2000):
            out = io.StringIO()
            for j in range(i, min(i + 2000, len(grid))):
                row = [f"{grid[j]:.3f}"]
                for col, lab in cols:
                    x = col[j]
                    if np.isnan(x):
                        row.append("")
                    elif lab is not None:
                        row.append(lab[int(x)] if 0 <= int(x) < len(lab) else "")
                    else:
                        row.append(f"{x:.6g}")
                out.write(",".join(row) + "\n")
            yield out.getvalue()

    return StreamingResponse(gen(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{rid.split(':')[-1]}.csv"'})


async def build_video(request):
    rid, _ = await _route_or_404(request)
    if rid is None:
        return _
    body = _json(await request.body())
    cam, h264 = body.get("camera", "qcamera"), bool(body.get("h264"))
    job = A.video_jobs.submit("video", f"Stitch {video.CAMERAS.get(cam, cam)}{' (H.264)' if h264 else ''}",
                        A.stitch_camera, rid, cam, h264,
                        key=f"video:{rid}:{cam}:{h264}")
    return JSONResponse(job.as_dict())


def _safe_file(rid, sub, name):
    if not parse_key(rid) or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = (A.lib.video_dir(rid) if sub == "video" else A.lib.clips_dir(rid)) / name
    return p if p.exists() else None


async def serve_video(request):
    p = _safe_file(request.path_params["route"], "video", request.path_params["name"])
    if not p:
        return err("not found", 404)
    return FileResponse(p, media_type="video/mp4")


async def make_clip(request):
    rid, _ = await _route_or_404(request)
    if rid is None:
        return _
    b = _json(await request.body())
    if b.get("files"):
        job = A.jobs.submit("clip", f"Export {len(b['files'])}-camera clip",
                            lambda j: video.clip_multi(j, A.lib.video_dir(rid), A.lib.clips_dir(rid), b["files"]).name)
    else:
        job = A.jobs.submit("clip", "Export clip", lambda j: video.clip(j, A.lib.video_dir(rid), A.lib.clips_dir(rid), b["file"], b["start"],
                                                                       b["end"], bool(b.get("reencode"))).name)
    return JSONResponse(job.as_dict())


async def serve_clip(request):
    p = _safe_file(request.path_params["route"], "clips", request.path_params["name"])
    if not p:
        return err("not found", 404)
    return FileResponse(p, media_type="video/mp4", filename=p.name)


def delete_drive(key: str):
    """Delete a drive from this computer and put it on the deleted list, so syncs skip it."""
    lib = A.lib
    info = {"at": int(time.time())}
    try:
        st = json.loads((lib.parsed_dir(key) / "stats.json").read_text())
        info.update({"start_ms": st.get("start_unix_ms"), "duration_s": st.get("duration_s"),
                     "distance_m": st.get("distance_m")})
    except Exception:
        pass
    lib.mark_deleted(key, info)       # first: a sync running right now won't re-create it
    A.stores.clear()
    shutil.rmtree(lib.route_dir(key), ignore_errors=True)
    if lib.exists(key):
        A.drives.request()            # something couldn't be deleted: show what's left
    else:
        A.drives.remove(key)


async def deleted_list(request):
    d = A.lib.deleted()
    out = [{"key": k, "dongle": k.split(":", 1)[0], "route": k.split(":", 1)[1], **v} for k, v in d.items() if ":" in k]
    out.sort(key=lambda x: -(x.get("start_ms") or x.get("at", 0) * 1000))
    return JSONResponse({"deleted": out, "names": A.device_names()})


async def deleted_restore(request):
    b = _json(await request.body())
    keys = [str(k) for k in (b.get("keys") or [])]
    if b.get("all"):
        keys = list(A.lib.deleted())
    return JSONResponse({"restored": A.lib.undelete(keys)})


async def delete_route(request):
    rid, lib = await _route_or_404(request)
    if rid is None:
        return lib
    what = request.query_params.get("what", "cache")
    L = A.lib
    A.stores.clear()
    if what == "all":
        await _threaded(delete_drive, rid)
    else:
        # parsed data only: stitched videos may be the only copy once segments are pruned
        await _threaded(lambda: shutil.rmtree(L.parsed_dir(rid), ignore_errors=True))
        A.drives.request()
    return JSONResponse({"ok": True})


def _roots():
    import os
    import string
    out = []
    if os.name == "nt":
        out += [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
    else:
        out.append("/")
    home = Path.home()
    out += [str(p) for p in (home, home / "Desktop", home / "Documents") if p.exists()]
    return out


async def fs_list(request):
    """Folder browser for picking the storage / import folder (the server runs on your computer)."""
    raw = request.query_params.get("path") or str(A.cfg.storage if A.cfg.storage.exists() else Path.home())
    p = Path(raw).expanduser()
    try:
        p = p.resolve()
        dirs = sorted((c.name for c in p.iterdir() if c.is_dir() and not c.name.startswith((".", "$"))),
                      key=str.lower)
    except (OSError, PermissionError) as e:
        return err(f"Can't open {raw}: {e}")
    parent = str(p.parent) if p.parent != p else None
    return JSONResponse({"path": str(p), "parent": parent, "dirs": dirs, "roots": _roots()})


async def fs_mkdir(request):
    b = _json(await request.body())
    try:
        p = Path(b["path"]).expanduser() / b["name"]
        if not b["name"] or any(c in b["name"] for c in '\\/:*?"<>|'):
            return err("Not a valid folder name.")
        p.mkdir(parents=False, exist_ok=False)
    except Exception as e:
        return err(str(e))
    return JSONResponse({"path": str(p)})


async def set_storage(request):
    b = _json(await request.body())
    raw = (b.get("path") or "").strip()
    if not raw:
        return err("Choose a folder.")
    new = Path(raw).expanduser()
    if not new.is_absolute():
        return err("Use a full path, like C:\\Users\\you\\Desktop\\Openpilot\\drives")
    try:
        new.mkdir(parents=True, exist_ok=True)
        probe = new / ".opdash-write-test"
        probe.write_text("ok")
        probe.unlink()
    except Exception as e:
        return err(f"Can't write to that folder: {e}")
    if b.get("move"):
        job = A.jobs.submit("storage", "Move drives to new folder", A.move_storage, new, key="storage")
        return JSONResponse({"job": job.as_dict()})
    A.stores.clear()
    A.cfg.update({"storage_dir": str(new)})
    return JSONResponse({"storage": str(A.cfg.storage)})


async def import_drives(request):
    b = _json(await request.body())
    src = Path((b.get("path") or "").strip()).expanduser()
    if not src.is_dir():
        return err("That folder doesn't exist.")
    dongle = (b.get("dongle") or "").strip() or UNKNOWN
    if not valid_name(dongle):
        return err("Device ID should be letters and numbers only.")
    job = A.jobs.submit("import", f"Import from {src.name}",
                        lambda j: {"files": import_folder(src, A.lib, dongle, bool(b.get("move")), j)},
                        key=f"import:{src}")
    return JSONResponse(job.as_dict())


VENDOR = {
    "uPlot.iife.min.js": "https://cdn.jsdelivr.net/npm/uplot@1.6.31/dist/uPlot.iife.min.js",
    "uPlot.min.css": "https://cdn.jsdelivr.net/npm/uplot@1.6.31/dist/uPlot.min.css",
    "leaflet.js": "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js",
    "leaflet.css": "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css",
}


async def vendor(request):
    """Serve uPlot/Leaflet from a local copy, downloading it once so the UI works offline later."""
    name = request.path_params["name"]
    if name not in VENDOR:
        return err("not found", 404)
    local = A.cfg.data_dir / "vendor" / name
    if not local.exists():
        def fetch():
            import urllib.request
            local.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(VENDOR[name], timeout=15) as r:
                data = r.read()
            local.write_bytes(data)
        try:
            await _threaded(fetch)
        except Exception:
            # no internet: let the browser try the CDN itself
            from starlette.responses import RedirectResponse
            return RedirectResponse(VENDOR[name])
    mt = "text/css" if name.endswith(".css") else "application/javascript"
    return FileResponse(local, media_type=mt)


async def prune_route(request):
    rid, _ = await _route_or_404(request)
    if rid is None:
        return _
    job = A.video_jobs.submit("prune", "Free up space", A.prune, rid, key=f"prune:{rid}")
    return JSONResponse(job.as_dict())


async def reprocess_route(request):
    rid, _ = await _route_or_404(request)
    if rid is None:
        return _
    jobs = [j.as_dict() for j in A.schedule_processing(rid, True)]
    if not jobs:
        return err("Nothing to parse or stitch for this drive.")
    return JSONResponse({**jobs[-1], "jobs": jobs})


async def bulk_action(request):
    """Run an action on many drives: {"keys": [...], "action": "reparse"|"postprocess"|"prune"|"delete",
    "source": "rlog"|"qlog"}. Queued one drive at a time."""
    b = _json(await request.body())
    action = b.get("action")
    keys = [k for k in (b.get("keys") or []) if parse_key(k) and A.lib.exists(k)]
    if not keys:
        return err("No drives selected.")
    jobs = []
    for k in keys:
        name = k.split(":", 1)[1]
        if action == "reparse":
            src = b.get("source") or "rlog"
            jobs.append(A.parse_jobs.submit("process", f"Re-parse {src} · {name}", A.reparse, k, src,
                                            key=f"reparse:{k}").as_dict())
        elif action == "postprocess":
            jobs += [j.as_dict() for j in A.schedule_processing(k, True)]
        elif action == "prune":
            jobs.append(A.video_jobs.submit("prune", f"Free up space · {name}", A.prune, k,
                                            key=f"prune:{k}").as_dict())
        elif action == "delete":
            await _threaded(delete_drive, k)
        else:
            return err("Unknown action.")
    return JSONResponse({"queued": len(jobs), "jobs": jobs})


async def signal_values(request):
    rid = request.path_params["route"]
    q = request.query_params
    st = A.store(rid, q.get("source", "qlog")) if parse_key(rid) else None
    if not st:
        return err("not processed", 404)
    try:
        t = float(q.get("t", "0"))
    except ValueError:
        return err("bad t")
    return JSONResponse({"t": t, "values": logs.values_at(st, t, q.get("prefix", ""))})


async def dbc_list(request):
    custom = [p.name for p in sorted(A.cfg.dbc_custom.glob("*.dbc"))]
    cars_map = A.cfg["custom_dbc_cars"]
    if cars_map is None:      # not set up yet: show today's behaviour (everything on every car)
        cars_map = {"*": custom}
    return JSONResponse({"files": [p.stem for p in A.dbc_files()], "custom": custom,
                         "custom_dir": str(A.cfg.dbc_custom), "choice": A.cfg["dbc"],
                         "map": A.cfg["dbc_map"] or {}, "custom_cars": cars_map,
                         "cars": await _threaded(A.known_cars)})


async def dbc_custom_set(request):
    """{"custom_cars": {"*": [...], "<fingerprint>": [...]}, "reparse": bool}"""
    b = _json(await request.body())
    m = b.get("custom_cars")
    if not isinstance(m, dict):
        return err("custom_cars must be an object")
    clean = {str(k): sorted({str(x) for x in v}) for k, v in m.items() if isinstance(v, list)}
    old = A.cfg["custom_dbc_cars"]
    A.cfg.update({"custom_dbc_cars": {k: v for k, v in clean.items() if v}})
    jobs = []
    if b.get("reparse"):
        # re-parse drives of the cars whose list changed so the plots pick it up
        before = old if old is not None else {"*": [p.name for p in A.cfg.dbc_custom.glob("*.dbc")]}
        changed_all = sorted(before.get("*", [])) != clean.get("*", [])
        for car in await _threaded(A.known_cars):
            fp = car["fingerprint"]
            if changed_all or sorted(before.get(fp, [])) != clean.get(fp, []):
                for k in await _threaded(A.drives_of_car, fp):
                    src = "rlog" if A.lib.segment_files(k) and any("rlog" in f for f in A.lib.segment_files(k).values()) else "qlog"
                    jobs.append(A.parse_jobs.submit("process", f"Re-parse {src} · {k.split(':', 1)[1]}", A.reparse,
                                                    k, src, key=f"reparse:{k}").as_dict())
    return JSONResponse({"custom_cars": A.cfg["custom_dbc_cars"], "queued": len(jobs)})


async def dbc_fetch(request):
    A.cfg.update({"dbc_map": {}})   # re-ask the device which DBC each car uses
    job = A.jobs.submit("dbc", "Fetch CAN databases", A.get_dbcs, key="dbc")
    return JSONResponse(job.as_dict())


async def jobs(request):
    return JSONResponse({"jobs": sorted(A.jobs.list() + A.sync_jobs.list() + A.cloud_jobs.list() + A.parse_jobs.list() + A.video_jobs.list(),
                                        key=lambda j: -j["created"])})


async def _threaded(fn, *a):
    import anyio
    return await anyio.to_thread.run_sync(lambda: fn(*a))


def create_app(data_dir: Path) -> Starlette:
    global A
    A = App(data_dir)
    routes = [
        Route("/", index),
        Route("/api/config", get_config, methods=["GET"]),
        Route("/api/config", set_config, methods=["POST"]),
        Route("/api/encoders", encoders, methods=["GET"]),
        Route("/api/system/check", system_check, methods=["GET"]),
        Route("/api/devices", list_devices, methods=["GET"]),
        Route("/api/devices", save_device, methods=["POST"]),
        Route("/api/devices/{id}", delete_device, methods=["DELETE"]),
        Route("/api/cloud", cloud_status),
        Route("/api/cloud/token", cloud_token, methods=["POST"]),
        Route("/api/cloud/routes", cloud_routes),
        Route("/api/cloud/probe", cloud_probe),
        Route("/api/cloud/sync", cloud_sync_ep, methods=["POST"]),
        Route("/api/device/info", device_info),
        Route("/api/device/diag", device_diag),
        Route("/api/device/reboot", device_reboot, methods=["POST"]),
        Route("/api/device/wifi", device_wifi),
        Route("/api/device/exec", device_exec, methods=["POST"]),
        Route("/api/device/routes", device_routes),
        Route("/api/device/sync", device_sync, methods=["POST"]),
        Route("/api/device/schema", device_schema, methods=["POST"]),
        Route("/api/routes", list_routes),
        Route("/api/routes/refresh", refresh_routes, methods=["POST"]),
        Route("/api/routes/{route}", get_route, methods=["GET"]),
        Route("/api/routes/{route}", delete_route, methods=["DELETE"]),
        Route("/api/routes/{route}/process", process_route, methods=["POST"]),
        Route("/api/routes/{route}/signals", signal_list),
        Route("/api/routes/{route}/signal", signal_data),
        Route("/api/routes/{route}/export.csv", export_csv),
        Route("/api/routes/{route}/window", signal_window, methods=["POST"]),
        Route("/api/routes/{route}/video", build_video, methods=["POST"]),
        Route("/api/routes/{route}/video/{name}", serve_video),
        Route("/api/routes/{route}/clip", make_clip, methods=["POST"]),
        Route("/api/routes/{route}/clips/{name}", serve_clip),
        Route("/api/jobs", jobs),
        Route("/api/bulk", bulk_action, methods=["POST"]),
        Route("/api/deleted", deleted_list),
        Route("/api/deleted/restore", deleted_restore, methods=["POST"]),
        Route("/api/routes/{route}/values", signal_values),
        Route("/api/routes/{route}/prune", prune_route, methods=["POST"]),
        Route("/api/routes/{route}/postprocess", reprocess_route, methods=["POST"]),
        Route("/api/dbc", dbc_list),
        Route("/api/dbc/fetch", dbc_fetch, methods=["POST"]),
        Route("/api/dbc/custom", dbc_custom_set, methods=["POST"]),
        Route("/api/fs/list", fs_list),
        Route("/api/fs/mkdir", fs_mkdir, methods=["POST"]),
        Route("/api/storage", set_storage, methods=["POST"]),
        Route("/api/import", import_drives, methods=["POST"]),
        Route("/vendor/{name}", vendor),
        Mount("/static", StaticFiles(directory=WEB), name="static"),
    ]
    return Starlette(routes=routes)
