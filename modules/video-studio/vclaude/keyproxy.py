#!/usr/bin/env python3
"""Key-injecting proxy for the sandboxed Claude Code video agent (user vclaude).

The agent talks to http://127.0.0.1:8782 with a local token; this root service swaps it for the
Lingsuan Opus key (primary, then secondary on auth/balance errors). The agent never sees real keys.
"""
from __future__ import annotations

import hmac
import http.client
import json
import logging
import os
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LISTEN = ("127.0.0.1", int(os.getenv("VCLAUDE_PROXY_PORT", "8782")))
UPSTREAM = "api.lingsuan.si"
MODEL = "claude-opus-5-5"
KEYS_FILE = Path("/opt/vektor/video-editor/private/opus.env")
TOKEN_FILE = Path("/var/lib/vclaude/.proxy-token")
ALLOWED = ("/v1/messages",)
FAILOVER_STATUS = {401, 402, 403}
HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host", "x-api-key", "authorization",
       "proxy-connection", "te", "upgrade", "accept-encoding"}

log = logging.getLogger("vclaude-keyproxy")


def _keys() -> list[str]:
    env: dict[str, str] = {}
    for line in KEYS_FILE.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    keys = [env.get("LINGSUAN_OPUS_PRIMARY_KEY", ""), env.get("LINGSUAN_OPUS_SECONDARY_KEY", "")]
    return [k for k in keys if k]


def lift_tool_result_images(payload: dict) -> int:
    """Lingsuan drops image blocks nested inside tool_result (verified 23.10.2026: shape B -> "NO IMAGE"),
    but passes images placed next to the tool_result in the same user message (shape D). Claude Code's Read
    and MCP tools return images inside tool_result, so without this rewrite the agent is blind."""
    moved = 0
    for msg in payload.get("messages") or []:
        content = msg.get("content")
        if msg.get("role") != "user" or not isinstance(content, list):
            continue
        new_content: list = []
        lifted: list = []
        for blk in content:
            if blk.get("type") == "tool_result" and isinstance(blk.get("content"), list):
                kept: list = []
                for sub in blk["content"]:
                    if sub.get("type") == "image":
                        moved += 1
                        lifted.append(sub)
                        kept.append({"type": "text", "text": f"[image #{moved} from this tool result is attached below]"})
                    else:
                        kept.append(sub)
                blk = dict(blk, content=kept)
            new_content.append(blk)
        if lifted:
            # keep tool_result blocks first (API requires them to lead), then the images with a short label
            for n, img in enumerate(lifted, 1):
                new_content.append({"type": "text", "text": f"Image #{moved - len(lifted) + n} returned by the tool above:"})
                new_content.append(img)
        msg["content"] = new_content
    return moved


def _balance_error(body: bytes) -> bool:
    low = body[:4000].lower()
    return b"insufficient_balance" in low or b"balance" in low and b"insufficient" in low


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close-delimited bodies: simple and stream-friendly

    def log_message(self, fmt: str, *args) -> None:  # quiet default logging
        pass

    def _deny(self, code: int, msg: str) -> None:
        body = json.dumps({"type": "error", "error": {"type": "proxy_error", "message": msg}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return
        self._deny(404, "not allowed")

    def do_POST(self) -> None:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip() if TOKEN_FILE.exists() else ""
        sent = self.headers.get("x-api-key") or (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(sent, token):
            return self._deny(401, "bad local token")
        path = self.path.split("?", 1)[0]
        if not path.startswith(ALLOWED):
            return self._deny(404, "not allowed")
        length = int(self.headers.get("content-length") or 0)
        if length > 64 * 1024 * 1024:
            return self._deny(413, "too large")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
            if isinstance(payload, dict) and "model" in payload:
                payload["model"] = MODEL  # only Opus 5.5, whatever the client asks
            if isinstance(payload, dict):
                lifted = lift_tool_result_images(payload)
                if lifted:
                    log.info("lifted %d tool_result image(s) to message level", lifted)
            if isinstance(payload, dict):
                imgs = {"top": 0, "tool_result": 0}
                for msg in payload.get("messages") or []:
                    for blk in (msg.get("content") if isinstance(msg.get("content"), list) else []):
                        if blk.get("type") == "image":
                            imgs["top"] += 1
                        if blk.get("type") == "tool_result":
                            for sub in (blk.get("content") if isinstance(blk.get("content"), list) else []):
                                if sub.get("type") == "image":
                                    imgs["tool_result"] += 1
                log.info("req images top=%d tool_result=%d", imgs["top"], imgs["tool_result"])
                log.info("req %s model=%s thinking=%s output_config=%s max_tokens=%s",
                         self.path.split("?")[0], payload.get("model"), json.dumps(payload.get("thinking")),
                         json.dumps(payload.get("output_config")), payload.get("max_tokens"))
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except ValueError:
            return self._deny(400, "bad json")
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Content-Length"] = str(len(raw))
        headers["Host"] = UPSTREAM
        keys = _keys()
        last_status, last_body = 502, b'{"type":"error","error":{"type":"proxy_error","message":"no upstream"}}'
        for n, key in enumerate(keys):
            for attempt in (1, 2):
                headers["x-api-key"] = key
                conn = http.client.HTTPSConnection(UPSTREAM, timeout=900, context=ssl.create_default_context())
                try:
                    conn.request("POST", self.path, body=raw, headers=headers)
                    resp = conn.getresponse()
                except OSError as exc:
                    log.warning("upstream error key#%d attempt %d: %s", n + 1, attempt, exc)
                    conn.close()
                    continue
                if resp.status < 400:
                    return self._relay_stream(resp, conn)
                body = resp.read()
                conn.close()
                last_status, last_body = resp.status, body
                if resp.status in FAILOVER_STATUS or (resp.status < 500 and _balance_error(body)):
                    log.warning("key#%d rejected (%s), switching key", n + 1, resp.status)
                    break
                if (resp.status >= 500 or resp.status == 429) and attempt == 1:
                    log.warning("upstream %s, retrying key#%d", resp.status, n + 1)
                    continue
                return self._relay_buffered(resp, body)
        self.send_response(last_status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(last_body)

    def _relay_buffered(self, resp, body: bytes) -> None:
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _relay_stream(self, resp, conn) -> None:
        try:
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.end_headers()
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")
    if not _keys():
        log.error("no Lingsuan keys")
        return 1
    srv = ThreadingHTTPServer(LISTEN, Handler)
    srv.daemon_threads = True
    log.info("listening on %s:%s", *LISTEN)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
