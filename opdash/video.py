"""Stitch a route's one-minute camera segments into a single MP4 with ffmpeg.

* fcamera / ecamera / dcamera.hevc are raw H.265 streams at 20 fps. Raw Annex-B
  streams can be joined byte-for-byte, so we pipe them into ffmpeg back to back and
  remux (no re-encode) or optionally transcode to H.264 for browsers without HEVC.
* qcamera.ts is low-res H.264 in MPEG-TS; ffmpeg's concat demuxer joins those.

A JSON sidecar maps each segment to its offset in the output, so the UI can keep
video and log time in sync even when some segments are missing.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from pathlib import Path


FPS = 20
SEG_SECONDS = 60.0
CAMERAS = {
    "qcamera": "Road (low-res)",
    "fcamera": "Road (full)",
    "ecamera": "Wide road",
    "dcamera": "Driver",
}


def ffmpeg_bin() -> str:
    b = shutil.which("ffmpeg")
    if not b:
        raise RuntimeError("ffmpeg not found. Install it and make sure it is on PATH.")
    return b


# ---------------------------------------------------------------- hardware H.264 encoding
# Only used when video is actually re-encoded (H.264 copies, clips with re-encode, multi-camera
# clips). Plain stitching copies the stream and never touches CPU or GPU encoders.
ENCODERS = {
    "nvenc": "h264_nvenc",   # NVIDIA (GeForce/RTX/Quadro)
    "qsv": "h264_qsv",       # Intel Quick Sync
    "amf": "h264_amf",       # AMD
    "cpu": "libx264",
}
ENCODER_LABELS = {"nvenc": "NVIDIA NVENC", "qsv": "Intel Quick Sync", "amf": "AMD AMF", "cpu": "CPU (libx264)"}
_encoder_cache: dict = {}
PREFERRED_ENCODER = "auto"      # set from the config by the server


def _encoder_works(name: str) -> bool:
    if name == "cpu":
        return True
    try:
        p = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                            "-i", "color=black:s=640x480:r=20:d=0.3", "-c:v", ENCODERS[name], "-f", "null", "-"],
                           capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
        return p.returncode == 0
    except Exception:
        return False


def detect_encoders(refresh: bool = False) -> list[str]:
    """Encoders that actually work on this machine (driver + GPU present), best first."""
    if refresh or "available" not in _encoder_cache:
        _encoder_cache["available"] = [n for n in ("nvenc", "qsv", "amf", "cpu") if _encoder_works(n)]
    return _encoder_cache["available"]


def pick_encoder() -> str:
    avail = detect_encoders()
    if PREFERRED_ENCODER in avail:
        return PREFERRED_ENCODER
    return avail[0] if avail else "cpu"


def h264_args(enc: str, crf: int) -> tuple[list, list]:
    """(input/decoder args, encoder args) for an H.264 encode at roughly libx264 `crf` quality."""
    if enc == "nvenc":
        return (["-hwaccel", "cuda"],
                ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", str(crf + 1), "-b:v", "0",
                 "-pix_fmt", "yuv420p"])
    if enc == "qsv":
        return ([], ["-c:v", "h264_qsv", "-global_quality", str(crf + 1), "-pix_fmt", "nv12"])
    if enc == "amf":
        return ([], ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", str(crf),
                     "-qp_p", str(crf + 2), "-pix_fmt", "yuv420p"])
    return ([], ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p"])


def run_encode(job, build, total_s: float, label: str, feed=None) -> str:
    """Run an ffmpeg encode with the best encoder; if a hardware encoder fails mid-way, redo it on
    the CPU. build(enc) -> argv. feed(proc) optionally writes stdin. Returns the encoder used."""
    tried = []
    for enc in dict.fromkeys([pick_encoder(), "cpu"]):
        tried.append(enc)
        cmd = build(enc)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        t = None
        if feed:
            t = threading.Thread(target=feed, args=(proc,), daemon=True)
            t.start()
        _watch_progress(proc, total_s, job, f"{label} [{ENCODER_LABELS[enc]}]")
        proc.wait()
        if t:
            t.join(timeout=5)
        if proc.returncode == 0:
            return enc
        err = proc.stderr.read().decode(errors="replace").strip()
        last = err.splitlines()[-1] if err else str(proc.returncode)
        if enc == "cpu":
            raise RuntimeError(f"ffmpeg failed: {last}")
        print(f"{ENCODERS[enc]} failed ({last}); retrying on the CPU")
    raise RuntimeError("ffmpeg failed")


def output_paths(vdir: Path, camera: str, h264: bool):
    d = vdir
    stem = f"{camera}{'_h264' if h264 else ''}"
    return d / f"{stem}.mp4", d / f"{stem}.json"


def existing_videos(vdir: Path) -> list[dict]:
    d = vdir
    out = []
    if d.exists():
        for j in sorted(d.glob("*.json")):
            mp4 = j.with_suffix(".mp4")
            if mp4.exists():
                try:
                    meta = json.loads(j.read_text())
                except Exception:
                    continue
                meta["file"] = mp4.name
                meta["size"] = mp4.stat().st_size
                out.append(meta)
    return out


def _probe_duration(path: Path) -> float | None:
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    p = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return None


def _has_audio(path: Path) -> bool:
    probe = shutil.which("ffprobe")
    if not probe:
        return False
    p = subprocess.run([probe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                        str(path)], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return bool(p.stdout.strip())


def _watch_progress(proc, total_s: float, job, label: str):
    """Read `-progress pipe:1` lines and report."""
    rx = re.compile(r"out_time_(?:us|ms)=(\d+)")
    for raw in proc.stdout:
        line = raw.decode(errors="replace").strip()
        m = rx.match(line)
        if m and total_s > 0 and job:
            sec = int(m.group(1)) / 1e6
            job.update(min(0.99, sec / total_s), f"{label}: {sec/60:.1f} / {total_s/60:.1f} min")


def stitch(job, seg_files: dict, vdir: Path, camera: str, h264: bool = False) -> dict:
    if camera not in CAMERAS:
        raise ValueError(f"unknown camera {camera}")
    segs = {n: f[camera] for n, f in seg_files.items() if camera in f}
    if not segs:
        raise RuntimeError(f"No {camera} files downloaded for this route. Sync them from the Device tab.")
    out, meta_path = output_paths(vdir, camera, h264)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.mp4")
    nums = sorted(segs)
    total_s = len(nums) * SEG_SECONDS
    ff = ffmpeg_bin()
    # openpilot records the microphone (when "Record and upload microphone audio" is on) into qcamera.ts
    # only, as AAC: keep it there; the other cameras have no audio
    audio = ["-map", "0:v:0", "-map", "0:a:0?", "-c:a", "copy"] if camera == "qcamera" else ["-an"]
    tail = [*audio, "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", "-loglevel", "error", "-y", str(tmp)]
    label = f"{CAMERAS[camera]}{' → H.264' if h264 else ''}"
    lst = out.parent / f"{camera}_list.txt"

    def feed(proc):
        try:
            for n in nums:
                with open(segs[n], "rb") as fh:
                    shutil.copyfileobj(fh, proc.stdin, 1 << 20)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    def build(enc):
        dec, venc = h264_args(enc, 22) if h264 else ([], ["-c:v", "copy"])
        if camera == "qcamera":
            # the microphone can start several seconds after the camera: look further into the
            # first segment so ffmpeg finds the audio format instead of giving up on the header
            probe = ["-probesize", "50M", "-analyzeduration", "120M"]
            return [ff, *dec, *probe, "-f", "concat", "-safe", "0", "-i", str(lst), *venc, *tail]
        tag = [] if h264 else ["-tag:v", "hvc1"]  # hvc1 tag lets Safari/Chrome play HEVC-in-MP4
        return [ff, *dec, "-fflags", "+genpts", "-f", "hevc", "-r", str(FPS), "-i", "pipe:0", *venc, *tag,
                "-r", str(FPS), *tail]

    if camera == "qcamera":
        lst.write_text("".join("file '" + str(segs[n]).replace("'", "'\\''") + "'\n" for n in nums))
    try:
        if h264:
            run_encode(job, build, total_s, label, None if camera == "qcamera" else feed)
        else:  # stream copy: no encoder involved
            proc = subprocess.Popen(build("cpu"), stdin=subprocess.DEVNULL if camera == "qcamera" else subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            t = None
            if camera != "qcamera":
                t = threading.Thread(target=feed, args=(proc,), daemon=True)
                t.start()
            _watch_progress(proc, total_s, job, label)
            proc.wait()
            if t:
                t.join(timeout=5)
            if proc.returncode != 0:
                err = proc.stderr.read().decode(errors="replace").strip()
                raise RuntimeError(f"ffmpeg failed: {err.splitlines()[-1] if err else proc.returncode}")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        lst.unlink(missing_ok=True)
    tmp.replace(out)

    dur = _probe_duration(out) or total_s
    mapping = []
    for i, n in enumerate(nums):
        start = i * SEG_SECONDS
        seg_dur = SEG_SECONDS if i < len(nums) - 1 else max(0.0, dur - start)
        mapping.append({"seg": n, "video_start": start, "route_start": n * SEG_SECONDS, "duration": seg_dur})
    meta = {"camera": camera, "label": CAMERAS[camera], "h264": h264 or camera == "qcamera",
            "codec": "h264" if (h264 or camera == "qcamera") else "hevc",
            "duration": dur, "segments": mapping, "fps": FPS, "audio": _has_audio(out)}
    meta_path.write_text(json.dumps(meta))
    meta["file"] = out.name
    return meta


def clip(job, vdir: Path, out_dir: Path, file: str, start: float, end: float, reencode: bool) -> Path:
    src = vdir / file
    if not src.exists():
        raise RuntimeError("Build the stitched video first.")
    start, end = max(0.0, float(start)), float(end)
    if end <= start:
        raise ValueError("Clip end must be after start.")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{Path(file).stem}_{int(start)}-{int(end)}{'_h264' if reencode else ''}.mp4"
    def build(enc):
        dec, venc = h264_args(enc, 20) if reencode else ([], ["-c:v", "copy"])
        return [ffmpeg_bin(), *dec, "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{end-start:.3f}", *venc,
                "-an", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", "-loglevel", "error", "-y", str(out)]

    run_encode(job, build, end - start, "Exporting clip")
    return out


def clip_multi(job, vdir: Path, out_dir: Path, parts: list[dict]) -> Path:
    """Export several cameras' clips side by side (2 = row, 3 = row, 4 = 2x2), re-encoded to H.264."""
    if not 2 <= len(parts) <= 4:
        raise ValueError("Pick 2-4 cameras for a multi-camera clip.")
    inputs, durs, stems = [], [], []
    for p in parts:
        name = str(p["file"])
        if "/" in name or "\\" in name or name.startswith("."):
            raise ValueError("bad file")
        src = vdir / name
        if not src.exists():
            raise RuntimeError(f"{name} hasn't been built.")
        a, b = max(0.0, float(p["start"])), float(p["end"])
        if b <= a:
            raise ValueError("Clip end must be after start.")
        inputs += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(src)]
        durs.append(b - a)
        stems.append(Path(name).stem.replace("_h264", ""))
    n = len(parts)
    W, H = 862, 540   # each tile; comma cameras are ~1.6:1
    chains = [f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS}[v{i}]"
              for i in range(n)]
    ins = "".join(f"[v{i}]" for i in range(n))
    if n == 4:
        chains.append(f"{ins}xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0:fill=black[out]")
    else:
        chains.append(f"{ins}hstack=inputs={n}[out]")
    out_dir.mkdir(parents=True, exist_ok=True)
    first = parts[0]
    out = out_dir / f"multi_{'+'.join(stems)}_{int(float(first['start']))}-{int(float(first['end']))}.mp4"
    def build(enc):
        dec, venc = h264_args(enc, 21)
        ins_args = []
        for k in range(0, len(inputs), 6):   # hardware decode flag goes before each -i
            ins_args += [*dec, *inputs[k:k + 6]]
        return [ffmpeg_bin(), *ins_args, "-filter_complex", ";".join(chains), "-map", "[out]", *venc, "-an",
                "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", "-loglevel", "error", "-y", str(out)]

    try:
        run_encode(job, build, max(durs), f"Exporting {n}-camera clip")
    except Exception:
        out.unlink(missing_ok=True)
        raise
    return out


def video_meta(vdir: Path, camera: str) -> list[dict]:
    """Existing stitched videos for a camera (HEVC copy and/or H.264)."""
    return [m for m in existing_videos(vdir) if m.get("camera") == camera]


def covers(meta: dict, segs: set[int]) -> bool:
    have = {s["seg"] for s in meta.get("segments", [])}
    return segs <= have


def verified(vdir: Path, meta: dict) -> bool:
    """The stitched file exists and is about as long as its segments say."""
    f = vdir / meta["file"]
    if not f.exists() or f.stat().st_size < 1000:
        return False
    dur = _probe_duration(f)
    expected = sum(s["duration"] for s in meta["segments"])
    return dur is None or dur >= expected - SEG_SECONDS * 0.5


def transcode_h264(job, vdir: Path, camera: str) -> dict:
    """Make an H.264 copy from the stitched HEVC video (used when the segments were deleted)."""
    src = next((m for m in video_meta(vdir, camera) if m["codec"] == "hevc"), None)
    if not src:
        raise RuntimeError("No stitched HEVC video to convert.")
    out, meta_path = output_paths(vdir, camera, True)
    tmp = out.with_suffix(".tmp.mp4")
    def build(enc):
        dec, venc = h264_args(enc, 22)
        return [ffmpeg_bin(), *dec, "-i", str(vdir / src["file"]), *venc, "-an", "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", "-loglevel", "error", "-y", str(tmp)]

    try:
        run_encode(job, build, src["duration"], f"{CAMERAS[camera]} → H.264")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(out)
    meta = dict(src, h264=True, codec="h264")
    meta.pop("file", None)
    meta.pop("size", None)
    meta_path.write_text(json.dumps(meta))
    meta["file"] = out.name
    return meta
