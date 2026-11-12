"""Settings stored as JSON in the data directory (default ~/.opdash)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

DEFAULTS = {
    "device_host": "",            # IP of the comma device, e.g. 192.168.1.42
    "device_user": "comma",
    "device_port": 22,
    "ssh_key": "",                # path to private key; blank = ssh default / agent
    "ssh_command": "ssh",         # override for testing or a custom ssh binary
    "remote_root": "/data/media/0/realdata",
    "openpilot_dir": "/data/openpilot",
    # which files a sync pulls by default
    "sync_files": ["qlog", "rlog", "qcamera"],
    "auto_sync": False,
    "auto_sync_minutes": 10,
    # cap on copying from the device over Wi-Fi, MB/s (0 = no cap); its Wi-Fi firmware crashes under heavy load
    "sync_limit_mbps": 7,
    "skip_while_onroad": True,
    "speed_unit": "mph",
    # where drives are saved: <storage_dir>/<dongle id>/<route>/<segment>/...
    "storage_dir": "",
    "last_dongle_id": "",
    # CAN database used to decode raw CAN: "auto" (best match), "none", or a .dbc file name
    "dbc": "auto",
    "dbc_map": {},   # fingerprint -> {"pt": name, "radar": name, ...} as reported by the device's opendbc
    # after a download: parse logs + stitch every downloaded camera into one video per route
    "auto_process": True,
    "stitch_h264": False,           # stitch as H.264 (any browser) instead of copying HEVC
    # delete camera segments of finished drives once their stitched video is verified (logs kept)
    "prune_camera_segments": False,
    # how many drives are parsed / stitched at the same time (applied when opdash starts)
    "parse_workers": 2,
    "video_workers": 2,
    # H.264 encoder for re-encoding jobs: "auto" (GPU if one works, else CPU), "nvenc", "qsv", "amf", "cpu"
    "video_encoder": "auto",
    # comma devices reached over SSH on this network:
    # [{"id", "name", "host", "user", "port", "ssh_key", "dongle_id", "auto_sync"}]
    "devices": [],
    # comma account (cloud): token from jwt.comma.ai; download drives the devices uploaded
    "comma_token": "",
    "cloud_sync_files": ["qlog", "qcamera"],
    "cloud_auto_sync": False,
    "cloud_days": 30,
    "cloud_parallel": 6,
    # allow /api/device/exec (run shell commands on a device over ssh from this computer's browser)
    "device_shell": False,
    # your own DBC files (dbc/custom) per car: {"<fingerprint>": ["file.dbc", ...], "*": [all cars]}.
    # None = not set up yet: every custom file applies to every car (how opdash used to work)
    "custom_dbc_cars": None,         # files downloaded from comma at the same time
    "cloud_devices": [],         # dongle ids to sync from the cloud; empty = all on the account
    "device_names": {},          # dongle id -> name shown in the app (from the account or typed in)
}
SECRET_KEYS = {"comma_token"}

# file "kinds" -> filename patterns on the device (old .bz2 and new .zst logs)
FILE_KINDS = {
    "qlog": ["qlog.zst", "qlog.bz2", "qlog"],
    "rlog": ["rlog.zst", "rlog.bz2", "rlog"],
    "qcamera": ["qcamera.ts"],
    "fcamera": ["fcamera.hevc"],
    "ecamera": ["ecamera.hevc"],
    "dcamera": ["dcamera.hevc"],
}


def kind_of(filename: str) -> str | None:
    for kind, names in FILE_KINDS.items():
        if filename in names:
            return kind
    return None


class Config:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.schema_dir = data_dir / "schema"   # capnp schema copied from the device
        self.schema_dir.mkdir(parents=True, exist_ok=True)
        self.dbc_dir = data_dir / "dbc"           # opendbc files copied from the device
        self.dbc_custom = self.dbc_dir / "custom"   # your own .dbc files: always merged in
        self.dbc_custom.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "config.json"
        self._lock = threading.Lock()
        self.values = dict(DEFAULTS)
        if self.path.exists():
            try:
                self.values.update(json.loads(self.path.read_text()))
            except Exception:
                pass
        self._migrate_devices()

    def _migrate_devices(self):
        """opdash used to know one device (device_host/...). Turn it into the first device entry."""
        if self.values.get("devices") or not self.values.get("device_host"):
            return
        v = self.values
        self.update({"devices": [{
            "id": "d1", "name": "", "host": v["device_host"], "user": v.get("device_user") or "comma",
            "port": int(v.get("device_port") or 22), "ssh_key": v.get("ssh_key") or "",
            "dongle_id": v.get("last_dongle_id") or "", "auto_sync": bool(v.get("auto_sync")),
        }]})

    def __getitem__(self, k):
        return self.values[k]

    def get(self, k, default=None):
        return self.values.get(k, default)

    def update(self, new: dict):
        with self._lock:
            for k, v in new.items():
                if k in DEFAULTS:
                    self.values[k] = v
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.values, indent=2))
            os.replace(tmp, self.path)

    def public(self):
        out = {k: v for k, v in self.values.items() if k not in SECRET_KEYS}
        out["comma_token_set"] = bool(self.values.get("comma_token"))
        return out


    @property
    def storage(self) -> Path:
        p = self.values.get("storage_dir") or ""
        return Path(os.path.expanduser(p)) if p else self.data_dir / "drives"
