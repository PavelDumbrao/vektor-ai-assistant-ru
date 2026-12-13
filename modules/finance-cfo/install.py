#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

PROFILE_REGEX = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def is_test_mode() -> bool:
    return os.environ.get("FINANCE_CFO_INSTALL_TEST") == "1"


def get_source_plugin_dir() -> Path:
    base = Path(__file__).parent.resolve()
    if (base / "plugin").is_dir():
        return base / "plugin"
    if (base / "finance_cfo_plugin").is_dir():
        return base / "finance_cfo_plugin"
    raise FileNotFoundError("Could not find plugin directory ('plugin' or 'finance_cfo_plugin')")


def copy_plugin_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    os.chmod(dst, 0o700)
    for root, dirs, files in os.walk(src):
        # Exclude __pycache__
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = Path(root).relative_to(src)
        target_dir = dst / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(target_dir, 0o700)
        for f in files:
            if f.endswith(".pyc"):
                continue
            src_file = Path(root) / f
            dst_file = target_dir / f
            shutil.copy2(src_file, dst_file)
            os.chmod(dst_file, 0o600)


def update_config_yaml_install(text: str) -> str:
    lines = text.splitlines(keepends=True)
    new_lines: list[str] = []

    in_plugins_disabled = False
    in_agent_disabled_toolsets = False
    disabled_indent = -1
    toolsets_indent = -1

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())

        # Check sections for removal
        if re.match(r"^\s*disabled\s*:", line) and not stripped.startswith("#"):
            in_plugins_disabled = True
            disabled_indent = indent
            if "[" in line and "]" in line:
                prefix, _, rest = line.partition("[")
                inside, _, suffix = rest.partition("]")
                parts = [p.strip() for p in inside.split(",") if p.strip()]
                parts = [p for p in parts if p.split("#")[0].strip().strip("\"'") != "finance-cfo"]
                new_lines.append(f"{prefix}[{', '.join(parts)}]{suffix}")
                in_plugins_disabled = False
                continue
            new_lines.append(line)
            continue

        if re.match(r"^\s*disabled_toolsets\s*:", line) and not stripped.startswith("#"):
            in_agent_disabled_toolsets = True
            toolsets_indent = indent
            if "[" in line and "]" in line:
                prefix, _, rest = line.partition("[")
                inside, _, suffix = rest.partition("]")
                parts = [p.strip() for p in inside.split(",") if p.strip()]
                parts = [p for p in parts if p.split("#")[0].strip().strip("\"'") != "finance_cfo"]
                new_lines.append(f"{prefix}[{', '.join(parts)}]{suffix}")
                in_agent_disabled_toolsets = False
                continue
            new_lines.append(line)
            continue

        if in_plugins_disabled:
            if stripped.startswith("-") and indent >= disabled_indent:
                val = stripped.lstrip("-").split("#")[0].strip().strip("\"'")
                if val == "finance-cfo":
                    continue  # Remove finance-cfo from disabled
            elif stripped and not stripped.startswith("#") and indent <= disabled_indent:
                in_plugins_disabled = False

        if in_agent_disabled_toolsets:
            if stripped.startswith("-") and indent >= toolsets_indent:
                val = stripped.lstrip("-").split("#")[0].strip().strip("\"'")
                if val == "finance_cfo":
                    continue  # Remove finance_cfo from disabled_toolsets
            elif stripped and not stripped.startswith("#") and indent <= toolsets_indent:
                in_agent_disabled_toolsets = False

        new_lines.append(line)

    content = "".join(new_lines)
    parsed = yaml.safe_load(content) or {}

    # Check if finance-cfo already enabled
    plugins = parsed.get("plugins") or {}
    enabled = plugins.get("enabled") or []
    if "finance-cfo" in enabled:
        return content

    # Add finance-cfo to plugins.enabled
    lines = content.splitlines(keepends=True)

    plugins_line_idx = -1
    plugins_indent = -1
    for i, line in enumerate(lines):
        if re.match(r"^\s*plugins\s*:", line) and not line.strip().startswith("#"):
            plugins_line_idx = i
            plugins_indent = len(line) - len(line.lstrip())
            after_colon = line.split("plugins:", 1)[1].strip()
            if after_colon in ("{}", "null", "~"):
                lines[i] = " " * plugins_indent + "plugins:\n"
            break

    if plugins_line_idx == -1:
        sep = "\n" if content and not content.endswith("\n\n") else ""
        return content + sep + "plugins:\n  enabled:\n    - finance-cfo\n"

    enabled_line_idx = -1
    enabled_indent = -1
    i = plugins_line_idx + 1
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped and not stripped.startswith("#") and indent <= plugins_indent:
            break
        if re.match(r"^\s*enabled\s*:", line) and not stripped.startswith("#"):
            enabled_line_idx = i
            enabled_indent = indent
            break
        i += 1

    if enabled_line_idx == -1:
        child_indent = " " * (plugins_indent + 2)
        item_indent = " " * (plugins_indent + 4)
        inserted = f"{child_indent}enabled:\n{item_indent}- finance-cfo\n"
        lines.insert(plugins_line_idx + 1, inserted)
        return "".join(lines)

    enabled_line = lines[enabled_line_idx]
    if "[" in enabled_line and "]" in enabled_line:
        prefix, _, rest = enabled_line.partition("[")
        inside, _, suffix = rest.partition("]")
        parts = [p.strip() for p in inside.split(",") if p.strip()]
        if "finance-cfo" not in [p.split("#")[0].strip().strip("\"'") for p in parts]:
            parts.append("finance-cfo")
        lines[enabled_line_idx] = f"{prefix}[{', '.join(parts)}]{suffix}"
        return "".join(lines)
    else:
        last_item_idx = enabled_line_idx
        item_indent_str = " " * (enabled_indent + 2)
        j = enabled_line_idx + 1
        while j < len(lines):
            line = lines[j]
            stripped = line.strip()
            indent = len(line) - len(line.lstrip())
            # indentless sequences (yaml.safe_dump default) put "- item" at the key indent
            if stripped and not stripped.startswith(("#", "-")) and indent <= enabled_indent:
                break
            if stripped.startswith("-") and indent >= enabled_indent:
                last_item_idx = j
                item_indent_str = line[:indent]
            j += 1

        lines.insert(last_item_idx + 1, f"{item_indent_str}- finance-cfo\n")
        return "".join(lines)


def update_config_yaml_uninstall(text: str) -> str:
    lines = text.splitlines(keepends=True)
    new_lines: list[str] = []

    in_plugins = False
    in_enabled = False
    plugins_indent = -1
    enabled_indent = -1

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())

        if re.match(r"^\s*plugins\s*:", line) and not stripped.startswith("#"):
            in_plugins = True
            plugins_indent = indent
            new_lines.append(line)
            continue

        if in_plugins:
            if stripped and not stripped.startswith("#") and indent <= plugins_indent:
                in_plugins = False
                in_enabled = False
            elif re.match(r"^\s*enabled\s*:", line) and not stripped.startswith("#"):
                in_enabled = True
                enabled_indent = indent
                if "[" in line and "]" in line:
                    prefix, _, rest = line.partition("[")
                    inside, _, suffix = rest.partition("]")
                    parts = [p.strip() for p in inside.split(",") if p.strip()]
                    parts = [p for p in parts if p.split("#")[0].strip().strip("\"'") != "finance-cfo"]
                    new_lines.append(f"{prefix}[{', '.join(parts)}]{suffix}")
                    in_enabled = False
                    continue
                new_lines.append(line)
                continue
            elif in_enabled:
                if stripped.startswith("-") and indent >= enabled_indent:
                    val = stripped.lstrip("-").split("#")[0].strip().strip("\"'")
                    if val == "finance-cfo":
                        continue
                elif stripped and not stripped.startswith("#") and indent <= enabled_indent:
                    in_enabled = False

        new_lines.append(line)

    return "".join(new_lines)


def do_worker_install(
    hermes_home: Path,
    source_plugin_dir: Path,
    owner_id: int,
    dry_run: bool,
    restart: bool,
    profile: str,
) -> dict[str, Any]:
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "profile": profile,
            "hermes_home": str(hermes_home),
            "plan": [
                "Backup config.yaml and plugins/finance-cfo",
                "Copy plugin files to plugins/finance-cfo (0700/0600)",
                "Create settings.json with owner_telegram_user_ids",
                "Ensure finance/ directory exists (0700)",
                "Update config.yaml: enable finance-cfo, remove from disabled",
            ],
            "restart_required": not restart,
        }

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_dir = hermes_home / "backups" / f"finance-cfo-{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)

    config_file = hermes_home / "config.yaml"
    target_plugin_dir = hermes_home / "plugins" / "finance-cfo"
    tmp_plugin_dir = hermes_home / "plugins" / f".finance-cfo-tmp-{ts}"
    old_plugin_dir = hermes_home / "plugins" / f".finance-cfo-old-{ts}"
    tmp_config_file = hermes_home / f".config-tmp-{ts}.yaml"

    had_config = config_file.exists()
    had_target_plugin = target_plugin_dir.exists()

    # Step 1: Backup
    if had_config:
        shutil.copy2(config_file, backup_dir / "config.yaml")
    if had_target_plugin:
        shutil.copytree(target_plugin_dir, backup_dir / "finance-cfo")

    try:
        # Step 2: Copy plugin files atomically
        copy_plugin_tree(source_plugin_dir, tmp_plugin_dir)

        # Step 3: settings.json
        settings_file = tmp_plugin_dir / "settings.json"
        settings_data = {"owner_telegram_user_ids": [int(owner_id)]}
        settings_file.write_text(json.dumps(settings_data, indent=2), encoding="utf-8")
        os.chmod(settings_file, 0o600)

        # Step 4: finance/ directory (never touch existing DB)
        finance_dir = hermes_home / "finance"
        finance_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(finance_dir, 0o700)

        # Step 5: config.yaml
        if had_config:
            orig_text = config_file.read_text(encoding="utf-8")
            new_text = update_config_yaml_install(orig_text)
        else:
            new_text = "plugins:\n  enabled:\n    - finance-cfo\n"

        # Validate with safe_load
        parsed = yaml.safe_load(new_text)
        if not isinstance(parsed, dict) or "finance-cfo" not in (
            parsed.get("plugins", {}).get("enabled", []) or []
        ):
            raise ValueError("Validation failed: finance-cfo not found in modified config.yaml")

        tmp_config_file.write_text(new_text, encoding="utf-8")
        os.chmod(tmp_config_file, 0o600)
        os.replace(tmp_config_file, config_file)

        # Atomic directory swap
        if had_target_plugin:
            os.replace(target_plugin_dir, old_plugin_dir)
            os.replace(tmp_plugin_dir, target_plugin_dir)
            shutil.rmtree(old_plugin_dir, ignore_errors=True)
        else:
            os.replace(tmp_plugin_dir, target_plugin_dir)

        return {
            "ok": True,
            "profile": profile,
            "hermes_home": str(hermes_home),
            "backup_dir": str(backup_dir),
            "restart_required": not restart,
        }
    except Exception as exc:
        # Rollback on error
        if (backup_dir / "config.yaml").exists():
            shutil.copy2(backup_dir / "config.yaml", config_file)
        elif not had_config and config_file.exists():
            config_file.unlink(missing_ok=True)

        if (backup_dir / "finance-cfo").exists():
            if target_plugin_dir.exists():
                shutil.rmtree(target_plugin_dir, ignore_errors=True)
            shutil.copytree(backup_dir / "finance-cfo", target_plugin_dir)
        elif not had_target_plugin and target_plugin_dir.exists():
            shutil.rmtree(target_plugin_dir, ignore_errors=True)

        if tmp_plugin_dir.exists():
            shutil.rmtree(tmp_plugin_dir, ignore_errors=True)
        if tmp_config_file.exists():
            tmp_config_file.unlink(missing_ok=True)

        return {
            "ok": False,
            "error": str(exc),
            "rolled_back": True,
        }


def do_worker_uninstall(
    hermes_home: Path,
    purge_data: bool,
    dry_run: bool,
    restart: bool,
    profile: str,
) -> dict[str, Any]:
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "profile": profile,
            "hermes_home": str(hermes_home),
            "purge_data": purge_data,
            "plan": [
                "Remove finance-cfo from config.yaml plugins.enabled",
                "Delete plugins/finance-cfo directory",
                *(["Delete finance/ directory (purge)"] if purge_data else ["Keep finance/ directory"]),
            ],
            "restart_required": not restart,
        }

    config_file = hermes_home / "config.yaml"
    target_plugin_dir = hermes_home / "plugins" / "finance-cfo"
    finance_dir = hermes_home / "finance"

    try:
        if config_file.exists():
            orig_text = config_file.read_text(encoding="utf-8")
            new_text = update_config_yaml_uninstall(orig_text)
            tmp_config = hermes_home / ".config-tmp-uninstall.yaml"
            tmp_config.write_text(new_text, encoding="utf-8")
            os.chmod(tmp_config, 0o600)
            os.replace(tmp_config, config_file)

        if target_plugin_dir.exists():
            shutil.rmtree(target_plugin_dir, ignore_errors=True)

        if purge_data and finance_dir.exists():
            shutil.rmtree(finance_dir, ignore_errors=True)

        return {
            "ok": True,
            "uninstalled": True,
            "purged_data": purge_data,
            "restart_required": not restart,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
        }


def do_worker_status(hermes_home: Path, profile: str) -> dict[str, Any]:
    plugin_yaml = hermes_home / "plugins" / "finance-cfo" / "plugin.yaml"
    installed = plugin_yaml.exists()
    version = None
    if installed:
        try:
            data = yaml.safe_load(plugin_yaml.read_text(encoding="utf-8")) or {}
            version = data.get("version")
        except Exception:
            pass

    enabled = False
    config_file = hermes_home / "config.yaml"
    if config_file.exists():
        try:
            data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
            enabled = "finance-cfo" in (data.get("plugins", {}).get("enabled", []) or [])
        except Exception:
            pass

    db_path = hermes_home / "finance" / "ledger.db"
    has_db = db_path.exists()
    db_size_bytes = None
    operations_count = None
    if has_db:
        try:
            db_size_bytes = db_path.stat().st_size
            uri = f"file:{db_path.resolve()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM transactions WHERE deleted_at IS NULL")
            operations_count = cur.fetchone()[0]
            conn.close()
        except Exception:
            pass

    owner_telegram_user_ids = None
    settings_file = hermes_home / "plugins" / "finance-cfo" / "settings.json"
    if settings_file.exists():
        try:
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            owner_telegram_user_ids = data.get("owner_telegram_user_ids")
        except Exception:
            pass

    return {
        "ok": True,
        "profile": profile,
        "hermes_home": str(hermes_home),
        "installed": installed,
        "version": version,
        "enabled": enabled,
        "has_db": has_db,
        "db_size_bytes": db_size_bytes,
        "operations_count": operations_count,
        "owner_telegram_user_ids": owner_telegram_user_ids,
    }


def restart_service(profile: str) -> tuple[bool, str]:
    service = f"{profile}-hermes.service"
    try:
        subprocess.run(["systemctl", "restart", service], check=False, capture_output=True)
        # Wait up to 30s
        for _ in range(60):
            time.sleep(0.5)
            chk = subprocess.run(
                ["systemctl", "is-active", service], capture_output=True, text=True
            )
            if chk.stdout.strip() == "active":
                return True, "active"
        return False, "timeout"
    except Exception as exc:
        return False, str(exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Hermes finance-cfo plugin installer")
    subparsers = parser.add_subparsers(dest="command")

    # install command
    p_install = subparsers.add_parser("install")
    p_install.add_argument("--profile", required=True)
    p_install.add_argument("--owner-telegram-id", type=int, required=True)
    p_install.add_argument("--hermes-home")
    p_install.add_argument("--dry-run", action="store_true")
    p_install.add_argument("--restart", action="store_true")

    # uninstall command
    p_uninstall = subparsers.add_parser("uninstall")
    p_uninstall.add_argument("--profile", required=True)
    p_uninstall.add_argument("--hermes-home")
    p_uninstall.add_argument("--purge-data", action="store_true")
    p_uninstall.add_argument("--keep-data", action="store_true", help="Deprecated alias, kept for compatibility")
    p_uninstall.add_argument("--dry-run", action="store_true")
    p_uninstall.add_argument("--restart", action="store_true")

    # status command
    p_status = subparsers.add_parser("status")
    p_status.add_argument("--profile", required=True)
    p_status.add_argument("--hermes-home")

    # Internal worker subcommands
    p_w_install = subparsers.add_parser("_worker_install")
    p_w_install.add_argument("--profile", required=True)
    p_w_install.add_argument("--hermes-home", required=True)
    p_w_install.add_argument("--stage-dir", required=True)
    p_w_install.add_argument("--owner-telegram-id", type=int, required=True)
    p_w_install.add_argument("--dry-run", action="store_true")
    p_w_install.add_argument("--restart", action="store_true")

    p_w_uninstall = subparsers.add_parser("_worker_uninstall")
    p_w_uninstall.add_argument("--profile", required=True)
    p_w_uninstall.add_argument("--hermes-home", required=True)
    p_w_uninstall.add_argument("--purge-data", action="store_true")
    p_w_uninstall.add_argument("--dry-run", action="store_true")
    p_w_uninstall.add_argument("--restart", action="store_true")

    p_w_status = subparsers.add_parser("_worker_status")
    p_w_status.add_argument("--profile", required=True)
    p_w_status.add_argument("--hermes-home", required=True)

    args = parser.parse_args()
    if not args.command:
        print(json.dumps({"ok": False, "error": "No command provided"}))
        sys.exit(1)

    # Worker dispatch (runs as user)
    if args.command == "_worker_install":
        res = do_worker_install(
            hermes_home=Path(args.hermes_home),
            source_plugin_dir=Path(args.stage_dir),
            owner_id=args.owner_telegram_id,
            dry_run=args.dry_run,
            restart=args.restart,
            profile=args.profile,
        )
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)

    if args.command == "_worker_uninstall":
        res = do_worker_uninstall(
            hermes_home=Path(args.hermes_home),
            purge_data=args.purge_data,
            dry_run=args.dry_run,
            restart=args.restart,
            profile=args.profile,
        )
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)

    if args.command == "_worker_status":
        res = do_worker_status(
            hermes_home=Path(args.hermes_home),
            profile=args.profile,
        )
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)

    # Main user commands (install, uninstall, status)
    profile = args.profile
    if not PROFILE_REGEX.match(profile):
        print(json.dumps({"ok": False, "error": f"Invalid profile name: {profile}"}))
        sys.exit(1)

    if args.command == "install" and args.owner_telegram_id <= 0:
        print(json.dumps({"ok": False, "error": "owner-telegram-id must be positive integer"}))
        sys.exit(1)

    test_mode = is_test_mode()
    uid = os.getuid()
    gid = os.getgid()

    if not test_mode:
        if os.geteuid() != 0:
            print(json.dumps({"ok": False, "error": "Must run as root"}))
            sys.exit(1)
        try:
            pw = pwd.getpwnam(profile)
            uid = pw.pw_uid
            gid = pw.pw_gid
            default_home = Path(pw.pw_dir) / ".hermes"
        except KeyError:
            print(json.dumps({"ok": False, "error": f"Linux user '{profile}' not found"}))
            sys.exit(1)
    else:
        try:
            pw = pwd.getpwnam(profile)
            uid = pw.pw_uid
            gid = pw.pw_gid
            default_home = Path(pw.pw_dir) / ".hermes"
        except KeyError:
            default_home = Path(f"/tmp/hermes-{profile}")

    hermes_home = Path(args.hermes_home).resolve() if args.hermes_home else default_home.resolve()

    if not test_mode:
        if not hermes_home.is_dir():
            print(json.dumps({"ok": False, "error": f"HERMES_HOME is not a directory: {hermes_home}"}))
            sys.exit(1)
        if hermes_home.is_symlink():
            print(json.dumps({"ok": False, "error": f"HERMES_HOME cannot be a symlink: {hermes_home}"}))
            sys.exit(1)
        if hermes_home.stat().st_uid != uid:
            print(json.dumps({"ok": False, "error": f"HERMES_HOME must be owned by user {profile} (uid {uid})"}))
            sys.exit(1)

    # Dispatch main commands
    if test_mode:
        # In test mode: execute directly in process without dropping privs or changing uid
        if args.command == "install":
            src = get_source_plugin_dir()
            res = do_worker_install(
                hermes_home=hermes_home,
                source_plugin_dir=src,
                owner_id=args.owner_telegram_id,
                dry_run=args.dry_run,
                restart=args.restart,
                profile=profile,
            )
            print(json.dumps(res, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 1)
        elif args.command == "uninstall":
            res = do_worker_uninstall(
                hermes_home=hermes_home,
                purge_data=args.purge_data,
                dry_run=args.dry_run,
                restart=args.restart,
                profile=profile,
            )
            print(json.dumps(res, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 1)
        elif args.command == "status":
            res = do_worker_status(
                hermes_home=hermes_home,
                profile=profile,
            )
            print(json.dumps(res, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 1)

    # Production Root Execution
    if args.command == "install":
        src = get_source_plugin_dir()
        stage_dir = tempfile.mkdtemp(prefix="hermes-fincfo-stage-")
        try:
            # Copy source to stage and chown to uid:gid
            copy_plugin_tree(src, Path(stage_dir))
            for root, dirs, files in os.walk(stage_dir):
                os.chown(root, uid, gid)
                for f in files:
                    os.chown(os.path.join(root, f), uid, gid)

            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "_worker_install",
                    "--profile",
                    profile,
                    "--hermes-home",
                    str(hermes_home),
                    "--stage-dir",
                    stage_dir,
                    "--owner-telegram-id",
                    str(args.owner_telegram_id),
                ]
                + (["--dry-run"] if args.dry_run else [])
                + (["--restart"] if args.restart else []),
                user=uid,
                group=gid,
                extra_groups=[],
                umask=0o077,
                capture_output=True,
                text=True,
            )
            try:
                res = json.loads(proc.stdout)
            except Exception:
                res = {"ok": False, "error": proc.stderr or proc.stdout or "Subprocess failed"}

            if res.get("ok") and args.restart and not args.dry_run:
                active, status_str = restart_service(profile)
                res["restarted"] = active
                res["service_status"] = status_str

            print(json.dumps(res, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 1)
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    elif args.command == "uninstall":
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_worker_uninstall",
                "--profile",
                profile,
                "--hermes-home",
                str(hermes_home),
            ]
            + (["--purge-data"] if args.purge_data else [])
            + (["--dry-run"] if args.dry_run else [])
            + (["--restart"] if args.restart else []),
            user=uid,
            group=gid,
            extra_groups=[],
            umask=0o077,
            capture_output=True,
            text=True,
        )
        try:
            res = json.loads(proc.stdout)
        except Exception:
            res = {"ok": False, "error": proc.stderr or proc.stdout or "Subprocess failed"}

        if res.get("ok") and args.restart and not args.dry_run:
            active, status_str = restart_service(profile)
            res["restarted"] = active
            res["service_status"] = status_str

        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)

    elif args.command == "status":
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_worker_status",
                "--profile",
                profile,
                "--hermes-home",
                str(hermes_home),
            ],
            user=uid,
            group=gid,
            extra_groups=[],
            umask=0o077,
            capture_output=True,
            text=True,
        )
        try:
            res = json.loads(proc.stdout)
        except Exception:
            res = {"ok": False, "error": proc.stderr or proc.stdout or "Subprocess failed"}

        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
