#!/usr/bin/env python3
"""
Management & Generator Engine for Noctalia Restic Plugin (firo1919/restic).
Features:
- Reads/writes standard XDG configuration (~/.config/noctalia-restic/config.json)
- Dynamically generates ~/.local/share/noctalia-restic/runner.sh with exit-code tracking
- Dynamically generates and manages systemd units (~/.config/systemd/user/noctalia-restic.{service,timer})
- Caches cloud snapshots and performs safe non-destructive restores into ~/Restored/
- Tracks zero-network status in ~/.local/state/noctalia-restic/status.json
- Queries repository locks and performs unlock/prune actions using unified config
"""

import copy
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

CONFIG_DIR = os.path.expanduser("~/.config/noctalia-restic")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

DATA_DIR = os.path.expanduser("~/.local/share/noctalia-restic")
RUNNER_SCRIPT = os.path.join(DATA_DIR, "runner.sh")

CACHE_DIR = os.path.expanduser("~/.cache/noctalia-restic")
SNAPSHOTS_CACHE = os.path.join(CACHE_DIR, "snapshots.json")
STATS_CACHE = os.path.join(CACHE_DIR, "stats.json")

STATE_DIR = os.path.expanduser("~/.local/state/noctalia-restic")
STATUS_FILE = os.path.join(STATE_DIR, "status.json")
LOCK_FILE = os.path.join(STATE_DIR, "backup.lock")

SYSTEMD_DIR = os.path.expanduser("~/.config/systemd/user")
SERVICE_FILE = os.path.join(SYSTEMD_DIR, "noctalia-restic.service")
TIMER_FILE = os.path.join(SYSTEMD_DIR, "noctalia-restic.timer")

SCRIPT_PATH = os.path.abspath(__file__)

DEFAULT_CONFIG = {
    "version": 1,
    "repository": "rclone:EncryptedGoogleDrive:Backups",
    "password_command": "rbw get restic-pass",
    "sources": [
        os.path.expanduser("~/Personal")
    ],
    "excludes": [
        "**/.cache",
        "**/node_modules",
        "**/target",
        "**/.venv",
        "**/.git/objects"
    ],
    "schedule": {
        "preset": "daily_03",
        "on_calendar": "*-*-* 03:00:00",
        "persistent": True
    },
    "retention": {
        "keep_daily": 7,
        "keep_weekly": 4,
        "keep_monthly": 6,
        "auto_prune": False
    }
}

SCHEDULE_PRESETS = {
    "daily_03": "*-*-* 03:00:00",
    "daily_22": "*-*-* 22:00:00",
    "every_6h": "00/6:00:00",
    "twice_daily": "*-*-* 03,15:00:00",
    "manual": ""
}

SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _atomic_write(path, content, mode=0o600):
    """Write content atomically to path using a temp file in the same directory."""
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _systemd_quote(path):
    """Quote a path for systemd unit directives such as ExecStart=."""
    if any(ch in path for ch in ("\n", "\r", "\0")):
        raise ValueError("Path contains invalid control characters")
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _require_single_line(value, field_name):
    """Validate that a string contains no newline or NUL characters."""
    if not isinstance(value, str):
        raise ValueError(f"'{field_name}' must be a string")
    if any(ch in value for ch in ("\n", "\r", "\0")):
        raise ValueError(f"'{field_name}' contains invalid control characters")
    return value


def _require_non_negative_int(value, field_name):
    """Validate and coerce an integer >= 0 (rejecting booleans)."""
    if isinstance(value, bool):
        raise ValueError(f"'{field_name}' must be an integer")
    try:
        ival = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"'{field_name}' must be an integer") from exc
    if ival < 0:
        raise ValueError(f"'{field_name}' must be >= 0")
    return ival


def validate_and_normalize_config(raw_cfg):
    """Validate user config and fill missing defaults without mutating input."""
    if not isinstance(raw_cfg, dict):
        raise ValueError("Configuration must be a JSON object")

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["version"] = _require_non_negative_int(raw_cfg.get("version", 1), "version")
    cfg["repository"] = _require_single_line(
        raw_cfg.get("repository", DEFAULT_CONFIG["repository"]), "repository"
    ).strip()
    cfg["password_command"] = _require_single_line(
        raw_cfg.get("password_command", DEFAULT_CONFIG["password_command"]),
        "password_command",
    ).strip()

    raw_sources = raw_cfg.get("sources", DEFAULT_CONFIG["sources"])
    if not isinstance(raw_sources, list):
        raise ValueError("'sources' must be a list of paths")
    sources = [_require_single_line(s, "sources[]").strip() for s in raw_sources]
    sources = [s for s in sources if s]
    if not sources:
        raise ValueError("'sources' must contain at least one backup path")
    cfg["sources"] = sources

    raw_excludes = raw_cfg.get("excludes", DEFAULT_CONFIG["excludes"])
    if not isinstance(raw_excludes, list):
        raise ValueError("'excludes' must be a list of patterns")
    cfg["excludes"] = [
        _require_single_line(e, "excludes[]").strip()
        for e in raw_excludes
        if isinstance(e, str) and e.strip()
    ]

    raw_sched = raw_cfg.get("schedule", {})
    if not isinstance(raw_sched, dict):
        raise ValueError("'schedule' must be an object")
    preset = _require_single_line(
        raw_sched.get("preset", DEFAULT_CONFIG["schedule"]["preset"]), "schedule.preset"
    ).strip()
    if preset in SCHEDULE_PRESETS:
        on_calendar = SCHEDULE_PRESETS[preset]
    else:
        on_calendar = _require_single_line(
            raw_sched.get("on_calendar", ""), "schedule.on_calendar"
        ).strip()
    cfg["schedule"] = {
        "preset": preset,
        "on_calendar": on_calendar,
        "persistent": bool(raw_sched.get("persistent", True)),
    }

    raw_ret = raw_cfg.get("retention", {})
    if not isinstance(raw_ret, dict):
        raise ValueError("'retention' must be an object")
    cfg["retention"] = {
        "keep_daily": _require_non_negative_int(
            raw_ret.get("keep_daily", DEFAULT_CONFIG["retention"]["keep_daily"]),
            "retention.keep_daily",
        ),
        "keep_weekly": _require_non_negative_int(
            raw_ret.get("keep_weekly", DEFAULT_CONFIG["retention"]["keep_weekly"]),
            "retention.keep_weekly",
        ),
        "keep_monthly": _require_non_negative_int(
            raw_ret.get("keep_monthly", DEFAULT_CONFIG["retention"]["keep_monthly"]),
            "retention.keep_monthly",
        ),
        "auto_prune": bool(raw_ret.get("auto_prune", False)),
    }

    return cfg


def load_config(strict=False):
    """Load config from disk. Never overwrites a corrupt existing config file."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return validate_and_normalize_config(data)
        except Exception as exc:
            if strict:
                raise ValueError(f"Invalid config file '{CONFIG_FILE}': {exc}") from exc
            print(
                f"Warning: failed to load '{CONFIG_FILE}' ({exc}); using defaults in memory.",
                file=sys.stderr,
            )
            return copy.deepcopy(DEFAULT_CONFIG)

    default_cfg = copy.deepcopy(DEFAULT_CONFIG)
    save_config(default_cfg)
    return default_cfg


def save_config(cfg_data):
    """Validate and atomically persist configuration."""
    normalized = validate_and_normalize_config(cfg_data)
    _atomic_write(CONFIG_FILE, json.dumps(normalized, indent=2) + "\n", mode=0o600)
    return normalized


def generate_runner_script(cfg):
    """Generate the locked-down bash runner script with reliable exit tracking."""
    cfg = validate_and_normalize_config(cfg)
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)

    sources_str = " ".join(shlex.quote(os.path.expanduser(s)) for s in cfg["sources"])
    excludes_args = " ".join(f"--exclude={shlex.quote(e)}" for e in cfg["excludes"])

    retention = cfg["retention"]
    keep_daily = retention["keep_daily"]
    keep_weekly = retention["keep_weekly"]
    keep_monthly = retention["keep_monthly"]
    prune_flag = "--prune" if retention["auto_prune"] else ""

    content = f"""#!/usr/bin/env bash
# Auto-generated by Noctalia Restic Plugin on {time.strftime('%Y-%m-%d %H:%M:%S')}
# Do not edit manually; configure via Noctalia Dashboard or ~/.config/noctalia-restic/config.json
set -uo pipefail
umask 077

export RESTIC_REPOSITORY={shlex.quote(cfg['repository'])}
export RESTIC_PASSWORD_COMMAND={shlex.quote(cfg['password_command'])}

MANAGE_SCRIPT={shlex.quote(SCRIPT_PATH)}
STATUS_RECORDED=0
LAST_ERROR=""

record_status() {{
  local exit_code=$?
  if [ "$STATUS_RECORDED" -eq 0 ]; then
    STATUS_RECORDED=1
    python3 "$MANAGE_SCRIPT" record-status "$exit_code" "$LAST_ERROR" >/dev/null || true
  fi
}}
trap record_status EXIT

echo "Starting Noctalia Restic Backup: $(date '+%Y-%m-%d %H:%M:%S')"

LOCK_FILE={shlex.quote(LOCK_FILE)}
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "Another Noctalia Restic backup is already running." >&2
    STATUS_RECORDED=1
    exit 1
  fi
fi

if ! LAST_ERROR=$(python3 "$MANAGE_SCRIPT" preflight --plain 2>&1); then
  echo "Preflight check failed: $LAST_ERROR" >&2
  exit 1
fi
LAST_ERROR=""

# Execute backup
restic backup --retry-lock 2m {excludes_args} {sources_str}
backup_rc=$?
if [ "$backup_rc" -ne 0 ] && [ "$backup_rc" -ne 3 ]; then
  echo "Restic backup failed with exit code $backup_rc" >&2
  exit "$backup_rc"
fi
if [ "$backup_rc" -eq 3 ]; then
  echo "Restic backup completed with warnings (some files unreadable; exit code 3)." >&2
fi

# Apply retention policy
restic forget \\
  --retry-lock 2m \\
  --keep-daily {keep_daily} \\
  --keep-weekly {keep_weekly} \\
  --keep-monthly {keep_monthly} \\
  {prune_flag}
forget_rc=$?
if [ "$forget_rc" -ne 0 ]; then
  echo "Restic forget failed with exit code $forget_rc" >&2
  exit "$forget_rc"
fi

if [ "$backup_rc" -eq 3 ]; then
  exit 3
fi

echo "Finished Noctalia Restic Backup: $(date '+%Y-%m-%d %H:%M:%S')"
"""
    _atomic_write(RUNNER_SCRIPT, content, mode=0o700)


def generate_systemd_units(cfg):
    """Generate user systemd service and timer units and reload daemon."""
    cfg = validate_and_normalize_config(cfg)
    os.makedirs(SYSTEMD_DIR, exist_ok=True)

    service_content = f"""[Unit]
Description=Noctalia Automated Restic Backup
Documentation=https://github.com/firo1919/noctalia-restic
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart={_systemd_quote(RUNNER_SCRIPT)}
SuccessExitStatus=3
Nice=19
IOSchedulingClass=best-effort
IOSchedulingPriority=7
"""
    _atomic_write(SERVICE_FILE, service_content, mode=0o644)

    schedule = cfg["schedule"]
    on_calendar = schedule["on_calendar"]
    preset = schedule["preset"]
    persistent = "true" if schedule.get("persistent", True) else "false"

    if preset != "manual" and on_calendar:
        timer_content = f"""[Unit]
Description=Run Noctalia Restic Backup Periodically

[Timer]
OnCalendar={on_calendar}
RandomizedDelaySec=10m
Persistent={persistent}

[Install]
WantedBy=timers.target
"""
        _atomic_write(TIMER_FILE, timer_content, mode=0o644)

        subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "noctalia-restic.timer"],
            check=True,
            capture_output=True,
            text=True,
        )
    else:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", "noctalia-restic.timer"],
            check=False,
            capture_output=True,
            text=True,
        )
        if os.path.exists(TIMER_FILE):
            os.remove(TIMER_FILE)
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            check=True,
            capture_output=True,
            text=True,
        )


def cmd_preflight(plain=False):
    """Verify source paths exist and password_command succeeds without logging secrets."""
    cfg = load_config()
    missing = [s for s in cfg.get("sources", []) if not os.path.exists(os.path.expanduser(s))]
    existing = [s for s in cfg.get("sources", []) if os.path.exists(os.path.expanduser(s))]
    if not existing:
        msg = f"No configured backup sources exist: {', '.join(missing)}"
        if plain:
            print(msg, file=sys.stderr)
        else:
            print(json.dumps({"ok": False, "error": msg}))
        sys.exit(1)

    pwd_cmd = cfg.get("password_command", "").strip()
    if pwd_cmd:
        try:
            res = subprocess.run(
                pwd_cmd,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            if res.returncode != 0:
                detail = res.stderr.strip().splitlines()[-1] if res.stderr.strip() else f"exit code {res.returncode}"
                msg = f"Password command failed (unlock password provider? {detail})"
                if plain:
                    print(msg, file=sys.stderr)
                else:
                    print(json.dumps({"ok": False, "error": msg}))
                sys.exit(1)
        except Exception as exc:
            msg = f"Password command failed: {exc}"
            if plain:
                print(msg, file=sys.stderr)
            else:
                print(json.dumps({"ok": False, "error": msg}))
            sys.exit(1)

    if not plain:
        print(json.dumps({"ok": True, "missing_sources": missing}))


def cmd_record_status(exit_code_str, error_message=""):
    """Record the backup run exit status atomically and send desktop alert."""
    try:
        exit_code = int(exit_code_str)
    except ValueError:
        exit_code = 1

    cfg = load_config()
    os.makedirs(STATE_DIR, exist_ok=True)
    clean_error = (error_message or "").strip()

    if exit_code == 0:
        status = "success"
        clean_error = ""
    elif exit_code == 3:
        status = "warning"
    else:
        status = "failed"

    status_data = {
        "last_backup_epoch": int(time.time()),
        "last_backup_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": status,
        "exit_code": exit_code,
        "last_error": clean_error,
        "repository": cfg.get("repository", ""),
        "sources": cfg.get("sources", []),
    }

    _atomic_write(STATUS_FILE, json.dumps(status_data, indent=2) + "\n", mode=0o600)

    if exit_code == 0:
        subprocess.run(
            ["notify-send", "Restic Cloud Backup", "Backup completed successfully.", "-a", "Noctalia"],
            check=False,
            capture_output=True,
        )
        # Refresh snapshot cache quietly without polluting stdout
        try:
            cmd_fetch_snapshots(emit_stdout=False)
        except Exception:
            pass
    elif exit_code == 3:
        subprocess.run(
            [
                "notify-send",
                "Restic Cloud Backup",
                "Backup completed with warnings (some source files unreadable; exit code 3).",
                "-a",
                "Noctalia",
            ],
            check=False,
            capture_output=True,
        )
        try:
            cmd_fetch_snapshots(emit_stdout=False)
        except Exception:
            pass
    else:
        alert_body = clean_error if clean_error else f"Backup failed (exit code {exit_code})! Check journal logs."
        subprocess.run(
            [
                "notify-send",
                "Restic Cloud Backup",
                alert_body,
                "-u",
                "critical",
                "-a",
                "Noctalia",
            ],
            check=False,
            capture_output=True,
        )


def cmd_install():
    """Generate runner script and systemd units from current configuration."""
    try:
        cfg = load_config(strict=True)
        generate_runner_script(cfg)
        generate_systemd_units(cfg)
        print(json.dumps({
            "ok": True,
            "message": "Runner script and systemd units generated and enabled successfully.",
            "runner": RUNNER_SCRIPT,
            "service": SERVICE_FILE,
            "timer": TIMER_FILE,
        }))
        return True
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return False


def cmd_fetch_stats(emit_stdout=True):
    """Fetch deduplicated repository size stats and cache locally."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cfg = load_config()
    repo = cfg.get("repository", "")
    pwd_cmd = cfg.get("password_command", "")

    cmd = [
        "restic", "stats",
        "--mode", "raw-data",
        "-r", repo,
        "--password-command", pwd_cmd,
        "--json",
    ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode == 0:
            data = json.loads(res.stdout) or {}
            if not isinstance(data, dict):
                raise ValueError("Unexpected non-object JSON from restic stats")
            data["cached_at"] = int(time.time())
            _atomic_write(STATS_CACHE, json.dumps(data, indent=2) + "\n", mode=0o600)
            if emit_stdout:
                print(json.dumps({"ok": True, "stats": data}))
            return True
        if emit_stdout:
            err = res.stderr.strip() or f"restic stats exited with code {res.returncode}"
            print(json.dumps({"ok": False, "error": err}))
        return False
    except Exception as e:
        if emit_stdout:
            print(json.dumps({"ok": False, "error": str(e)}))
        return False


def cmd_fetch_snapshots(emit_stdout=True):
    """Fetch snapshots JSON from restic and cache locally."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cfg = load_config()
    repo = cfg.get("repository", "")
    pwd_cmd = cfg.get("password_command", "")

    cmd = [
        "restic", "snapshots",
        "-r", repo,
        "--password-command", pwd_cmd,
        "--json",
    ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode == 0:
            data = json.loads(res.stdout) or []
            if not isinstance(data, list):
                raise ValueError("Unexpected non-list JSON from restic snapshots")
            _atomic_write(SNAPSHOTS_CACHE, json.dumps(data, indent=2) + "\n", mode=0o600)
            cmd_fetch_stats(emit_stdout=False)
            if emit_stdout:
                print(json.dumps({"ok": True, "count": len(data), "cached_at": int(time.time())}))
            return True
        if emit_stdout:
            err = res.stderr.strip() or f"restic snapshots exited with code {res.returncode}"
            print(json.dumps({"ok": False, "error": err}))
        return False
    except Exception as e:
        if emit_stdout:
            print(json.dumps({"ok": False, "error": str(e)}))
        return False


def cmd_restore(snapshot_id, include_path=""):
    """Restore a snapshot (or filtered path) non-destructively into ~/Restored/<timestamp>-<id>/."""
    snapshot_id = (snapshot_id or "").strip()
    if not snapshot_id or not SNAPSHOT_ID_RE.match(snapshot_id):
        print(json.dumps({"ok": False, "error": "Invalid or missing snapshot ID"}))
        return False

    include_clean = (include_path or "").strip()
    if include_clean:
        try:
            _require_single_line(include_clean, "include_path")
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return False

    cfg = load_config()
    repo = cfg.get("repository", "")
    pwd_cmd = cfg.get("password_command", "")

    timestamp_str = time.strftime("%Y-%m-%d-%H%M%S")
    base_dir = os.path.expanduser(f"~/Restored/{timestamp_str}-{snapshot_id[:8]}")
    target_dir = base_dir
    suffix = 1
    while os.path.exists(target_dir):
        target_dir = f"{base_dir}-{suffix}"
        suffix += 1
    os.makedirs(target_dir, exist_ok=True)

    cmd = [
        "restic", "restore", snapshot_id,
        "--target", target_dir,
        "-r", repo,
        "--password-command", pwd_cmd,
    ]
    if include_clean:
        cmd.extend(["--include", os.path.expanduser(include_clean)])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0:
            payload = {
                "ok": True,
                "snapshot_id": snapshot_id,
                "target": target_dir,
                "message": f"Snapshot #{snapshot_id[:8]} restored safely to {target_dir}",
            }
            if include_clean:
                payload["include"] = include_clean
            print(json.dumps(payload))
            return True
        err = res.stderr.strip() or f"restic restore exited with code {res.returncode}"
        print(json.dumps({"ok": False, "error": err}))
        return False
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return False


def cmd_check_lock():
    """Query the repository directly for active restic lock files."""
    cfg = load_config()
    repo = cfg.get("repository", "")
    pwd_cmd = cfg.get("password_command", "")
    cmd = ["restic", "list", "locks", "-r", repo, "--password-command", pwd_cmd]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            err = res.stderr.strip() or f"restic list locks exited with code {res.returncode}"
            print(json.dumps({"ok": False, "locked": False, "error": err}))
            return False
        locks = [
            line.strip()
            for line in res.stdout.splitlines()
            if line.strip() and not line.startswith("repository ")
        ]
        is_locked = len(locks) > 0
        print(json.dumps({"ok": True, "locked": is_locked, "locks": locks}))
        return True
    except Exception as e:
        print(json.dumps({"ok": False, "locked": False, "error": str(e)}))
        return False


def cmd_unlock():
    """Remove stale repository locks using the configured repository."""
    cfg = load_config()
    repo = cfg.get("repository", "")
    pwd_cmd = cfg.get("password_command", "")
    cmd = ["restic", "unlock", "-r", repo, "--password-command", pwd_cmd]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode == 0:
            print(json.dumps({"ok": True, "message": "Repository unlocked successfully!"}))
            return True
        err = res.stderr.strip() or f"restic unlock exited with code {res.returncode}"
        print(json.dumps({"ok": False, "error": err}))
        return False
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return False


def cmd_prune():
    """Apply configured retention policy and prune unreferenced data."""
    cfg = load_config()
    repo = cfg.get("repository", "")
    pwd_cmd = cfg.get("password_command", "")
    ret = cfg["retention"]

    cmd = [
        "restic", "forget",
        "--retry-lock", "30s",
        "-r", repo,
        "--password-command", pwd_cmd,
        "--keep-daily", str(ret["keep_daily"]),
        "--keep-weekly", str(ret["keep_weekly"]),
        "--keep-monthly", str(ret["keep_monthly"]),
        "--prune",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0:
            cmd_fetch_snapshots(emit_stdout=False)
            print(json.dumps({"ok": True, "message": "Pruning finished successfully."}))
            return True
        err = res.stderr.strip() or f"restic forget --prune exited with code {res.returncode}"
        print(json.dumps({"ok": False, "error": err}))
        return False
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return False


def cmd_status():
    """Read local status.json if present."""
    if os.path.isfile(STATUS_FILE):
        try:
            with open(STATUS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data["ok"] = True
                print(json.dumps(data))
                return True
        except Exception:
            pass
    print(json.dumps({"ok": False, "error": "No status file found"}))
    return False


def cmd_get_config():
    """Print current configuration JSON."""
    cfg = load_config()
    print(json.dumps(cfg))
    return True


def cmd_set_config(raw_json):
    """Validate, persist, and apply new configuration and systemd units."""
    try:
        data = json.loads(raw_json)
        normalized = validate_and_normalize_config(data)
        save_config(normalized)
        generate_runner_script(normalized)
        generate_systemd_units(normalized)
        print(json.dumps({
            "ok": True,
            "message": "Configuration updated and systemd units re-applied.",
        }))
        return True
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        print(json.dumps({"ok": False, "error": f"systemctl failed: {err}"}))
        return False
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return False


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "Missing command argument"}))
        sys.exit(1)

    subcmd = sys.argv[1]
    ok = True
    if subcmd == "install":
        ok = cmd_install()
    elif subcmd == "preflight":
        cmd_preflight(plain="--plain" in sys.argv[2:])
    elif subcmd == "record-status":
        code = sys.argv[2] if len(sys.argv) > 2 else "0"
        err_msg = sys.argv[3] if len(sys.argv) > 3 else ""
        cmd_record_status(code, err_msg)
    elif subcmd == "fetch-snapshots":
        ok = cmd_fetch_snapshots()
    elif subcmd == "fetch-stats":
        ok = cmd_fetch_stats()
    elif subcmd == "restore":
        sid = sys.argv[2] if len(sys.argv) > 2 else ""
        include_path = sys.argv[3] if len(sys.argv) > 3 else ""
        ok = cmd_restore(sid, include_path)
    elif subcmd == "check-lock":
        ok = cmd_check_lock()
    elif subcmd == "unlock":
        ok = cmd_unlock()
    elif subcmd == "prune":
        ok = cmd_prune()
    elif subcmd == "status":
        ok = cmd_status()
    elif subcmd == "get-config":
        ok = cmd_get_config()
    elif subcmd == "set-config":
        raw = sys.argv[2] if len(sys.argv) > 2 else "{}"
        ok = cmd_set_config(raw)
    else:
        print(json.dumps({"ok": False, "error": f"Unknown command '{subcmd}'"}))
        sys.exit(1)

    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
