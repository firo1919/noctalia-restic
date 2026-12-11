import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANAGE_SCRIPT = os.path.join(REPO_DIR, "manage_restic.py")


class TestStaticFiles(unittest.TestCase):
    def test_toml_and_json_valid(self):
        with open(os.path.join(REPO_DIR, "plugin.toml"), "rb") as f:
            toml_data = tomllib.load(f)
        self.assertEqual(toml_data["id"], "firo1919/restic")
        setting_keys = [s["key"] for s in toml_data.get("setting", [])]
        self.assertNotIn("repository", setting_keys)
        self.assertNotIn("password_command", setting_keys)

        with open(os.path.join(REPO_DIR, "translations", "en.json"), encoding="utf-8") as f:
            tr_data = json.load(f)

        for filename in ("panel.luau", "widget.luau"):
            with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
                src = f.read()
            keys = re.findall(r'(?:noctalia\.)?tr\("([^"]+)"', src)
            self.assertGreater(len(keys), 0, f"Expected tr keys in {filename}")
            for key in keys:
                cur = tr_data
                for part in key.split("."):
                    self.assertIn(part, cur, f"Missing translation key '{key}' from {filename}")
                    cur = cur[part]
                self.assertIsInstance(cur, str)

    def test_luau_syntax_and_mock_runtime(self):
        luac = shutil.which("luac")
        lua = shutil.which("lua")
        if not luac or not lua:
            self.skipTest("luac/lua not installed in PATH")

        harness = r'''
local lastRendered = nil
local lastTooltip = nil
local lastGlyph = nil
local lastColor = nil
local asyncCalls = {}
local nowTs = os.time()
local mockFiles = {
  ["~/.local/state/noctalia-restic/status.json"] = string.format('{"last_backup_epoch": %d, "last_backup_time": "2026-12-11 14:00:00", "status": "success"}', nowTs),
  ["~/.config/noctalia-restic/config.json"] = '{"repository": "repo1", "password_command": "cmd1", "sources": ["~/Personal"], "excludes": ["**/.cache"], "schedule": {"preset": "twice_daily"}, "retention": {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6, "auto_prune": true}}',
  ["~/.cache/noctalia-restic/snapshots.json"] = '[{"id":"1234567890","short_id":"12345678","time":"2026-12-11T14:00:00Z","paths":["~/Personal"],"summary":{"total_bytes_processed":1048576,"total_files_processed":42}},{"id":"abcdef1234","short_id":"abcdef12","time":"2026-12-11T15:00:00Z","paths":["~/Personal"],"summary":{"total_bytes_processed":2097152,"total_files_processed":50}}]',
  ["~/.cache/noctalia-restic/stats.json"] = '{"total_size": 524288}',
}
noctalia = {
  getConfig = function(k)
    if k == "enable_prune_action" then return true end
    if k == "show_status_text" then return true end
    if k == "poll_interval_seconds" then return 6 end
    if k == "stale_hours" then return 48 end
    return nil
  end,
  tr = function(k) return k end,
  pluginDir = function() return os.getenv("REPO_DIR") or "." end,
  expandPath = function(p) return p end,
  readFile = function(p) return mockFiles[p] end,
  notify = function() end,
  notifyError = function() end,
  togglePanel = function() end,
  setUpdateInterval = function() end,
  string = { trim = function(s) return s:match("^%s*(.-)%s*$") end },
  json = {
    decode = function(s)
      if s:find("last_backup_epoch") then
        return { last_backup_epoch = nowTs - (72 * 3600), last_backup_time = "2026-12-08 14:00:00", status = "warning", repository = "repo1", last_error = "" }
      elseif s:find("total_size") then
        return { total_size = 524288 }
      elseif s:find("password_command") then
        return { repository = "repo1", password_command = "cmd1", sources = {"~/Personal"}, excludes = {"**/.cache"}, schedule = { preset = "twice_daily" }, retention = { keep_daily = 7, keep_weekly = 4, keep_monthly = 6, auto_prune = true } }
      elseif s:find("short_id") then
        return {
          { id = "1234567890", short_id = "12345678", time = "2026-12-11T14:00:00Z", paths = {"~/Personal"}, summary = { total_bytes_processed = 1048576, total_files_processed = 42 } },
          { id = "abcdef1234", short_id = "abcdef12", time = "2026-12-11T15:00:00Z", paths = {"~/Personal"}, summary = { total_bytes_processed = 2097152, total_files_processed = 50 } },
        }
      elseif s:find("locked") then
        return { ok = true, locked = true }
      elseif s:find("ok") then
        return { ok = true, message = "ok", count = 2 }
      end
      return {}
    end,
    encode = function(_) return "{}" end,
  },
  runAsync = function(cmd, cb)
    table.insert(asyncCalls, cmd)
    if cb then
      if cmd:find("is%-active") then
        cb({ stdout = "inactive\n", exitCode = 3 })
      elseif cmd:find("journalctl") then
        cb({ stdout = "Dec 11 14:00:00 host restic[1]: ok\n", exitCode = 0 })
      elseif cmd:find("check%-lock") then
        cb({ stdout = '{"ok":true,"locked":true}', exitCode = 0 })
      else
        cb({ stdout = '{"ok":true,"message":"ok"}', exitCode = 0 })
      end
    end
  end,
}
local mk = function(kind) return function(props, children) return { kind = kind, props = props, children = children } end end
ui = { row = mk("row"), column = mk("column"), label = mk("label"), button = mk("button"), glyph = mk("glyph"), separator = mk("separator"), scroll = mk("scroll"), graph = mk("graph"), input = mk("input") }
panel = { render = function(tree) lastRendered = tree end }
barWidget = {
  setGlyph = function(g) lastGlyph = g end,
  setGlyphColor = function(c) lastColor = c end,
  setText = function() end,
  setTooltip = function(t) lastTooltip = t end,
}
'''
        post_widget = r'''
update()
assert(lastGlyph == "alert-triangle", "Expected stale/warning glyph")
onClick()
'''
        post_panel = r'''
onOpen({})
for i = 1, 5 do update() end
local function clickAll(node)
  if type(node) ~= "table" then return end
  if node.kind == "button" and node.props and node.props.onClick then
    node.props.onClick()
  end
  if node.children then
    for _, c in ipairs(node.children) do clickAll(c) end
  end
end
clickAll(lastRendered)
onClose()
'''
        env = os.environ.copy()
        env["REPO_DIR"] = REPO_DIR
        for fname, post in [("widget.luau", post_widget), ("panel.luau", post_panel)]:
            with open(os.path.join(REPO_DIR, fname), encoding="utf-8") as f:
                src = f.read()
            src_lua = re.sub(r"(\b[\w\.]+)\s*\+=\s*", r"\1 = \1 + ", src)
            syn = subprocess.run([luac, "-p", "-"], input=src_lua, text=True, capture_output=True)
            self.assertEqual(syn.returncode, 0, f"{fname} syntax failed: {syn.stderr}")
            run = subprocess.run([lua, "-"], input=harness + "\n" + src_lua + "\n" + post, env=env, text=True, capture_output=True)
            self.assertEqual(run.returncode, 0, f"{fname} mock runtime failed: {run.stderr}")


class TestManageResticIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.bin_dir = os.path.join(self.tmp.name, "bin")
        self.state_dir = os.path.join(self.tmp.name, "stub_state")
        os.makedirs(self.home, exist_ok=True)
        os.makedirs(self.bin_dir, exist_ok=True)
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(os.path.join(self.home, "Personal"), exist_ok=True)

        self.env = os.environ.copy()
        self.env["HOME"] = self.home
        self.env["PATH"] = f"{self.bin_dir}:{self.env['PATH']}"
        self.env["STUB_STATE_DIR"] = self.state_dir

        self._write_stub("systemctl", """#!/usr/bin/env bash
echo "$@" >> "$STUB_STATE_DIR/systemctl.log"
exit 0
""")
        self._write_stub("notify-send", """#!/usr/bin/env bash
echo "$@" >> "$STUB_STATE_DIR/notify.log"
exit 0
""")
        self._write_stub("rbw", """#!/usr/bin/env bash
if [ "${RBW_FAIL:-0}" -ne 0 ]; then
  echo "vault is locked" >&2
  exit 1
fi
echo "dummy-secret"
exit 0
""")
        self._write_stub("restic", """#!/usr/bin/env bash
echo "$@" >> "$STUB_STATE_DIR/restic.log"
sub="${1:-}"
case "$sub" in
  backup)
    if [ "${RESTIC_BACKUP_SLEEP:-0}" != "0" ]; then
      sleep "$RESTIC_BACKUP_SLEEP"
    fi
    exit "${RESTIC_BACKUP_RC:-0}"
    ;;
  forget)
    exit "${RESTIC_FORGET_RC:-0}"
    ;;
  snapshots)
    if [ "${RESTIC_SNAPSHOTS_RC:-0}" -ne 0 ]; then
      echo "snapshots error" >&2
      exit "$RESTIC_SNAPSHOTS_RC"
    fi
    if [ -n "${RESTIC_SNAPSHOTS_OUT:-}" ]; then
      printf '%s\\n' "$RESTIC_SNAPSHOTS_OUT"
    else
      cat <<'EOF'
[{"id":"abcdef1234567890","short_id":"abcdef12","time":"2026-01-01T00:00:00Z","paths":["/tmp"]}]
EOF
    fi
    exit 0
    ;;
  stats)
    if [ "${RESTIC_STATS_RC:-0}" -ne 0 ]; then
      echo "stats error" >&2
      exit "$RESTIC_STATS_RC"
    fi
    echo '{"total_size":4096,"snapshots_count":1}'
    exit 0
    ;;
  list)
    if [ "${RESTIC_LOCKS_RC:-0}" -ne 0 ]; then
      echo "lock list error" >&2
      exit "$RESTIC_LOCKS_RC"
    fi
    printf '%s' "${RESTIC_LOCKS_OUT:-}"
    exit 0
    ;;
  unlock)
    exit "${RESTIC_UNLOCK_RC:-0}"
    ;;
  restore)
    exit "${RESTIC_RESTORE_RC:-0}"
    ;;
esac
exit 0
""")

    def tearDown(self):
        self.tmp.cleanup()

    def _write_stub(self, name, content):
        p = os.path.join(self.bin_dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(p, 0o755)

    def _run(self, args, extra_env=None):
        env = self.env.copy()
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, MANAGE_SCRIPT, *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_install_permissions_and_systemd_verify(self):
        res = self._run(["install"])
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])

        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")
        cfg = os.path.join(self.home, ".config/noctalia-restic/config.json")
        svc = os.path.join(self.home, ".config/systemd/user/noctalia-restic.service")
        tmr = os.path.join(self.home, ".config/systemd/user/noctalia-restic.timer")

        self.assertEqual(stat.S_IMODE(os.stat(runner).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)
        with open(svc, encoding="utf-8") as f:
            svc_txt = f.read()
        self.assertIn("SuccessExitStatus=3", svc_txt)

        sa = shutil.which("systemd-analyze")
        if sa:
            v = subprocess.run([sa, "verify", svc, tmr], capture_output=True, text=True)
            self.assertNotIn("Failed to parse", v.stderr)
            self.assertNotIn("Unknown section", v.stderr)

    def test_runner_records_backup_failure_and_skips_forget(self):
        self._run(["install"])
        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")

        env = self.env.copy()
        env["RESTIC_BACKUP_RC"] = "1"
        run_res = subprocess.run([runner], env=env, capture_output=True, text=True)
        self.assertEqual(run_res.returncode, 1)

        with open(os.path.join(self.home, ".local/state/noctalia-restic/status.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["exit_code"], 1)

        with open(os.path.join(self.state_dir, "restic.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("backup --retry-lock 2m", log)
        self.assertNotIn("forget ", log)

    def test_runner_handles_exit_code_3_warning(self):
        self._run(["install"])
        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")

        env = self.env.copy()
        env["RESTIC_BACKUP_RC"] = "3"
        run_res = subprocess.run([runner], env=env, capture_output=True, text=True)
        self.assertEqual(run_res.returncode, 3)

        with open(os.path.join(self.home, ".local/state/noctalia-restic/status.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["status"], "warning")
        self.assertEqual(st["exit_code"], 3)
        self.assertTrue(os.path.isfile(os.path.join(self.home, ".cache/noctalia-restic/snapshots.json")))

        with open(os.path.join(self.state_dir, "restic.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("forget --retry-lock 2m", log)

    def test_runner_records_forget_failure(self):
        self._run(["install"])
        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")

        env = self.env.copy()
        env["RESTIC_BACKUP_RC"] = "0"
        env["RESTIC_FORGET_RC"] = "2"
        run_res = subprocess.run([runner], env=env, capture_output=True, text=True)
        self.assertEqual(run_res.returncode, 2)

        with open(os.path.join(self.home, ".local/state/noctalia-restic/status.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["exit_code"], 2)

    def test_runner_success_stats_and_quiet_snapshot_refresh(self):
        self._run(["install"])
        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")

        run_res = subprocess.run([runner], env=self.env, capture_output=True, text=True)
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        self.assertNotIn('"cached_at"', run_res.stdout)

        with open(os.path.join(self.home, ".local/state/noctalia-restic/status.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["status"], "success")
        self.assertEqual(st["exit_code"], 0)
        self.assertEqual(st["last_error"], "")
        self.assertTrue(os.path.isfile(os.path.join(self.home, ".cache/noctalia-restic/snapshots.json")))

        stats_file = os.path.join(self.home, ".cache/noctalia-restic/stats.json")
        self.assertTrue(os.path.isfile(stats_file))
        with open(stats_file, encoding="utf-8") as f:
            stats = json.load(f)
        self.assertEqual(stats["total_size"], 4096)

    def test_runner_preflight_locked_password_provider(self):
        self._run(["install"])
        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")

        env = self.env.copy()
        env["RBW_FAIL"] = "1"
        run_res = subprocess.run([runner], env=env, capture_output=True, text=True)
        self.assertEqual(run_res.returncode, 1)

        with open(os.path.join(self.home, ".local/state/noctalia-restic/status.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["status"], "failed")
        self.assertIn("Password command failed", st["last_error"])
        self.assertNotIn("dummy-secret", st["last_error"])

    def test_runner_flock_prevents_concurrent_runs(self):
        if not shutil.which("flock"):
            self.skipTest("flock not installed")
        self._run(["install"])
        runner = os.path.join(self.home, ".local/share/noctalia-restic/runner.sh")

        env = self.env.copy()
        env["RESTIC_BACKUP_SLEEP"] = "2"
        p1 = subprocess.Popen([runner], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.4)
            p2 = subprocess.run([runner], env=env, capture_output=True, text=True)
            self.assertEqual(p2.returncode, 1)
            self.assertIn("already running", p2.stderr)
        finally:
            p1.communicate(timeout=10)

    def test_corrupt_config_is_not_overwritten(self):
        cfg_dir = os.path.join(self.home, ".config/noctalia-restic")
        os.makedirs(cfg_dir, exist_ok=True)
        cfg_file = os.path.join(cfg_dir, "config.json")
        corrupt = '{"repository": "custom-repo", broken'
        with open(cfg_file, "w", encoding="utf-8") as f:
            f.write(corrupt)

        res = self._run(["get-config"])
        self.assertEqual(res.returncode, 0)
        with open(cfg_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), corrupt)

    def test_set_config_validation_and_presets(self):
        bad_cal = json.dumps({
            "repository": "repo",
            "password_command": "cmd",
            "sources": ["~/Personal"],
            "schedule": {"preset": "custom", "on_calendar": "daily\nExecStart=/bin/evil"},
        })
        res = self._run(["set-config", bad_cal])
        self.assertEqual(res.returncode, 1)
        self.assertFalse(json.loads(res.stdout)["ok"])

        bad_ret = json.dumps({
            "repository": "repo",
            "password_command": "cmd",
            "sources": ["~/Personal"],
            "retention": {"keep_daily": "7; rm -rf /"},
        })
        res = self._run(["set-config", bad_ret])
        self.assertEqual(res.returncode, 1)
        self.assertFalse(json.loads(res.stdout)["ok"])

        good = json.dumps({
            "repository": "/tmp/my-repo",
            "password_command": "rbw get restic-pass",
            "sources": ["~/Personal"],
            "schedule": {"preset": "twice_daily", "on_calendar": "ignored"},
            "retention": {"keep_daily": 10, "keep_weekly": 3, "keep_monthly": 2, "auto_prune": True},
        })
        res = self._run(["set-config", good])
        self.assertEqual(res.returncode, 0)
        self.assertTrue(json.loads(res.stdout)["ok"])

        cfg = json.loads(self._run(["get-config"]).stdout)
        self.assertEqual(cfg["schedule"]["on_calendar"], "*-*-* 03,15:00:00")
        self.assertEqual(cfg["retention"]["keep_daily"], 10)

    def test_check_lock_unlock_prune_and_cli_exit_codes(self):
        self._run(["install"])
        res = self._run(["check-lock"], {"RESTIC_LOCKS_OUT": "repository abc opened\nlock123456\n"})
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["locked"])
        self.assertEqual(data["locks"], ["lock123456"])

        res = self._run(["check-lock"], {"RESTIC_LOCKS_OUT": ""})
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertFalse(data["locked"])

        res = self._run(["check-lock"], {"RESTIC_LOCKS_RC": "1"})
        self.assertEqual(res.returncode, 1)
        self.assertFalse(json.loads(res.stdout)["ok"])

        res = self._run(["status"])
        self.assertEqual(res.returncode, 1)

        res = self._run(["unlock"])
        self.assertEqual(res.returncode, 0)
        self.assertTrue(json.loads(res.stdout)["ok"])

        self._run(["set-config", json.dumps({
            "repository": "/tmp/r",
            "password_command": "rbw get restic-pass",
            "sources": ["~/Personal"],
            "retention": {"keep_daily": 5, "keep_weekly": 2, "keep_monthly": 1, "auto_prune": False},
        })])
        res = self._run(["prune"])
        self.assertEqual(res.returncode, 0)
        self.assertTrue(json.loads(res.stdout)["ok"])
        with open(os.path.join(self.state_dir, "restic.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("--keep-daily 5 --keep-weekly 2 --keep-monthly 1 --prune", log)

    def test_restore_validation_selective_include_and_unique_dirs(self):
        self._run(["install"])
        bad = self._run(["restore", "--evil"])
        self.assertEqual(bad.returncode, 1)
        self.assertFalse(json.loads(bad.stdout)["ok"])

        r1 = json.loads(self._run(["restore", "abcdef12", "~/Personal/notes"]).stdout)
        r2 = json.loads(self._run(["restore", "abcdef12"]).stdout)
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertEqual(r1["include"], "~/Personal/notes")
        self.assertNotEqual(r1["target"], r2["target"])

        with open(os.path.join(self.state_dir, "restic.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertIn(f"--include {os.path.join(self.home, 'Personal/notes')}", log)

    def test_fetch_snapshots_null_json_and_fetch_stats(self):
        self._run(["install"])
        res = json.loads(self._run(["fetch-snapshots"], {"RESTIC_SNAPSHOTS_OUT": "null"}).stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 0)

        st_res = self._run(["fetch-stats"])
        self.assertEqual(st_res.returncode, 0)
        self.assertEqual(json.loads(st_res.stdout)["stats"]["total_size"], 4096)


if __name__ == "__main__":
    unittest.main(verbosity=2)
