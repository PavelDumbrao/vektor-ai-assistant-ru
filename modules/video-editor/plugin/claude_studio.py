"""Claude studio: hand a whole edit to the sandboxed Claude Code video agent (vclaude broker on 127.0.0.1:8783).

The agent works like Claude on Pavel's Mac (skills, Remotion, HyperFrames, ffmpeg, 0.5 s storyboard review),
but in a sandbox without client homes or API keys. One run per profile at a time; results land in
~/.hermes/video_editor/claude_runs/<run_id>/.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import logging
import stat
import threading
import time
from typing import Any
import urllib.error
import urllib.request

BROKER_URL = os.getenv("HERMES_VIDEO_CLAUDE_BROKER", "http://127.0.0.1:8783").rstrip("/")
POLL_SEC = 30
logger = logging.getLogger(__name__)
_ctx: Any = None
_watching: set[str] = set()
_watch_lock = threading.Lock()

CLAUDE_SCHEMA = {
    "name": "video_editor_claude",
    "description": (
        "Full edit by Claude (Opus 5.5) like a human editor: cuts, hook, animated Russian captions, custom "
        "Remotion/HyperFrames motion, sound to -14 LUFS, self-review frame by frame. Use when the user wants the "
        "best quality or something the step-by-step pipeline cannot do. Runs in the background for 15-45 minutes: "
        "after starting, tell the user the editor is working in the background and keep talking with them about "
        "anything else. Do not wait. You will get an automatic message in this chat when the video is ready."),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string", "minLength": 10, "maxLength": 8000,
                     "description": "What to make, in the user's words: format, length, style, what to cut or add."},
            "files": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"},
                      "description": "Absolute paths of the user's source videos/images/audio in this profile's home."},
        },
        "required": ["task", "files"],
    },
}

CLAUDE_STATUS_SCHEMA = {
    "name": "video_editor_claude_status",
    "description": (
        "What the background Claude editor is doing right now (notes = its latest steps, elapsed_sec) or the "
        "result. Use wait_seconds=0 when the user asks how it is going and retell the notes in plain words. When "
        "state is done, send the .mp4 from files[] as a video and retell result briefly."),
    "parameters": {
        "type": "object",
        "properties": {
            "run_id": {"type": "string"},
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 600, "default": 0},
        },
        "required": ["run_id"],
    },
}


CLAUDE_ANSWER_SCHEMA = {
    "name": "video_editor_claude_answer",
    "description": ("Pass the user's reply to the editor's preview questions into the running edit (run_id from "
                    "video_editor_claude). Use it right after the user answers a '[Уведомление видеомонтажёра] черновик' message."),
    "parameters": {"type": "object", "properties": {"run_id": {"type": "string"}, "text": {"type": "string", "maxLength": 4000}},
                   "required": ["run_id", "text"]},
}


class ClaudeStudioError(RuntimeError):
    pass


def _hermes_home() -> Path:
    raw = os.getenv("HERMES_HOME")
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".hermes").resolve()


def _profile() -> str:
    return pwd.getpwuid(os.geteuid()).pw_name.lower()


def _token() -> str:
    path = _hermes_home() / "video_editor" / "claude_token"
    try:
        info = path.lstat()
    except OSError:
        return ""
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or (info.st_mode & 0o077) or info.st_size > 512:
        return ""
    value = path.read_text(encoding="utf-8").strip()
    return value if 32 <= len(value) <= 256 and not any(ch.isspace() for ch in value) else ""


def _call(method: str, path: str, body: dict | None = None, timeout: int = 60) -> dict[str, Any]:
    token = _token()
    if not token:
        raise ClaudeStudioError("claude_studio_not_enabled")
    req = urllib.request.Request(
        BROKER_URL + path, method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Content-Type": "application/json", "X-Vektor-Profile": _profile(), "X-Vektor-Claude-Token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8"))
        except ValueError:
            data = {}
        raise ClaudeStudioError(str(data.get("error") or f"claude_studio_http_{exc.code}")) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ClaudeStudioError("claude_studio_unavailable") from exc


def available() -> bool:
    if not _token():
        return False
    try:
        return bool(_call("GET", "/v1/health", timeout=3).get("ok"))
    except ClaudeStudioError:
        return False


def start(args: dict[str, Any]) -> dict[str, Any]:
    task = str(args.get("task") or "").strip()
    files = [str(Path(str(f)).expanduser()) for f in (args.get("files") or [])]
    if len(task) < 10 or not files:
        raise ClaudeStudioError("claude_studio_task_and_files_required")
    res = _call("POST", "/v1/runs", {"task": task, "files": files})
    session_key = _session_key()
    if res.get("run_id") and session_key:
        _remember(res["run_id"], session_key)
        _watch(res["run_id"], session_key)
    res["notify"] = bool(session_key)
    res["next"] = ("Tell the user: the Claude editor is working in the background (15-45 min), we can keep "
                   "talking meanwhile; the video will come automatically. Do NOT call the status tool in a loop.")
    return res


def _session_key() -> str:
    try:
        from gateway.session_context import get_session_env
        return str(get_session_env("HERMES_SESSION_KEY", "") or "")
    except Exception:
        return ""


def _pending_path() -> Path:
    return _hermes_home() / "video_editor" / "claude_pending.json"


def _pending() -> dict[str, str]:
    try:
        data = json.loads(_pending_path().read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember(run_id: str, session_key: str | None) -> None:
    with _watch_lock:
        data = _pending()
        if session_key:
            data[run_id] = session_key
        else:
            data.pop(run_id, None)
        path = _pending_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def _notice(res: dict[str, Any]) -> str:
    if res.get("state") == "done":
        files = ", ".join(res.get("files") or [])
        return ("[Уведомление видеомонтажёра] Фоновый монтаж Claude готов (run " + str(res.get("run_id")) + "). "
                "Отправь пользователю видео .mp4 из этих файлов как видео и коротко перескажи итог. Файлы: " + files
                + ". Итог монтажёра: " + str(res.get("result") or "")[:1500])
    if res.get("state") == "rejected":
        files = ", ".join(res.get("files") or [])
        return ("[Уведомление видеомонтажёра] Монтаж Claude закончен, но НЕ прошёл независимую проверку даже после "
                "доработок (run " + str(res.get("run_id")) + "). Честно скажи пользователю, что осталось не так: "
                + "; ".join(res.get("open_issues") or [])[:1200] + ". Предложи посмотреть черновик (файлы: " + files
                + ") или повторить монтаж. Не называй ролик готовым.")
    return ("[Уведомление видеомонтажёра] Фоновый монтаж Claude не удался (run " + str(res.get("run_id")) + "): "
            + str(res.get("error") or "unknown")[:500] + ". Скажи пользователю как есть и предложи повторить.")


def _watch(run_id: str, session_key: str) -> None:
    """Poll the broker in a daemon thread; when the run ends, inject a turn into the user's chat."""
    with _watch_lock:
        if run_id in _watching:
            return
        _watching.add(run_id)

    def loop() -> None:
        notified_preview = None
        try:
            while True:
                time.sleep(POLL_SEC)
                try:
                    res = _call("GET", f"/v1/runs/{run_id}", timeout=30)
                except ClaudeStudioError as exc:
                    if str(exc) == "run not found":
                        _remember(run_id, None)
                        return
                    continue
                pv = res.get("preview") if res.get("state") == "running" else None
                if pv and pv.get("n") != notified_preview:
                    text = ("[Уведомление видеомонтажёра] Черновик готов, монтажёр ждёт ответа (run " + run_id + "). "
                            "Перешли пользователю черновик " + str(pv.get("file") or "") + " как видео и слова монтажёра: «"
                            + str(pv.get("note") or "")[:800] + "». Вопросы: " + "; ".join(pv.get("questions") or [])
                            + ". Ответ пользователя передай через video_editor_claude_answer(run_id=\"" + run_id + "\", text=...). "
                            "Если пользователь молчит, монтажёр продолжит сам через несколько минут.")
                    if _ctx and _ctx.inject_message(text, session_key=session_key):
                        notified_preview = pv.get("n")
                if res.get("state") in ("done", "failed", "rejected"):
                    res["run_id"] = run_id
                    ok = bool(_ctx and _ctx.inject_message(_notice(res), session_key=session_key))
                    logger.info("claude studio run %s %s, chat notified=%s", run_id, res.get("state"), ok)
                    if ok:
                        _remember(run_id, None)
                        return
                    time.sleep(POLL_SEC)  # gateway not ready yet: try again
        finally:
            with _watch_lock:
                _watching.discard(run_id)

    threading.Thread(target=loop, name=f"claude-studio-{run_id}", daemon=True).start()


def attach(ctx: Any) -> None:
    """Called from register(): keep ctx for chat injection and resume watchers after a restart."""
    global _ctx
    _ctx = ctx
    if not _token():
        return
    for run_id, session_key in _pending().items():
        _watch(run_id, session_key)


def answer(args: dict[str, Any]) -> dict[str, Any]:
    run_id = str(args.get("run_id") or "").strip()
    text = str(args.get("text") or "").strip()
    if not run_id or not text:
        raise ClaudeStudioError("claude_studio_answer_requires_run_id_and_text")
    res = _call("POST", f"/v1/runs/{run_id}/answer", {"text": text})
    res["next"] = "Tell the user the editor got the answer and continues; the video will come automatically."
    return res


def status(args: dict[str, Any]) -> dict[str, Any]:
    run_id = str(args.get("run_id") or "").strip()
    wait = max(0, min(600, int(args.get("wait_seconds") or 0)))
    deadline = time.monotonic() + wait
    while True:
        res = _call("GET", f"/v1/runs/{run_id}")
        if res.get("state") in ("done", "failed", "rejected") or time.monotonic() >= deadline:
            break
        time.sleep(min(20, max(1, deadline - time.monotonic())))
    if res.get("state") == "done":
        res["next"] = "Send the .mp4 from files[] to the user as a video, with a short summary from result."
    elif res.get("state") == "rejected":
        res["next"] = ("The video did not pass the independent review: tell the user honestly what is still wrong "
                       "(open_issues), offer the draft or a retry. Do not call it finished.")
    elif res.get("state") == "failed":
        res["next"] = "Tell the user the edit failed with the error, offer to retry or use the step-by-step pipeline."
    else:
        res["next"] = ("Still working in the background: retell notes to the user in plain words and continue the "
                       "conversation. The result will arrive automatically.")
    return res
