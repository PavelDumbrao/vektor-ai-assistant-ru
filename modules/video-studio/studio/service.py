#!/usr/bin/env python3
"""Studio service (root): queue of jobs, one sandboxed agent at a time, HTTP API for Hermes profiles.

POST /v1/runs {task, files}      -> {run_id}         (profile auth: X-Vektor-Profile + X-Vektor-Claude-Token)
GET  /v1/runs/<id>               -> state, phase, notes, preview (questions), files
POST /v1/runs/<id>/answer {text} -> client's reply to a preview, delivered into the running session
Run dir /var/lib/vclaude/runs/<id>: TASK.md, in/, work/, out/, state.json, log.jsonl, result.json.
Outputs are copied to /home/<profile>/.hermes/video_editor/claude_runs/<id>/ and the run dir is wiped.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import pwd
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LISTEN = ("127.0.0.1", int(os.getenv("STUDIO_PORT", "8783")))
STUDIO_SRC = Path(os.getenv("STUDIO_SRC", "/opt/vektor-dev/studio"))
CLIENTS = Path("/opt/vclaude/private/clients.json")
STATE = Path("/opt/vclaude/state")
RUNS = Path("/var/lib/vclaude/runs")
AGENT = "vclaude"
PROXY_TOKEN = Path("/var/lib/vclaude/.proxy-token")
RUNTIME_SEC = int(os.getenv("STUDIO_RUNTIME_SEC", "5400"))
BUDGET_USD = os.getenv("STUDIO_MAX_BUDGET_USD", "6")
PREVIEW_WAIT = os.getenv("STUDIO_PREVIEW_WAIT_SEC", "900")
MAX_FILES, MAX_BYTES, MAX_QUEUE = 8, 4 * 1024 ** 3, 5
OUT_EXT = {".mp4", ".mov", ".webm", ".jpg", ".jpeg", ".png", ".md", ".txt", ".srt", ".json", ".mp3", ".wav"}
RO_BINDS = ["/opt/vclaude/agent/skills:/var/lib/vclaude/.claude/skills", "/opt/video-skills", "/opt/vclaude/sdk-venv", "/opt/vclaude/cache", "/opt/vektor/video-vision",
            "/opt/vektor/python", "/opt/whisper.cpp", "/opt/remotion-runtime-4.0.537",
            "/opt/remotion-runtime-4.0.537:/opt/remotion-runtime", str(STUDIO_SRC),
            "/opt/vektor/video-editor/motion", "/opt/vektor/video-editor/hyperframes-home/.cache/hyperframes/chrome",
            "/opt/vektor/video-editor/runtime.lock"]
ENV = {
    "HOME": "/var/lib/vclaude", "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONPATH": str(STUDIO_SRC),
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8782", "ANTHROPIC_MODEL": "claude-opus-5-5",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5", "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-opus-5-5",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-opus-5-5", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_TELEMETRY": "1", "DISABLE_AUTOUPDATER": "1", "DISABLE_ERROR_REPORTING": "1",
    "HYPERFRAMES_SKIP_SKILLS": "1", "WHISPER_LANG": "ru", "STUDIO_MAX_BUDGET_USD": BUDGET_USD,
    "STUDIO_PREVIEW_WAIT_SEC": PREVIEW_WAIT,
}

log = logging.getLogger("studio")
jobs: "queue.Queue[str]" = queue.Queue()
lock = threading.Lock()


# ---- state files -------------------------------------------------------------------------------
def _sp(run_id: str) -> Path:
    return STATE / f"{run_id}.json"


def _load(run_id: str) -> dict:
    try:
        return json.loads(_sp(run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(run_id: str, data: dict) -> None:
    tmp = _sp(run_id).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _sp(run_id))


def _auth(headers) -> str | None:
    profile = (headers.get("X-Vektor-Profile") or "").strip().lower()
    token = (headers.get("X-Vektor-Claude-Token") or "").strip()
    if not profile or not token:
        return None
    try:
        clients = json.loads(CLIENTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    want = clients.get(profile)
    return profile if want and hmac.compare_digest(want, hashlib.sha256(token.encode()).hexdigest()) else None


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    for dirpath, _, filenames in os.walk(path):
        os.chown(dirpath, uid, gid)
        for name in filenames:
            os.chown(os.path.join(dirpath, name), uid, gid, follow_symlinks=False)


# ---- job dir ----------------------------------------------------------------------------------
def _validate_files(profile: str, files: list) -> list[Path]:
    pw = pwd.getpwnam(profile)
    home = Path(pw.pw_dir).resolve()
    out, total = [], 0
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError(f"files: 1..{MAX_FILES} paths required")
    for raw in files:
        real = Path(str(raw)).resolve()
        if not str(real).startswith(str(home) + "/") or not real.is_file():
            raise ValueError(f"not a file in your home: {raw}")
        st = real.stat()
        if st.st_uid != pw.pw_uid:
            raise ValueError(f"not owned by {profile}: {raw}")
        total += st.st_size
        out.append(real)
    if total > MAX_BYTES:
        raise ValueError("files too large")
    return out


def create_run(profile: str, task: str, files: list) -> dict:
    task = (task or "").strip()
    if not 10 <= len(task) <= 8000:
        raise ValueError("task: 10..8000 chars")
    paths = _validate_files(profile, files)
    with lock:
        active = [p.stem for p in STATE.glob("*.json") if _load(p.stem).get("state") in ("queued", "running")]
        if any(_load(r).get("profile") == profile for r in active):
            raise ValueError("you already have a run in progress")
        if len(active) >= MAX_QUEUE:
            raise ValueError("queue is full, try later")
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        rundir = RUNS / run_id
        for d in ("in", "work", "out"):
            (rundir / d).mkdir(parents=True)
        names = []
        for i, src in enumerate(paths, 1):
            name = f"source_{i:02d}{src.suffix.lower()}" if len(paths) > 1 else f"source{src.suffix.lower()}"
            shutil.copyfile(src, rundir / "in" / name)
            names.append(name)
        (rundir / "TASK.md").write_text(
            f"Клиент: {profile}.\nИсходники: " + ", ".join(f"in/{n}" for n in names) + "\n\n" + task + "\n", encoding="utf-8")
        agent = pwd.getpwnam(AGENT)
        _chown_tree(rundir, agent.pw_uid, agent.pw_gid)
        os.chmod(rundir, 0o700)
        _save(run_id, {"run_id": run_id, "profile": profile, "state": "queued", "created": time.time(),
                       "inputs": names, "task": task[:500]})
        jobs.put(run_id)
        return {"ok": True, "run_id": run_id, "queue_position": len(active) + 1}


# ---- running ----------------------------------------------------------------------------------
def _sandbox(run_id: str, rundir: Path, args: list[str], seconds: int) -> tuple[int, str]:
    env = dict(ENV, ANTHROPIC_API_KEY=PROXY_TOKEN.read_text(encoding="utf-8").strip())
    cmd = ["systemd-run", f"--unit=vclaude-run-{run_id}", "--wait", "--collect", "--quiet",
           f"--uid={AGENT}", f"--gid={AGENT}", f"--working-directory={rundir}",
           "-p", f"RuntimeMaxSec={seconds}", "-p", "CPUQuota=500%", "-p", "MemoryMax=12G", "-p", "Nice=10",
           "-p", "ProtectHome=tmpfs", "-p", "PrivateTmp=yes", "-p", "NoNewPrivileges=yes", "-p", "ProtectSystem=full",
           "-p", "TemporaryFileSystem=/opt", "-p", "BindReadOnlyPaths=" + " ".join(RO_BINDS),
           "-p", "InaccessiblePaths=-/srv -/var/www"]
    for k, v in env.items():
        cmd += ["-E", f"{k}={v}"]
    cmd += ["/opt/vclaude/sdk-venv/bin/python", "-m", "studio.runner", str(rundir), *args]  # no -I: it ignores PYTHONPATH
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds + 300, stdin=subprocess.DEVNULL)
        return proc.returncode, (proc.stderr or "")[-1500:]
    except subprocess.TimeoutExpired:
        subprocess.run(["systemctl", "stop", f"vclaude-run-{run_id}"], capture_output=True)
        return -1, "service timeout"


def _notes(rundir: Path) -> list[str]:
    try:
        lines = (rundir / "log.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("text"):
            out.append(ev["text"][:300])
    return out[-5:]


def _preview(rundir: Path) -> dict | None:
    try:
        return json.loads((rundir / "out" / "preview.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _run(run_id: str) -> None:
    st = _load(run_id)
    profile = st["profile"]
    rundir = RUNS / run_id
    st.update(state="running", started=time.time())
    _save(run_id, st)
    rc, err = _sandbox(run_id, rundir, [], RUNTIME_SEC)
    try:
        result = json.loads((rundir / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = {}
    try:
        jstate = json.loads((rundir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        jstate = {}
    pw = pwd.getpwnam(profile)
    dest = Path(pw.pw_dir) / ".hermes" / "video_editor" / "claude_runs" / run_id
    copied: list[str] = []
    outdir = rundir / "out"
    if outdir.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        for f in sorted(outdir.rglob("*")):
            if f.is_file() and not f.is_symlink() and f.suffix.lower() in OUT_EXT and len(copied) < 20:
                target = dest / f.name
                shutil.copyfile(f, target)
                os.chmod(target, 0o600)
                copied.append(str(target))
        for d in (dest.parent.parent, dest.parent, dest):
            if d.exists():
                os.chown(d, pw.pw_uid, pw.pw_gid)
                os.chmod(d, 0o700)
        _chown_tree(dest, pw.pw_uid, pw.pw_gid)
    logs = STATE / "logs"
    logs.mkdir(exist_ok=True)
    for name in ("log.jsonl", "stderr.log", "state.json", "result.json"):
        if (rundir / name).exists():
            shutil.copyfile(rundir / name, logs / f"{run_id}.{name}")
    shutil.rmtree(rundir, ignore_errors=True)  # next client never sees this one's media
    delivered = any(e.get("kind") == "deliver" for e in jstate.get("events", []))
    has_video = any(c.endswith("final.mp4") for c in copied)
    state = "done" if delivered and has_video else "failed"
    st.update(state=state, finished=time.time(), rc=rc, files=copied, notes=_notes(rundir) if rundir.exists() else st.get("notes", []),
              result=(result.get("final_text") or "")[:3000], cost_usd=result.get("cost_usd"), turns=result.get("turns"),
              session_id=result.get("session_id"), events=[e.get("kind") for e in jstate.get("events", [])][-30:],
              error=None if state == "done" else (err or "агент завершился без deliver")[-500:])
    _save(run_id, st)
    log.info("run %s %s rc=%s cost=%s files=%d", run_id, state, rc, st.get("cost_usd"), len(copied))


def worker() -> None:
    while True:
        run_id = jobs.get()
        try:
            _run(run_id)
        except Exception as exc:
            log.exception("run %s crashed", run_id)
            st = _load(run_id)
            st.update(state="failed", error=str(exc)[:500])
            _save(run_id, st)
            shutil.rmtree(RUNS / run_id, ignore_errors=True)


def get_run(profile: str, run_id: str) -> dict:
    if not re.fullmatch(r"[\w\-]{8,40}", run_id):
        raise ValueError("bad run id")
    st = _load(run_id)
    if not st or st.get("profile") != profile:
        raise ValueError("run not found")
    rundir = RUNS / run_id
    if st.get("state") == "running":
        st["notes"] = _notes(rundir)
        st["elapsed_sec"] = int(time.time() - st.get("started", time.time()))
        pv = _preview(rundir)
        if pv and not (rundir / "work" / f"answer_{pv.get('n', 1)}.txt").exists():
            st["preview"] = {"note": pv.get("note"), "questions": pv.get("questions"), "n": pv.get("n", 1),
                             "file": _export_preview(profile, run_id, rundir, pv.get("n", 1))}
            st["phase"] = "ждёт ответа клиента"
    return {"ok": True, **{k: v for k, v in st.items() if k != "profile"}}


def _export_preview(profile: str, run_id: str, rundir: Path, n: int) -> str:
    """The sandbox run dir is unreadable for the profile; copy the draft into its home so Hermes can send it."""
    src = rundir / "out" / "preview.mp4"
    pw = pwd.getpwnam(profile)
    dest = Path(pw.pw_dir) / ".hermes" / "video_editor" / "claude_runs" / run_id
    dst = dest / f"preview_{n}.mp4"
    if src.is_file() and (not dst.is_file() or dst.stat().st_mtime < src.stat().st_mtime):
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        for d in (dest.parent.parent, dest.parent, dest):
            os.chown(d, pw.pw_uid, pw.pw_gid)
            os.chmod(d, 0o700)
        os.chown(dst, pw.pw_uid, pw.pw_gid)
        os.chmod(dst, 0o600)
    return str(dst)


def answer_run(profile: str, run_id: str, text: str) -> dict:
    st = _load(run_id)
    if not st or st.get("profile") != profile:
        raise ValueError("run not found")
    if st.get("state") != "running":
        raise ValueError("run is not waiting")
    rundir = RUNS / run_id
    pv = _preview(rundir)
    if not pv:
        raise ValueError("no preview to answer")
    text = (text or "").strip()[:4000]
    if not text:
        raise ValueError("empty answer")
    path = rundir / "work" / f"answer_{pv.get('n', 1)}.txt"
    path.write_text(text + "\n", encoding="utf-8")
    agent = pwd.getpwnam(AGENT)
    os.chown(path, agent.pw_uid, agent.pw_gid)
    return {"ok": True, "delivered": True}


# ---- http -------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        pass

    def _send(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            return self._send(200, {"ok": True})
        profile = _auth(self.headers)
        if not profile:
            return self._send(401, {"ok": False, "error": "unauthorized"})
        if self.path == "/v1/health":
            return self._send(200, {"ok": True})
        m = re.fullmatch(r"/v1/runs/([\w\-]+)", self.path)
        if not m:
            return self._send(404, {"ok": False, "error": "not found"})
        try:
            self._send(200, get_run(profile, m.group(1)))
        except ValueError as exc:
            self._send(404, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        profile = _auth(self.headers)
        if not profile:
            return self._send(401, {"ok": False, "error": "unauthorized"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)) or b"{}")
            if self.path == "/v1/runs":
                return self._send(200, create_run(profile, body.get("task", ""), body.get("files", [])))
            m = re.fullmatch(r"/v1/runs/([\w\-]+)/answer", self.path)
            if m:
                return self._send(200, answer_run(profile, m.group(1), str(body.get("text", ""))))
            self._send(404, {"ok": False, "error": "not found"})
        except (ValueError, KeyError) as exc:
            self._send(400, {"ok": False, "error": str(exc)})


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")
    STATE.mkdir(parents=True, exist_ok=True)
    RUNS.mkdir(parents=True, exist_ok=True)
    for p in STATE.glob("*.json"):  # runs interrupted by a restart are failed, not resumed
        st = _load(p.stem)
        if st.get("state") in ("queued", "running"):
            st.update(state="failed", error="studio restarted")
            _save(p.stem, st)
            shutil.rmtree(RUNS / p.stem, ignore_errors=True)
    threading.Thread(target=worker, daemon=True).start()
    srv = ThreadingHTTPServer(LISTEN, Handler)
    srv.daemon_threads = True
    log.info("studio listening on %s:%s", *LISTEN)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
