#!/usr/bin/env python3
"""Give a Hermes profile access to the Claude video agent: token file in its home + hash in clients.json."""
import argparse
import hashlib
import json
import os
import pwd
import secrets
from pathlib import Path

CLIENTS = Path("/opt/vclaude/private/clients.json")

ap = argparse.ArgumentParser()
ap.add_argument("--owner", required=True)
ap.add_argument("--mode", choices=["on", "off"], default="on")
a = ap.parse_args()
pw = pwd.getpwnam(a.owner)
clients = json.loads(CLIENTS.read_text()) if CLIENTS.exists() else {}
tok_path = Path(pw.pw_dir) / ".hermes" / "video_editor" / "claude_token"
if a.mode == "off":
    clients.pop(a.owner, None)
    tok_path.unlink(missing_ok=True)
else:
    token = secrets.token_urlsafe(40)
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text(token + "\n")
    os.chown(tok_path, pw.pw_uid, pw.pw_gid)
    os.chmod(tok_path, 0o600)
    clients[a.owner] = hashlib.sha256(token.encode()).hexdigest()
CLIENTS.write_text(json.dumps(clients, indent=1))
os.chmod(CLIENTS, 0o600)
print(a.owner, a.mode)
