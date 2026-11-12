"""comma's cloud (api.comma.ai, the same API comma connect and useradmin use).

Sign-in: comma accounts log in with Google / Apple / GitHub, so there is no password to give
opdash. Instead you paste an access token from https://jwt.comma.ai (sent as
`Authorization: JWT <token>`). It is stored only in opdash's config.json on this computer.

What can be downloaded is whatever the device has uploaded: qlogs and qcamera upload
automatically; rlogs and full cameras only after they were requested (comma connect →
"upload all files", or useradmin).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = os.environ.get("OPDASH_COMMA_API", "https://api.commadotai.com")
UA = "opdash"

# /v1/route/<name>/files keys -> opdash file kinds
FILE_KEYS = {"qlogs": "qlog", "logs": "rlog", "qcameras": "qcamera", "cameras": "fcamera",
             "ecameras": "ecamera", "dcameras": "dcamera"}
_SEG_FILE_RE = re.compile(r"/(\d+)/([^/?#]+)(?:[?#]|$)")
FILES_MIN_INTERVAL = 13.0   # /files is rate limited to 5 calls a minute


class CloudError(RuntimeError):
    pass


class Cloud:
    def __init__(self, token_fn, cache_path: Path):
        self.token_fn = token_fn
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._last_files_call = 0.0
        try:
            self.cache = json.loads(cache_path.read_text())
        except Exception:
            self.cache = {}

    # ---------------------------------------------------------------- http
    def _get(self, path: str, params: dict | None = None, timeout: int = 30):
        tok = (self.token_fn() or "").strip()
        if not tok:
            raise CloudError("No comma account token set. Paste one from jwt.comma.ai on the Device tab.")
        url = API.rstrip("/") + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": f"JWT {tok}", "User-Agent": UA,
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise CloudError("comma rejected the token (expired or wrong). Get a new one at jwt.comma.ai.")
            if e.code == 429:
                raise CloudError("comma's API is rate limiting requests; try again in a minute.")
            body = e.read().decode(errors="replace")[:200]
            raise CloudError(f"comma API error {e.code}: {body}")
        except urllib.error.URLError as e:
            raise CloudError(f"Can't reach comma's servers: {e.reason}")

    # ---------------------------------------------------------------- account
    def me(self) -> dict:
        return self._get("/v1/me/")

    def devices(self) -> list[dict]:
        out = []
        for d in self._get("/v1/me/devices/"):
            out.append({
                "dongle_id": d.get("dongle_id"),
                "alias": d.get("alias") or "",
                "device_type": d.get("device_type") or "",
                "is_owner": bool(d.get("is_owner")),
                "prime": bool(d.get("prime")),
                "last_athena_ping": d.get("last_athena_ping"),
                "openpilot_version": d.get("openpilot_version") or "",
            })
        return out

    def location(self, dongle: str) -> dict | None:
        try:
            return self._get(f"/v1/devices/{dongle}/location")
        except CloudError:
            return None

    # ---------------------------------------------------------------- routes
    # Ways to list a device's drives, newest API first (the documented /segments endpoint
    # was retired; comma connect uses /routes_segments)
    def _route_list_calls(self, dongle: str, days: int):
        now = int(time.time() * 1000)
        frm = now - days * 86400_000
        return [
            ("routes_segments", f"/v1/devices/{dongle}/routes_segments", {"start": frm, "end": now}),
            ("routes", f"/v1/devices/{dongle}/routes", {"start": frm, "end": now, "limit": 500}),
            ("segments", f"/v1/devices/{dongle}/segments", {"from": frm, "to": now}),
        ]

    def probe(self, dongle: str, days: int = 30) -> list[dict]:
        """Which route-listing endpoints answer, for troubleshooting (no token in the output)."""
        out = []
        for name, path, params in self._route_list_calls(dongle, days):
            try:
                r = self._get(path, params, timeout=60)
                first = r[0] if isinstance(r, list) and r else r
                out.append({"name": name, "ok": True, "count": len(r) if isinstance(r, list) else None,
                            "keys": sorted(first)[:40] if isinstance(first, dict) else str(type(first))})
            except CloudError as e:
                out.append({"name": name, "ok": False, "error": str(e)[:160]})
        return out

    @staticmethod
    def _ms(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return int(v if v > 1e11 else v * 1000)
        try:
            from datetime import datetime
            return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
        except Exception:
            return None

    def routes(self, dongle: str, days: int = 30) -> dict:
        """{route: {"segments": [nums], "start_ms": .., "end_ms": ..}}."""
        last_err = None
        for name, path, params in self._route_list_calls(dongle, days):
            try:
                rows = self._get(path, params, timeout=60)
            except CloudError as e:
                last_err = e
                if "error 404" in str(e) or "error 405" in str(e):
                    continue
                raise
            if isinstance(rows, dict):
                rows = rows.get("routes") or rows.get("segments") or []
            return self._parse_routes(rows or [])
        raise last_err or CloudError("comma didn't return a drive list")

    def _parse_routes(self, rows: list) -> dict:
        routes: dict = {}
        for s in rows:
            if not isinstance(s, dict):
                continue
            name = s.get("fullname") or s.get("canonical_route_name") or ""
            num = s.get("number")
            if not name and s.get("canonical_name"):
                cn = s["canonical_name"]
                name, _, n = cn.rpartition("--")
                num = int(n) if n.isdigit() else num
            route = name.split("|", 1)[-1] if "|" in name else name.split("/", 1)[-1]
            if not route:
                continue
            r = routes.setdefault(route, {"segments": set(), "start_ms": None, "end_ms": None})
            if num is not None:                       # one row per segment
                r["segments"].add(int(num))
            elif s.get("segment_numbers"):            # one row per route
                r["segments"].update(int(x) for x in s["segment_numbers"])
            else:
                top = max([int(s.get(k) or -1) for k in ("maxqlog", "maxlog", "maxqcamera", "maxcamera")] + [-1])
                r["segments"].update(range(top + 1))
            st = self._ms(s.get("start_time_utc_millis") or s.get("start_time"))
            en = self._ms(s.get("end_time_utc_millis") or s.get("end_time"))
            if st:
                r["start_ms"] = min(r["start_ms"] or st, st)
            if en:
                r["end_ms"] = max(r["end_ms"] or en, en)
        for r in routes.values():
            r["segments"] = sorted(r["segments"])
        return routes

    def route_files(self, dongle: str, route: str, max_age_s: float = 6 * 3600, force: bool = False) -> dict:
        """{seg: {kind: {"url", "name"}}} of uploaded files. Cached, because comma allows only
        5 of these calls a minute; signed URLs are refreshed when the cache is older than max_age_s."""
        ck = f"{dongle}|{route}"
        with self._lock:
            hit = self.cache.get(ck)
            if hit and not force and time.time() - hit["at"] < max_age_s:
                return {int(k): v for k, v in hit["files"].items()}
            wait = FILES_MIN_INTERVAL - (time.time() - self._last_files_call)
            if wait > 0:
                time.sleep(wait)
            self._last_files_call = time.time()
            raw = self._get(f"/v1/route/{urllib.parse.quote(ck, safe='')}/files")
            files: dict = {}
            for key, kind in FILE_KEYS.items():
                for url in raw.get(key) or []:
                    m = _SEG_FILE_RE.search(urllib.parse.urlsplit(url).path + "?")
                    if not m:
                        continue
                    files.setdefault(int(m.group(1)), {})[kind] = {"url": url, "name": m.group(2)}
            self.cache[ck] = {"at": time.time(), "files": {str(k): v for k, v in files.items()}}
            self._save()
            return files

    def cached_files(self, dongle: str, route: str) -> dict | None:
        hit = self.cache.get(f"{dongle}|{route}")
        return {int(k): v for k, v in hit["files"].items()} if hit else None

    def _save(self):
        try:
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache))
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    # ---------------------------------------------------------------- download
    @staticmethod
    def download(url: str, dest: Path, progress=None) -> int:
        """Stream a signed file URL (no comma token is sent to the storage server)."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".cloud.part")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        n = 0
        try:
            with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
                while True:
                    buf = r.read(1 << 20)
                    if not buf:
                        break
                    fh.write(buf)
                    n += len(buf)
                    if progress:
                        progress(len(buf))
        except urllib.error.HTTPError as e:
            tmp.unlink(missing_ok=True)
            raise CloudError(f"download failed ({e.code}) for {dest.name}")
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, dest)
        return n
