"""Рендер проекта OpenMotion (HyperFrames) кусками на Modal CPU, склейка на VPS.
Запуск с VPS (профиль передавать через MODAL_PROFILE=acc1|acc2 на один процесс):
  # Полный прогон (по умолчанию чанки 15 с для быстрой параллельной волны)
  MODAL_PROFILE=acc1 /root/work/upscale/venv/bin/modal run /opt/openmotion-tools/modal/om_modal_render.py \
    --project /root/om-work/Z0712/proj --out /root/om-work/Z0712/out/z0712_final.mp4 --loudnorm --run z0712_v1

  # Инкрементальный перерендер только затронутых сцен/секунд
  MODAL_PROFILE=acc1 /root/work/upscale/venv/bin/modal run /opt/openmotion-tools/modal/om_modal_render.py \
    --project /root/om-work/Z0712/proj --out /root/om-work/Z0712/out/z0712_final.mp4 \
    --reuse-run z0712_v1 --only-range 98:165 --loudnorm --run z0712_v2
"""
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import modal

app = modal.App("openmotion-render")
vol = modal.Volume.from_name("openmotion-render", create_if_missing=True)

CHROME_DEPS = [
    "libnss3", "libdbus-1-3", "libatk1.0-0", "libgbm-dev", "libasound2",
    "libxrandr2", "libxkbcommon-dev", "libxfixes3", "libxcomposite1",
    "libxdamage1", "libatk-bridge2.0-0", "libpango-1.0-0", "libcairo2", "libcups2",
]
FONTS = [
    "fontconfig", "fonts-dejavu-core", "fonts-liberation", "fonts-freefont-ttf",
    "fonts-noto-color-emoji", "fonts-noto-mono", "fonts-urw-base35",
    "fonts-droid-fallback", "fonts-wqy-zenhei", "fonts-ipafont-gothic",
    "fonts-opensymbol", "fonts-unifont",
]

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("curl", "ca-certificates", "gnupg", "ffmpeg", "chromium", *CHROME_DEPS, *FONTS)
    .run_commands("curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y nodejs")
    .run_commands("npm i -g --no-audit --no-fund hyperframes@0.9.7")
)


def compute_bounds(duration: float, fps: int, chunk_sec: float) -> tuple[int, int, list[float]]:
    """Compute exact frame-aligned chunk boundaries across [0, duration]."""
    nfr = int(round(duration * fps))
    n = max(1, int(-(-duration // chunk_sec)))
    bounds = [round(nfr * k / n) / fps for k in range(n + 1)]
    return nfr, n, bounds


def select_target_chunks(bounds: list[float], only_chunks: str = "", only_range: str = "", pad: float = 0.5) -> list[int]:
    """Select 0-based chunk indices from comma-separated chunk IDs and/or t0:t1 second ranges."""
    n = len(bounds) - 1
    if not only_chunks.strip() and not only_range.strip():
        return list(range(n))

    selected: set[int] = set()
    if only_chunks.strip():
        for raw in only_chunks.split(","):
            tok = raw.strip()
            if not tok:
                continue
            idx = int(tok)
            if idx < 0 or idx >= n:
                raise ValueError(f"Chunk index {idx} out of bounds 0..{n - 1}")
            selected.add(idx)

    if only_range.strip():
        for raw in only_range.split(","):
            tok = raw.strip()
            if not tok:
                continue
            parts = tok.split(":")
            if len(parts) != 2:
                raise ValueError(f"Invalid --only-range token '{tok}', expected start:end (seconds)")
            t0, t1 = float(parts[0]), float(parts[1])
            if t1 < t0:
                t0, t1 = t1, t0
            lo, hi = t0 - pad, t1 + pad
            for idx in range(n):
                c0, c1 = bounds[idx], bounds[idx + 1]
                if c1 > lo and c0 < hi:
                    selected.add(idx)

    return sorted(selected)


def resolve_reuse_chunks(reuse_dir: str, n: int, bounds: list[float], target_indices: set[int]) -> dict[int, str]:
    """Verify chunk grid compatibility against an existing run dir and map reusable chunk paths."""
    if not os.path.isdir(reuse_dir):
        raise FileNotFoundError(f"--reuse-run directory not found: {reuse_dir}")

    bounds_file = os.path.join(reuse_dir, "bounds.json")
    if os.path.isfile(bounds_file):
        prev = json.load(open(bounds_file, encoding="utf-8"))
        prev_bounds = prev.get("bounds") or []
        if len(prev_bounds) - 1 != n:
            raise ValueError(
                f"Grid mismatch: reuse-run has {len(prev_bounds) - 1} chunks "
                f"(chunk_sec={prev.get('chunk_sec')}), current grid has {n} chunks. "
                f"Pass --chunk-sec {prev.get('chunk_sec')} to match."
            )
        for i, (b0, b1) in enumerate(zip(prev_bounds, bounds)):
            if abs(b0 - b1) > 1e-3:
                raise ValueError(f"Boundary mismatch at {i}: prev={b0} vs curr={b1}")
    else:
        existing = sorted(f for f in os.listdir(reuse_dir) if re.match(r"^chunk_\d+\.mp4$", f))
        if len(existing) != n:
            raise ValueError(
                f"Grid mismatch: reuse-run without bounds.json has {len(existing)} chunk_*.mp4 files, "
                f"current grid has {n} chunks. Pass matching --chunk-sec."
            )

    reusable: dict[int, str] = {}
    for idx in range(n):
        if idx in target_indices:
            continue
        p = os.path.join(reuse_dir, f"chunk_{idx:02d}.mp4")
        if not os.path.isfile(p) or os.path.getsize(p) < 1024:
            raise FileNotFoundError(f"Missing or empty reusable chunk: {p}")
        reusable[idx] = p
    return reusable


@app.function(image=image, cpu=4.0, memory=8192, volumes={"/data": vol}, timeout=1200, retries=1)
def render_chunk(bundle_rel: str, start: float, end: float, idx: int, workers: str = "4") -> dict:
    t0 = time.time()
    W = f"/tmp/om_{idx}"
    os.makedirs(W, exist_ok=True)
    subprocess.run(["tar", "-xzf", f"/data/{bundle_rel}", "-C", W], check=True)
    proj = os.path.join(W, "proj")
    ix = os.path.join(proj, "index.html")
    h = open(ix, encoding="utf-8").read()

    def _keep(m):
        st = re.search(r'data-start="([0-9.]+)"', m.group(0))
        du = re.search(r'data-duration="([0-9.]+)"', m.group(0))
        if not st or not du:
            return m.group(0)
        a0 = float(st.group(1))
        a1 = a0 + float(du.group(1))
        return m.group(0) if (a1 > start - 1.0 and a0 < end + 1.0) else ""

    h2 = re.sub(r"<video\b[^>]*>\s*</video>\n?", _keep, h)
    open(ix, "w", encoding="utf-8").write(h2)

    out_path = os.path.join(W, f"chunk_{idx:02d}.mp4")
    env = dict(
        os.environ,
        HYPERFRAMES_BROWSER_PATH="/usr/bin/chromium",
        HYPERFRAMES_FFMPEG_PATH="/usr/bin/ffmpeg",
        HYPERFRAMES_FFPROBE_PATH="/usr/bin/ffprobe",
        PRODUCER_EXPERIMENTAL_FAST_CAPTURE="false",
        OPENMOTION_TELEMETRY="0",
        DO_NOT_TRACK="1",
    )
    subprocess.run(
        [
            "hyperframes", "render", proj,
            "--start", f"{start:.6f}",
            "--end", f"{end:.6f}",
            "-w", workers,
            "--no-browser-gpu",
            "--experimental-fast-capture=false",
            "-o", out_path,
            "--quiet",
        ],
        env=env,
        check=True,
    )
    data = open(out_path, "rb").read()
    return {"idx": idx, "sec": round(time.time() - t0, 1), "size_mb": round(len(data) / 1e6, 2), "data": data}


@app.local_entrypoint()
def main(
    project: str,
    out: str,
    chunk_sec: float = 15.0,
    fps: int = 30,
    workers: str = "4",
    loudnorm: bool = False,
    run: str = "",
    reuse_run: str = "",
    only_chunks: str = "",
    only_range: str = "",
):
    t0 = time.time()
    if (only_chunks.strip() or only_range.strip()) and not reuse_run.strip():
        raise ValueError("--only-chunks / --only-range require --reuse-run <prev_run>")

    run_id = run or time.strftime("om%m%d%H%M%S")
    base_work = "/root/work/modal-render"
    W = f"{base_work}/{run_id}"
    os.makedirs(W, exist_ok=True)

    html = open(os.path.join(project, "index.html"), encoding="utf-8").read()
    D = float(re.search(r'data-duration="([0-9.]+)"', html).group(1))
    nfr, n, bounds = compute_bounds(D, fps, chunk_sec)

    target_list = select_target_chunks(bounds, only_chunks=only_chunks, only_range=only_range)
    target_set = set(target_list)

    reusable: dict[int, str] = {}
    if reuse_run.strip():
        reuse_dir = reuse_run if os.path.isabs(reuse_run) else os.path.join(base_work, reuse_run)
        reusable = resolve_reuse_chunks(reuse_dir, n, bounds, target_set)

    json.dump(
        {"D": D, "fps": fps, "chunk_sec": chunk_sec, "n": n, "bounds": bounds},
        open(f"{W}/bounds.json", "w", encoding="utf-8"),
        indent=2,
    )
    print(
        f"run {run_id}: {D:.3f} s, {nfr} frames, {n} chunks "
        f"(render={len(target_list)}, reuse={len(reusable)})",
        flush=True,
    )

    files = [None] * n
    for idx, src in reusable.items():
        dst = f"{W}/chunk_{idx:02d}.mp4"
        if os.path.abspath(src) != os.path.abspath(dst):
            if os.path.exists(dst):
                os.unlink(dst)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)
        files[idx] = dst

    if target_list:
        bundle = f"{W}/bundle_{run_id}.tar.gz"
        with tarfile.open(bundle, "w:gz") as t:
            t.add(
                project,
                arcname="proj",
                filter=lambda ti: None if "/.hyperframes" in ti.name or ti.name.endswith(".hyperframes") else ti,
            )
        print(f"bundle: {round(os.path.getsize(bundle)/1e6, 1)} MB", flush=True)

        remote_bundle = f"bundles/bundle_{run_id}.tar.gz"
        with vol.batch_upload(force=True) as batch:
            batch.put_file(bundle, remote_bundle)

        jobs = [(remote_bundle, bounds[idx], bounds[idx + 1], idx, workers) for idx in target_list]
        for res in render_chunk.starmap(jobs):
            idx = res["idx"]
            fn = f"{W}/chunk_{idx:02d}.mp4"
            open(fn, "wb").write(res["data"])
            files[idx] = fn
            print(f"chunk {idx:02d} done in {res['sec']}s ({res['size_mb']} MB)", flush=True)

    open(f"{W}/list.txt", "w").write("".join(f"file \x27{f}\x27\n" for f in files))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", f"{W}/list.txt", "-map", "0:v", "-c", "copy", f"{W}/video.mp4"],
        check=True,
    )
    ins, fl = [], []
    for k, f in enumerate(files):
        ins += ["-i", f]
        L = bounds[k + 1] - bounds[k]
        fl.append(f"[{k}:a]aresample=48000,apad,atrim=0:{L:.6f},asetpts=N/SR/TB[a{k}]")
    fl.append("".join(f"[a{k}]" for k in range(n)) + f"concat=n={n}:v=0:a=1" + (",loudnorm=I=-14:TP=-1:LRA=11" if loudnorm else "") + "[a]")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fl), "-map", "[a]", "-c:a", "aac", "-b:a", "192k", f"{W}/audio.m4a"],
        check=True,
    )
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", f"{W}/video.mp4", "-i", f"{W}/audio.m4a", "-map", "0:v", "-map", "1:a", "-c", "copy", "-movflags", "+faststart", out],
        check=True,
    )
    df = shutil.disk_usage("/")
    free_gb = round(df.free / (1024 ** 3), 1)
    print(f"READY {out} in {round(time.time() - t0, 1)}s (VPS free: {free_gb} GB)", flush=True)
