#!/usr/bin/env python3
import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zed_agent_bridge as zab  # noqa: E402

_MODULE_ENV = {}
_MODULE_TMP = None


def setUpModule():
    """Point the code's fallback state dir and every tmux socket at a throwaway dir."""
    global _MODULE_TMP
    _MODULE_TMP = tempfile.mkdtemp(prefix="zed-agent-bridge-test-")
    for key, sub in (("XDG_STATE_HOME", "state"), ("TMUX_TMPDIR", "tmux")):
        path = os.path.join(_MODULE_TMP, sub)
        os.makedirs(path)  # tmux ignores a TMUX_TMPDIR that does not exist
        _MODULE_ENV[key] = os.environ.get(key)
        os.environ[key] = path


def tearDownModule():
    sock_dir = os.path.join(os.environ.get("TMUX_TMPDIR", ""), f"tmux-{os.getuid()}")
    if os.path.isdir(sock_dir):
        for name in sorted(os.listdir(sock_dir)):
            try:
                subprocess.run(
                    ["tmux", "-L", name, "kill-server"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError:
                break
    for key, old in _MODULE_ENV.items():
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old
    _MODULE_ENV.clear()
    if _MODULE_TMP:
        shutil.rmtree(_MODULE_TMP, ignore_errors=True)


class TmpHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        env = {
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_DATA_HOME": str(self.root / ".local/share"),
        }
        self._env = mock.patch.dict(os.environ, env)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def log_text(self):
        path = zab.state_dir() / "bridge.log"
        return path.read_text() if path.exists() else ""


class StateTest(TmpHome):
    def test_roundtrip(self):
        before = time.time()
        zab.write_state("t1", "claude", "s1")
        self.assertTrue((self.root / "state/icedos/zed-agent-bridge/t1.json").exists())
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("claude", "s1"))
        self.assertGreaterEqual(record["launched_at"], before)
        self.assertLessEqual(record["launched_at"], time.time())

    def test_a_new_record_is_stamped_with_a_launch_time(self):
        # Without one a recover cannot bound its locator search, so it would adopt another thread's.
        zab.write_state("t1", "claude", None)
        self.assertIsInstance(zab.read_state("t1")["launched_at"], float)

    def test_a_later_write_keeps_the_stored_launch_time_and_cwd(self):
        zab.write_state("t1", "claude", "s1", launched_at=100.0, cwd="/launched")
        zab.write_state("t1", "claude", "s2")
        record = zab.read_state("t1")
        self.assertEqual((record["session_id"], record["launched_at"]), ("s2", 100.0))
        self.assertEqual(record["cwd"], "/launched")

    def test_missing_state_is_none(self):
        self.assertIsNone(zab.read_state("nope"))

    def test_claimed_by_other(self):
        zab.write_state("t1", "pi-agent", "s1")
        self.assertTrue(zab.claimed_by_other("s1", "t2"))
        self.assertFalse(zab.claimed_by_other("s1", "t1"))
        self.assertFalse(zab.claimed_by_other("s2", "t2"))

    def test_missing_session_id_claims_nothing(self):
        zab.write_state("t1", "pi-agent", None)
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("pi-agent", None))
        self.assertFalse(zab.claimed_by_other(None, "t2"))
        self.assertFalse(zab.claimed_by_other("s2", "t2"))

    def test_migrates_legacy_state_dir(self):
        legacy = self.root / "state/zed-agent-bridge"
        legacy.mkdir(parents=True)
        (legacy / "t0.json").write_text('{"agent": "claude", "session_id": "s0"}')
        self.assertEqual(zab.read_state("t0"), {"agent": "claude", "session_id": "s0"})
        new_dir = self.root / "state/icedos/zed-agent-bridge"
        self.assertTrue((new_dir / "t0.json").exists())
        self.assertFalse(legacy.exists())

    def test_both_dirs_exist_merges_and_removes_legacy(self):
        legacy = self.root / "state/zed-agent-bridge"
        new_dir = self.root / "state/icedos/zed-agent-bridge"
        legacy.mkdir(parents=True)
        new_dir.mkdir(parents=True)
        (legacy / "t_only.json").write_text('{"agent": "claude", "session_id": "s_only"}')
        (new_dir / "t_older.json").write_text('{"agent": "old", "session_id": "s_old"}')
        (legacy / "t_older.json").write_text('{"agent": "new", "session_id": "s_new"}')
        now = time.time()
        os.utime(new_dir / "t_older.json", (now - 100, now - 100))
        os.utime(legacy / "t_older.json", (now, now))
        (new_dir / "t_newer.json").write_text('{"agent": "keep", "session_id": "s_keep"}')
        (legacy / "t_newer.json").write_text('{"agent": "drop", "session_id": "s_drop"}')
        os.utime(new_dir / "t_newer.json", (now, now))
        os.utime(legacy / "t_newer.json", (now - 100, now - 100))

        zab.state_dir()
        self.assertEqual(zab.read_state("t_only"), {"agent": "claude", "session_id": "s_only"})
        self.assertEqual(zab.read_state("t_older"), {"agent": "new", "session_id": "s_new"})
        self.assertEqual(zab.read_state("t_newer"), {"agent": "keep", "session_id": "s_keep"})
        self.assertFalse(legacy.exists())


def make_zed_db(path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "create table sidebar_terminal_threads (terminal_id text primary key, title text not null)"
    )
    con.executemany("insert into sidebar_terminal_threads values (?, ?)", rows)
    con.commit()
    con.close()


def zed_db_exec(path, sql, params):
    con = sqlite3.connect(path)
    con.execute(sql, params)
    con.commit()
    con.close()


class ResolveTest(TmpHome):
    def setUp(self):
        super().setUp()
        self.db = str(self.root / "db.sqlite")
        make_zed_db(self.db, [("a", "✳ old"), ("b", "other")])

    def test_existing_thread_returns_previous_title(self):
        emit = lambda n: zed_db_exec(
            self.db, "update sidebar_terminal_threads set title=? where terminal_id='a'", (n,)
        )
        self.assertEqual(zab.resolve_local(self.db, emit, timeout=2), ("a", "✳ old"))

    def test_new_thread_has_no_previous_title(self):
        emit = lambda n: zed_db_exec(
            self.db, "insert into sidebar_terminal_threads values ('c', ?)", (n,)
        )
        self.assertEqual(zab.resolve_local(self.db, emit, timeout=2), ("c", None))

    def test_timeout_returns_none(self):
        self.assertIsNone(zab.resolve_local(self.db, lambda n: None, timeout=0.3))

    def test_remote_protocol_end_to_end(self):
        cfg = self.root / "cfg.json"
        cfg.write_text(json.dumps({"zedDb": self.db}))
        argv = [sys.executable, zab.__file__, "--config", str(cfg), "resolve", "--timeout", "2"]
        emit = lambda n: zed_db_exec(
            self.db, "update sidebar_terminal_threads set title=? where terminal_id='b'", (n,)
        )
        self.assertEqual(zab.resolve_remote(argv, emit, timeout=5), ("b", "other"))

    def test_remote_target(self):
        with mock.patch.dict(os.environ, {"SSH_CONNECTION": "100.1.2.3 5555 100.9.9.9 22", "USER": "ice"}):
            self.assertEqual(zab.remote_target({"remoteLookup": True, "sshTarget": ""}), "ice@100.1.2.3")
            self.assertEqual(zab.remote_target({"remoteLookup": True, "sshTarget": "me@host"}), "me@host")
            self.assertIsNone(zab.remote_target({"remoteLookup": False, "sshTarget": ""}))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(zab.remote_target({"remoteLookup": True, "sshTarget": ""}))


class LocatorTest(TmpHome):
    def _pi(self, sid, cwd, mtime):
        d = self.root / ".config/pi-agent/sessions" / f"--{cwd.strip('/')}--"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"2026-11-09T09-46-46-589Z_{sid}.jsonl"
        p.write_text(json.dumps({"type": "session", "id": sid, "cwd": cwd}) + "\n")
        os.utime(p, (mtime, mtime))

    def _claude(self, sid, cwd, mtime):
        d = self.root / ".claude/projects" / zab._claude_project_dir(cwd).name
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{sid}.jsonl"
        p.write_text("{}\n")
        os.utime(p, (mtime, mtime))

    def test_claude_exists(self):
        d = self.root / ".claude/projects/-home-x"
        d.mkdir(parents=True)
        (d / "s1.jsonl").write_text("{}\n")
        self.assertTrue(zab.LOCATORS["claude"]["exists"]("s1"))
        self.assertFalse(zab.LOCATORS["claude"]["exists"]("s2"))

    def test_claude_project_dir_matches_claudes_mangling(self):
        # Verified against a real ~/.claude/projects: every non-alphanumeric byte becomes "-".
        self.assertEqual(zab._claude_project_dir("/home/ice/Projects/icedos").name, "-home-ice-Projects-icedos")
        self.assertEqual(zab._claude_project_dir("/home/ice/.code/x").name, "-home-ice--code-x")
        self.assertEqual(zab._claude_project_dir("/mnt/games/ssd.2/x").name, "-mnt-games-ssd-2-x")

    def test_claude_latest_picks_newest_session_in_cwd_after_since(self):
        now = time.time()
        self._claude("s-old", "/w", now - 100)
        self._claude("s-new", "/w", now - 5)
        self._claude("s-other", "/p", now)
        self.assertEqual(zab.claude_latest("/w", now - 50), "s-new")
        self.assertEqual(zab.LOCATORS["claude"]["latest"], zab.claude_latest)
        self.assertIsNone(zab.claude_latest("/w", now + 10))
        self.assertIsNone(zab.claude_latest("/nowhere", now - 50))
        self.assertTrue(zab.LOCATORS["claude"]["exists"]("s-new"))

    def test_claude_latest_refuses_a_session_older_than_the_launch_time(self):
        now = time.time()
        self._claude("s-new", "/w", now - 5)
        self.assertIsNone(zab.claude_latest("/w", now - 4))

    def test_claude_locator_asks_for_no_launch_time_watcher(self):
        # The hook records what claude was given; a cwd and mtime guess could only flap the record.
        self.assertIsNone(zab.launch_watcher("claude"))
        self.assertIsNone(zab.launch_watcher("pi-agent"))
        self.assertIsNone(zab.launch_watcher(""))
        self.assertIsNone(zab.launch_watcher(None))

    def test_pi_latest_picks_newest_in_cwd_after_since(self):
        now = time.time()
        self._pi("old", "/p", now - 100)
        self._pi("new", "/p", now - 5)
        self._pi("newer-other-cwd", "/q", now)
        latest = zab.LOCATORS["pi-agent"]["latest"]
        self.assertEqual(latest("/p", now - 50), "new")
        self.assertIsNone(latest("/p", now + 10))
        self.assertTrue(zab.LOCATORS["pi-agent"]["exists"]("old"))

    def test_antigravity_latest(self):
        d = self.root / ".local/share/gemini/antigravity-cli"
        d.mkdir(parents=True)
        con = sqlite3.connect(d / "conversation_summaries.db")
        con.execute(
            "create table conversation_summaries (conversation_id text, workspace_uris text, last_modified_time datetime)"
        )
        fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + ".123456789+00:00"
        now = time.time()
        con.executemany(
            "insert into conversation_summaries values (?, ?, ?)",
            [
                ("c-old", '["file:///p"]', fmt(now - 100)),
                ("c-new", '["file:///p"]', fmt(now - 5)),
                ("c-other", '["file:///q"]', fmt(now)),
            ],
        )
        con.commit()
        con.close()
        self.assertEqual(zab.LOCATORS["antigravity"]["latest"]("/p", now - 50), "c-new")
        self.assertTrue(zab.LOCATORS["antigravity"]["exists"]("c-old"))
        self.assertFalse(zab.LOCATORS["antigravity"]["exists"]("nope"))

    def test_opencode_latest(self):
        d = self.root / ".local/share/opencode"
        self.assertFalse(zab.LOCATORS["opencode"]["exists"]("none"))
        self.assertIsNone(zab.LOCATORS["opencode"]["latest"]("/p", time.time()))

        d.mkdir(parents=True)
        con = sqlite3.connect(d / "opencode.db")
        con.execute(
            """create table session_v2 (
              id text primary key,
              project_id text not null,
              workspace_id text,
              parent_id text,
              fork_session_id text,
              fork_boundary text,
              slug text not null,
              directory text not null,
              path text,
              title text,
              version text not null,
              share_url text,
              summary_additions integer,
              summary_deletions integer,
              summary_files integer,
              summary_diffs text,
              metadata text,
              cost real default 0 not null,
              tokens_input integer default 0 not null,
              tokens_output integer default 0 not null,
              tokens_reasoning integer default 0 not null,
              tokens_cache_read integer default 0 not null,
              tokens_cache_write integer default 0 not null,
              revert text,
              permission text,
              agent text,
              model text,
              time_created integer not null,
              time_updated integer not null,
              time_busy integer,
              time_idle integer,
              time_viewed integer,
              idle_outcome text,
              time_compacting integer,
              time_archived integer,
              time_suspended integer,
              resume_attempts integer default 0 not null
            )"""
        )
        now = time.time()
        now_ms = int(now * 1000)
        insert_sql = (
            "insert into session_v2 (id, project_id, slug, directory, version, parent_id, time_created, time_updated) "
            "values (?, 'p1', 'slug', ?, '1.0', ?, ?, ?)"
        )
        con.executemany(
            insert_sql,
            [
                ("s-old", "/p", None, now_ms - 100000, now_ms - 100000),
                ("s-new", "/p", None, now_ms - 5000, now_ms - 5000),
                ("s-child", "/p", "s-new", now_ms - 1000, now_ms - 1000),
                ("s-other", "/q", None, now_ms, now_ms),
            ],
        )
        con.commit()
        con.close()
        self.assertEqual(zab.LOCATORS["opencode"]["latest"]("/p", now - 50), "s-new")
        self.assertIsNone(zab.LOCATORS["opencode"]["latest"]("/p", now + 10))
        self.assertIsNone(zab.LOCATORS["opencode"]["latest"]("/other", now - 50))
        self.assertTrue(zab.LOCATORS["opencode"]["exists"]("s-old"))
        self.assertTrue(zab.LOCATORS["opencode"]["exists"]("s-child"))
        self.assertFalse(zab.LOCATORS["opencode"]["exists"]("nope"))

    def test_opencode_account_sessions(self):
        accounts = self.root / "state/icedos/ai-accounts/opencode"
        now = time.time()
        for path, rows in (
            (self.root / ".local/share/opencode", [("s-main", now - 20)]),
            (accounts / "work", [("s-work", now - 5)]),
            (accounts / "home", [("s-home", now - 10)]),
            (accounts / "broken", None),
        ):
            path.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(path / "opencode.db")) as con, con:
                if rows is None:
                    con.execute("create table other (id)")
                    continue
                con.execute("create table session_v2 (id, directory, parent_id, time_created, time_updated)")
                con.executemany(
                    "insert into session_v2 values (?, '/p', null, ?2, ?2)",
                    [(sid, int(at * 1000)) for sid, at in rows],
                )
        locator = zab.LOCATORS["opencode"]
        self.assertEqual(locator["latest"]("/p", now - 50), "s-work")
        self.assertFalse(locator["exists"]("nope"))

        cfg = {"agents": {"opencode": {"command": ["opencode"], "resumeArgs": ["-s", "{id}"], "locator": "opencode"}}}
        for sid, account in (("s-main", "default"), ("s-work", "work"), ("s-home", "home")):
            state = {"agent": "opencode", "session_id": sid}
            plan = ("opencode", ["opencode", "-s", sid], sid, {"AI_ACCOUNT_OPENCODE": account})
            self.assertEqual(zab.plan_launch(cfg, state, zab.LOCATORS), plan)
            self.assertEqual(zab.plan_recover(cfg, state, zab.LOCATORS, "/p", "t1"), plan)

    def test_watch_once_records_unclaimed_session(self):
        zab.write_state("other", "pi-agent", "taken")
        latest = lambda cwd, since: "taken"
        self.assertIsNone(zab.watch_once("t1", "pi-agent", latest, "/p", 0, None))
        latest = lambda cwd, since: "mine"
        self.assertEqual(zab.watch_once("t1", "pi-agent", latest, "/p", 0, None), "mine")
        self.assertEqual(zab.read_state("t1")["session_id"], "mine")

    def test_watch_once_exact_answer_overrides_a_guessed_claim(self):
        zab.write_state("other", "antigravity", "conv-a")
        latest = lambda cwd, since: "conv-a"
        self.assertEqual(zab.watch_once("t1", "antigravity", latest, "/p", 0, None, exact=True), "conv-a")

    def _agy_tree(self, *ids):
        """Nested processes named agy, each holding antigravity-cli/presence/<id>.lock; returns the outer one."""
        agy = self.root / "bin" / "agy"
        agy.parent.mkdir()
        agy.symlink_to(sys.executable)
        presence = self.root / "antigravity-cli" / "presence"
        presence.mkdir(parents=True)
        prog = self.root / "fake_agy.py"
        prog.write_text(
            "import subprocess, sys, time\n"
            f"f = open({str(presence)!r} + '/' + sys.argv[1] + '.lock', 'w')\n"
            f"kid = subprocess.Popen([{str(agy)!r}, '-I', __file__, *sys.argv[2:]]) if sys.argv[2:] else None\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([str(agy), "-I", str(prog), *ids])
        self.addCleanup(lambda: (subprocess.run(["pkill", "-P", str(proc.pid)]), proc.kill(), proc.wait()))
        return proc

    def test_agy_owned_reads_the_outer_agy_presence_lock(self):
        launcher = subprocess.Popen(["sleep", "30"])  # stands in for a non-agy wrapper
        self.addCleanup(lambda: (launcher.kill(), launcher.wait()))
        proc = self._agy_tree("conv-thread", "conv-rlm-child")
        for _ in range(50):
            if zab.agy_owned(proc.pid) == "conv-thread":
                break
            time.sleep(0.1)
        self.assertEqual(zab.agy_owned(proc.pid), "conv-thread")
        self.assertEqual(zab.agy_owned(os.getpid()), "conv-thread")  # found below a non-agy root too
        self.assertIsNone(zab.agy_owned(launcher.pid))

    def test_agy_held_reads_proc_locks(self):
        presence = zab._agy_presence()
        presence.mkdir(parents=True)
        lock = presence / "c1.lock"
        lock.touch()
        ino = lock.stat().st_ino
        line = f"1: FLOCK  ADVISORY  WRITE 4242 fe:00:{ino} 0 EOF\n"
        with mock.patch.object(zab.Path, "read_text", return_value=line):
            self.assertTrue(zab.agy_held("c1"))
        with mock.patch.object(zab.Path, "read_text", return_value=""):
            self.assertFalse(zab.agy_held("c1"))
        self.assertFalse(zab.agy_held("missing"))


CFG = {
    "agents": {
        "claude": {"command": ["claude"], "resumeArgs": ["--resume", "{id}"], "locator": "claude"},
        "pi-agent": {"command": ["pi-agent"], "resumeArgs": ["--resume", "{id}"], "locator": "pi-agent"},
    },
}
FAKE_LOCATORS = {
    "claude": {"exists": lambda s: s == "alive", "latest": None},
    "pi-agent": {"exists": lambda s: s == "alive", "latest": None},
}
PICK_CLAUDE = lambda: ("claude", ["claude"], {})


class LaunchTest(TmpHome):
    def setUp(self):
        super().setUp()
        # A real watcher forks and polls; these tests are about the decision, not the watcher.
        self._watch = mock.patch.object(zab, "_spawn_watcher")
        self.spawn = self._watch.start()
        self.addCleanup(self._watch.stop)

    def test_no_state_asks_agent_launch(self):
        self.assertEqual(zab.plan_launch(CFG, None, FAKE_LOCATORS, PICK_CLAUDE), ("claude", ["claude"], None, {}))

    def test_state_resumes_recorded_agent_without_picker(self):
        state = {"agent": "pi-agent", "session_id": "alive"}
        picker = mock.Mock()
        self.assertEqual(
            zab.plan_launch(CFG, state, FAKE_LOCATORS, picker),
            ("pi-agent", ["pi-agent", "--resume", "alive"], "alive", {}),
        )
        picker.assert_not_called()

    def test_deleted_session_asks_agent_launch(self):
        state = {"agent": "pi-agent", "session_id": "gone"}
        self.assertEqual(zab.plan_launch(CFG, state, FAKE_LOCATORS, PICK_CLAUDE)[1], ["claude"])

    def test_missing_session_id_asks_agent_launch(self):
        state = {"agent": "claude", "session_id": None}
        self.assertEqual(zab.plan_launch(CFG, state, FAKE_LOCATORS, PICK_CLAUDE)[1], ["claude"])

    def test_unknown_agent_asks_agent_launch(self):
        state = {"agent": "removed", "session_id": "alive"}
        self.assertEqual(zab.plan_launch(CFG, state, FAKE_LOCATORS, PICK_CLAUDE)[1], ["claude"])

    def test_picker_cancelled_returns_none(self):
        self.assertEqual(zab.plan_launch(CFG, None, FAKE_LOCATORS, lambda: (None, None, {})), (None, None, None, {}))

    def test_agent_launch_choice_reads_print_output(self):
        env = {"AI_ACCOUNT_CLAUDE": "default"}
        out = mock.Mock(returncode=0, stdout=json.dumps({"agent": "claude", "argv": ["claude"], "env": env}))
        with mock.patch.object(zab.subprocess, "run", return_value=out) as run:
            self.assertEqual(zab.agent_launch_choice(), ("claude", ["claude"], env))
        self.assertEqual(run.call_args.args[0], ["agent-launch", "--print"])

    def test_agent_launch_choice_cancelled(self):
        with mock.patch.object(zab.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertEqual(zab.agent_launch_choice(), (None, None, {}))

    def test_launch_records_the_agent_before_it_starts(self):
        seen = []
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab.os, "execvpe", side_effect=lambda *a: seen.append(zab.read_state("t1"))):
            zab.cmd_launch(CFG, "/dummy/cfg.json")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["agent"], "claude")
        self.assertIsNone(seen[0]["session_id"])
        self.assertIsInstance(seen[0]["launched_at"], float)

    def test_a_resume_refreshes_the_launch_time_and_cwd(self):
        # A resume is a launch: recover bounds its search on the newest one, not the first.
        zab.write_state("t1", "claude", "alive", launched_at=100.0, cwd="/old")
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], "alive", {})), \
             mock.patch.object(zab.os, "execvpe"):
            zab.cmd_launch(CFG, "/dummy/cfg.json")
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("claude", "alive"))
        self.assertGreater(record["launched_at"], 100.0)
        self.assertLessEqual(record["launched_at"], time.time())
        self.assertEqual(record["cwd"], os.getcwd())

    def test_a_picker_launch_keeps_the_record_of_an_agent_the_config_dropped(self):
        # Today's deployed config has agents={}, so every launch picks and would otherwise wipe the
        # record. An agent missing from the config is a config problem, not a dead session.
        zab.write_state("t1", "removed", "stored", launched_at=100.0, cwd="/old")
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("pi-agent", ["pi-agent"], None, {})), \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            self.assertIsNone(zab.cmd_launch(CFG, "/dummy/cfg.json"))
        mock_exec.assert_called_once()
        self.assertEqual(mock_exec.call_args[0][1], ["pi-agent"])
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("removed", "stored"))
        self.assertGreater(record["launched_at"], 100.0)
        self.assertLessEqual(record["launched_at"], time.time())
        self.assertEqual(record["cwd"], os.getcwd())

    def test_a_picker_launch_drops_a_session_the_picker_declined(self):
        # claude is in the config, so the picker ran because that session is gone: record the pick.
        zab.write_state("t1", "claude", "gone", launched_at=100.0)
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("pi-agent", ["pi-agent"], None, {})), \
             mock.patch.object(zab.os, "execvpe"):
            zab.cmd_launch(CFG, "/dummy/cfg.json")
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("pi-agent", None))
        self.assertGreater(record["launched_at"], 100.0)

    def test_a_claude_launch_spawns_no_watcher(self):
        # The hook records the session claude was given; a cwd and mtime guess would only flap it.
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab.os, "execvpe"):
            zab.cmd_launch(CFG, "/dummy/cfg.json")
        self.spawn.assert_not_called()

    def test_a_pi_launch_spawns_no_watcher(self):
        # Two pi threads launched together in one cwd swapped sessions under the cwd and mtime guess.
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("pi-agent", ["pi-agent"], None, {})), \
             mock.patch.object(zab.os, "execvpe"):
            zab.cmd_launch(CFG, "/dummy/cfg.json")
        self.spawn.assert_not_called()


RECOVER_LOCATORS = {
    "claude": {"exists": lambda s: s == "alive", "latest": None},
    "pi-agent": {"exists": lambda s: s.startswith("found"), "latest": lambda cwd, since: "found-1"},
}


class RecoverTest(TmpHome):
    def plan(self, state, tid="t1", locators=None):
        return zab.plan_recover(CFG, state, locators or RECOVER_LOCATORS, "/w", tid)

    def test_resumes_a_live_saved_session(self):
        self.assertEqual(
            self.plan({"agent": "claude", "session_id": "alive"}),
            ("claude", ["claude", "--resume", "alive"], "alive", {}),
        )

    def test_falls_back_to_the_locator_when_the_saved_session_is_gone(self):
        self.assertEqual(
            self.plan({"agent": "pi-agent", "session_id": "dead", "launched_at": 100}),
            ("pi-agent", ["pi-agent", "--resume", "found-1"], "found-1", {}),
        )

    def test_locator_session_is_saved(self):
        self.plan({"agent": "pi-agent", "session_id": None, "launched_at": 100})
        self.assertEqual(
            zab.read_state("t1"), {"agent": "pi-agent", "session_id": "found-1", "launched_at": 100}
        )

    def test_ignores_a_locator_session_another_thread_claimed(self):
        zab.write_state("t2", "pi-agent", "found-1")
        self.assertIsNone(self.plan({"agent": "pi-agent", "session_id": None, "launched_at": 100}))

    def test_rejects_a_locator_session_that_does_not_exist(self):
        locators = {"pi-agent": {"exists": lambda s: False, "latest": lambda cwd, since: "found-1"}}
        state = {"agent": "pi-agent", "session_id": None, "launched_at": 100}
        self.assertIsNone(self.plan(state, locators=locators))

    def test_bounds_the_locator_search_at_the_launch_time(self):
        latest = mock.Mock(return_value=None)
        locators = {"pi-agent": {"exists": lambda s: True, "latest": latest}}
        state = {"agent": "pi-agent", "session_id": None, "launched_at": 123.5}
        self.assertIsNone(self.plan(state, locators=locators))
        latest.assert_called_once_with("/w", 123.5)

    def test_refuses_the_locator_without_a_launch_time(self):
        # Without a launch time the locator would adopt another thread's session.
        latest = mock.Mock(return_value="found-1")
        locators = {"pi-agent": {"exists": lambda s: True, "latest": latest}}
        self.assertIsNone(self.plan({"agent": "pi-agent", "session_id": None}, locators=locators))
        latest.assert_not_called()

    def test_uses_the_stored_launch_directory(self):
        # A panel can have moved since the launch; the session was written where the agent ran.
        latest = mock.Mock(return_value=None)
        locators = {"pi-agent": {"exists": lambda s: True, "latest": latest}}
        state = {"agent": "pi-agent", "session_id": None, "launched_at": 5.0, "cwd": "/launched"}
        self.assertIsNone(self.plan(state, locators=locators))
        latest.assert_called_once_with("/launched", 5.0)

    def test_adoption_keeps_the_stored_launch_directory(self):
        zab.write_state("t1", "pi-agent", None, launched_at=100.0, cwd="/launched")
        self.plan({"agent": "pi-agent", "session_id": None, "launched_at": 100.0, "cwd": "/launched"})
        record = zab.read_state("t1")
        self.assertEqual((record["session_id"], record["cwd"]), ("found-1", "/launched"))

    def test_refuses_another_threads_session_newer_than_a_stale_launch_time(self):
        # A launch time that is only ever written once goes stale; the claim check must still refuse
        # a session another thread started after it.
        zab.write_state("t1", "pi-agent", "dead", launched_at=100.0)
        zab.write_state("t2", "pi-agent", "found-1", launched_at=500.0)
        self.assertIsNone(self.plan({"agent": "pi-agent", "session_id": "dead", "launched_at": 100.0}))

    def test_gives_up_without_a_locator_session(self):
        self.assertIsNone(self.plan(None))
        self.assertIsNone(self.plan({"agent": "claude", "session_id": None}))
        self.assertIsNone(self.plan({"agent": "removed", "session_id": "alive"}))
        self.assertFalse((zab.state_dir() / "t1.json").exists())

    def test_without_a_thread_fails_without_a_picker(self):
        err = io.StringIO()
        with mock.patch.object(zab, "_resolve", return_value=None), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "agent_launch_choice") as picker, \
             mock.patch.object(zab.os, "execvpe") as mock_exec, \
             mock.patch.object(zab.sys, "stderr", err):
            rc = zab.cmd_launch(CFG, "/dummy/cfg.json", recover=True)
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue(), "zed-agent-launch: no Zed thread here; run recover in the agent's panel\n")
        picker.assert_not_called()
        mock_exec.assert_not_called()

    def test_without_a_session_fails_without_a_picker(self):
        err = io.StringIO()
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "LOCATORS", RECOVER_LOCATORS), \
             mock.patch.object(zab, "agent_launch_choice") as picker, \
             mock.patch.object(zab.os, "execvpe") as mock_exec, \
             mock.patch.object(zab.sys, "stderr", err):
            rc = zab.cmd_launch(CFG, "/dummy/cfg.json", recover=True)
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue(), "zed-agent-launch: no session to recover for this thread\n")
        picker.assert_not_called()
        mock_exec.assert_not_called()

    def test_resumes_the_saved_session(self):
        zab.write_state("t1", "claude", "alive")
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "LOCATORS", RECOVER_LOCATORS), \
             mock.patch.object(zab, "agent_launch_choice") as picker, \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_launch(CFG, "/dummy/cfg.json", recover=True)
        picker.assert_not_called()
        self.assertEqual(mock_exec.call_args[0][0], "claude")
        self.assertEqual(mock_exec.call_args[0][1], ["claude", "--resume", "alive"])

    def test_locates_a_session_the_state_never_saved(self):
        zab.write_state("t1", "pi-agent", None, launched_at=0)
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "LOCATORS", RECOVER_LOCATORS), \
             mock.patch.object(zab, "_spawn_watcher"), \
             mock.patch.object(zab, "agent_launch_choice") as picker, \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_launch(CFG, "/dummy/cfg.json", recover=True)
        picker.assert_not_called()
        self.assertEqual(mock_exec.call_args[0][1], ["pi-agent", "--resume", "found-1"])
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("pi-agent", "found-1"))
        self.assertGreater(record["launched_at"], 0)  # the launch stamps it again

    def test_recover_is_logged_as_recover_not_launch(self):
        zab.write_state("t1", "claude", "alive")
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "LOCATORS", RECOVER_LOCATORS), \
             mock.patch.object(zab, "agent_launch_choice") as picker, \
             mock.patch.object(zab.os, "execvpe"):
            zab.cmd_launch(CFG, "/dummy/cfg.json", recover=True)
        picker.assert_not_called()
        log = self.log_text()
        self.assertIn("recover tid=t1 agent=claude resume=alive", log)
        self.assertNotIn("launch tid=t1", log)

    def test_a_broken_locator_fails_cleanly(self):
        def boom(cwd, since):
            raise sqlite3.OperationalError("database is locked")

        zab.write_state("t1", "pi-agent", None, launched_at=0.0)
        locators = {"pi-agent": {"exists": lambda s: True, "latest": boom}}
        err = io.StringIO()
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "LOCATORS", locators), \
             mock.patch.object(zab.os, "execvpe") as mock_exec, \
             mock.patch.object(zab.sys, "stderr", err):
            rc = zab.cmd_launch(CFG, "/dummy/cfg.json", recover=True)
        self.assertEqual(rc, 1)
        # Someone typed recover in the panel: one line they can act on, and the detail in the log.
        self.assertEqual(
            err.getvalue(), "zed-agent-launch: recover failed: database is locked; see bridge.log\n"
        )
        mock_exec.assert_not_called()
        self.assertIn("agent-launch failed: OperationalError('database is locked')", self.log_text())
        self.assertEqual(
            zab.read_state("t1"), {"agent": "pi-agent", "session_id": None, "launched_at": 0.0}
        )

    def test_attaches_a_live_tmux_session(self):
        cfg = {"tmux": {"enable": True}, "agents": CFG["agents"]}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "tmux_has_session", return_value=True), \
             mock.patch.object(zab, "tmux_tag"), \
             mock.patch.object(zab, "tmux_attach", return_value=0) as mock_attach, \
             mock.patch.object(zab, "agent_launch_choice") as picker:
            rc = zab.cmd_launch(cfg, "/dummy/cfg.json", recover=True)
        self.assertEqual(rc, 0)
        mock_attach.assert_called_once_with("zab-t1")
        picker.assert_not_called()


class HookTest(TmpHome):
    def _hook(self, env, agent="claude"):
        import io
        with mock.patch.dict(os.environ, env):
            return zab.session_hook(io.StringIO(json.dumps({"session_id": "s9"})), agent)

    def test_hook_records_session_for_own_agent(self):
        self._hook({zab.ENV_ID: "t1", zab.ENV_AGENT: "claude", zab.ENV_PID: str(os.getpid())})
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("claude", "s9"))

    def test_hook_ignores_unrelated_claude(self):
        self._hook({zab.ENV_ID: "t1", zab.ENV_AGENT: "claude", zab.ENV_PID: "999999999"})
        self.assertIsNone(zab.read_state("t1"))

    def test_hook_ignores_other_agent(self):
        self._hook({zab.ENV_ID: "t1", zab.ENV_AGENT: "pi-agent", zab.ENV_PID: str(os.getpid())})
        self.assertIsNone(zab.read_state("t1"))

    def test_pi_hook_records_pi_session(self):
        self._hook({zab.ENV_ID: "t1", zab.ENV_AGENT: "pi-agent", zab.ENV_PID: str(os.getpid())}, "pi-agent")
        record = zab.read_state("t1")
        self.assertEqual((record["agent"], record["session_id"]), ("pi-agent", "s9"))



class TmuxTest(TmpHome):
    def setUp(self):
        super().setUp()
        # A real watcher forks and polls; only test_watcher_reconciles_periodically may spawn one.
        self._watch = mock.patch.object(zab, "_spawn_watcher")
        self._watch.start()
        self.addCleanup(self._watch.stop)

    def test_name_sanitizing(self):
        self.assertEqual(zab.tmux_session_name("t1"), "zab-t1")
        self.assertEqual(zab.tmux_session_name("thread:1.2.3:abc"), "zab-thread-1-2-3-abc")
        name = zab.tmux_session_name("colon:and.dot")
        self.assertNotIn(":", name)
        self.assertNotIn(".", name)
        self.assertTrue(name.startswith("zab-"))

    def test_hook_command(self):
        cmd = zab.tmux_hook_command(300.0, socket="zab-sock")
        self.assertEqual(
            cmd,
            "run-shell -b 'zed-agent-bridge timeout-kill --socket zab-sock --session #{q:session_name} --delay 300.0'"
        )
        cmd_quoted = zab.tmux_hook_command(300.0, socket="zab sock; evil")
        self.assertIn("--socket 'zab sock; evil'", cmd_quoted)
        self.assertIn("#{q:session_name}", cmd_quoted)

    def test_timeout_kill_matches_token_and_kills(self):
        tmux = FakeTmux([{"name": "s1", "attached": False}])
        with mock.patch.object(zab, "_tmux", tmux), mock.patch.object(zab.time, "sleep"):
            zab.cmd_timeout_kill("sock1", "s1", 10.0)
        self.assertEqual(tmux.killed, ["s1"])

    def test_timeout_kill_after_reattach_does_not_kill(self):
        tmux = FakeTmux([{"name": "s1", "attached": True}])
        with mock.patch.object(zab, "_tmux", tmux), mock.patch.object(zab.time, "sleep"):
            zab.cmd_timeout_kill("sock1", "s1", 10.0)
        self.assertEqual(tmux.killed, [])

    def test_timeout_kill_when_session_is_gone_does_nothing(self):
        tmux = FakeTmux([])
        with mock.patch.object(zab, "_tmux", tmux), mock.patch.object(zab.time, "sleep"):
            self.assertEqual(zab.cmd_timeout_kill("sock1", "gone", 10.0), 0)

    def test_detached_timeout_seconds(self):
        self.assertEqual(zab.detached_timeout_seconds({"tmux": {"detachedTimeout": 5}}), 300.0)
        self.assertEqual(zab.detached_timeout_seconds({"tmux": {"detachedTimeout": 0.05}}), 3.0)
        self.assertEqual(zab.detached_timeout_seconds({"tmux": {"detachedTimeout": 0}}), 0.0)
        self.assertEqual(zab.detached_timeout_seconds({}), 0.0)

    def test_tmux_disabled_path_unchanged(self):
        cfg = {"agents": {"claude": {"command": ["claude"]}}}
        with mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab, "tmux_has_session") as mock_has, \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_has.assert_not_called()
        mock_exec.assert_called_once()
        self.assertEqual(mock_exec.call_args[0][0], "claude")
        self.assertEqual(mock_exec.call_args[0][2][zab.ENV_ID], "t1")

    def test_tmux_enabled_without_tid_runs_execvpe(self):
        cfg = {"tmux": {"enable": True}, "agents": {"claude": {"command": ["claude"]}}}
        with mock.patch.object(zab, "_resolve", return_value=None), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab, "tmux_has_session") as mock_has, \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_has.assert_not_called()
        mock_exec.assert_called_once()

    def test_attach_decision_when_session_exists(self):
        cfg = {"tmux": {"enable": True}, "agents": {}}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "tmux_has_session", return_value=True) as mock_has, \
             mock.patch.object(zab, "tmux_tag"), \
             mock.patch.object(zab, "plan_launch") as mock_plan, \
             mock.patch.object(zab, "tmux_attach") as mock_attach:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_has.assert_called_once_with("zab-t1")
        mock_plan.assert_not_called()
        mock_attach.assert_called_once_with("zab-t1")

    def test_attach_hint_when_agent_ended(self):
        err = io.StringIO()
        with mock.patch.object(zab.subprocess, "run", return_value=mock.Mock(returncode=0)) as mock_run, \
             mock.patch.object(zab, "tmux_has_session", return_value=False), \
             mock.patch.object(zab.sys, "stderr", err):
            res = zab.tmux_attach("zab-t1")
        self.assertEqual(mock_run.call_args[0][0], ["tmux", "-L", zab.TMUX_SOCKET, "-f", "/dev/null", "attach", "-t", "zab-t1"])
        self.assertEqual(res, 1)
        self.assertEqual(err.getvalue(), "zed-agent-launch: agent exited. Resume with: zed-agent-launch recover\n")

    def test_attach_quiet_when_session_survives_detach(self):
        err = io.StringIO()
        with mock.patch.object(zab.subprocess, "run", return_value=mock.Mock(returncode=0)), \
             mock.patch.object(zab, "tmux_has_session", return_value=True), \
             mock.patch.object(zab.sys, "stderr", err):
            res = zab.tmux_attach("zab-t1")
        self.assertEqual(res, 0)
        self.assertEqual(err.getvalue(), "")

    def test_attach_missing_tmux_raises_oserror(self):
        with mock.patch.object(zab.subprocess, "run", side_effect=FileNotFoundError("tmux")), \
             mock.patch.object(zab, "tmux_has_session", return_value=True):
            with self.assertRaises(OSError):
                zab.tmux_attach("zab-t1")

    def test_launch_returns_attach_status(self):
        cfg = {"tmux": {"enable": True}, "agents": {}}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "tmux_has_session", return_value=True), \
             mock.patch.object(zab, "tmux_tag"), \
             mock.patch.object(zab, "tmux_attach", return_value=1) as mock_attach, \
             mock.patch.object(zab, "plan_launch") as mock_plan:
            res = zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_attach.assert_called_once_with("zab-t1")
        mock_plan.assert_not_called()
        self.assertEqual(res, 1)

    def test_main_recover_runs_launch(self):
        cfg_path = self.root / "cfg.json"
        cfg_path.write_text("{}")
        with mock.patch.object(zab, "cmd_launch", return_value=0) as mock_launch:
            res = zab.main(["--config", str(cfg_path), "recover"])
        mock_launch.assert_called_once_with({}, str(cfg_path), recover=True)
        self.assertEqual(res, 0)

    def test_write_env_mode_0600(self):
        p = zab.write_env("t1", {"FOO": "bar"})
        self.assertTrue(p.exists())
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(json.loads(p.read_text()), {"FOO": "bar"})

    def test_write_env_failure_unlinks_tmp(self):
        with mock.patch.object(zab.json, "dump", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                zab.write_env("t_fail", {"A": "B"})
        tmp_file = zab.state_dir() / "t_fail.env.tmp"
        self.assertFalse(tmp_file.exists())

    def test_tmux_create_session_no_e_args(self):
        with mock.patch.object(zab.subprocess, "run") as mock_run:
            zab.tmux_create_session("sess1", ["python3", "agent"], hook_cmd="hook-cmd", socket="sock1", title="✳ Old")
        new_sess_call = mock_run.call_args_list[0][0][0]
        self.assertIn("new-session", new_sess_call)
        self.assertNotIn("-e", new_sess_call)
        self.assertIn("-c", new_sess_call)
        self.assertIn("sess1", new_sess_call)
        self.assertEqual(new_sess_call[-2:], ["python3", "agent"])
        calls = [c[0][0] for c in mock_run.call_args_list]
        self.assertTrue(any("mouse" in c and "on" in c for c in calls))
        self.assertTrue(any("status" in c and "off" in c for c in calls))
        self.assertTrue(any("history-limit" in c and "50000" in c for c in calls))
        self.assertTrue(any("set-titles" in c and "on" in c for c in calls))
        self.assertIn(["tmux", "-L", "sock1", "-f", "/dev/null", "select-pane", "-t", "sess1", "-T", "✳ Old"], calls)

    def test_tmux_create_session_drag_bindings(self):
        with mock.patch.object(zab.subprocess, "run") as mock_run:
            zab.tmux_create_session("sess1", ["bash"], socket="test-sock")
        calls = [c[0][0] for c in mock_run.call_args_list]
        self.assertIn(["tmux", "-L", "test-sock", "-f", "/dev/null", "set-option", "-s", "set-clipboard", "on"], calls)
        self.assertIn(["tmux", "-L", "test-sock", "-f", "/dev/null", "set-option", "-s", "extended-keys-format", "csi-u"], calls)
        self.assertIn(["tmux", "-L", "test-sock", "-f", "/dev/null", "set-option", "-t", "sess1", "mode-style", "bg=#3a4a5f,fg=default"], calls)
        self.assertIn(["tmux", "-L", "test-sock", "-f", "/dev/null", "bind-key", "-T", "root", "MouseDown1Pane", "select-pane -t= ; set-option -p @zab_down 1 ; send-keys -M"], calls)
        self.assertIn(["tmux", "-L", "test-sock", "-f", "/dev/null", "bind-key", "-T", "root", "MouseUp1Pane", "set-option -p @zab_down 0 ; send-keys -M"], calls)
        self.assertIn(["tmux", "-L", "test-sock", "-f", "/dev/null", "bind-key", "-T", "root", "MouseDrag1Pane", "if -F '#{||:#{pane_in_mode},#{mouse_any_flag}}' { send -M } { if -F '#{==:#{@zab_down},1}' { copy-mode -M } } ; set-option -p @zab_down 0"], calls)

    def test_new_session_decision_and_env_forwarding(self):
        cfg = {"tmux": {"enable": True, "detachedTimeout": 0.05}, "agents": {}}
        outer_env = {
            "PATH": "/custom/bin",
            "TERM": "xterm-256color",
            "TMUX": "stale",
            "TMUX_PANE": "%0",
            "MY_VAR": "outer_val",
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"),
        }
        with mock.patch.dict(os.environ, outer_env, clear=True),              mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"),              mock.patch.object(zab, "_resolve", return_value=("t1", "title")),              mock.patch.object(zab, "reconcile"),              mock.patch.object(zab, "tmux_has_session", side_effect=[False, True]),              mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {"AI_ACCOUNT": "default"})),              mock.patch.object(zab, "tmux_create_session") as mock_create,              mock.patch.object(zab, "tmux_attach") as mock_attach:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_create.assert_called_once()
        args, kwargs = mock_create.call_args
        self.assertEqual(args[0], "zab-t1")
        inner_cmd = args[1]
        self.assertIn("inner-launch", inner_cmd)
        self.assertIn("--env-file", inner_cmd)
        env_file = Path(inner_cmd[inner_cmd.index("--env-file") + 1])
        self.assertTrue(env_file.exists())
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        saved = json.loads(env_file.read_text())
        self.assertEqual(saved["AI_ACCOUNT"], "default")
        self.assertEqual(saved[zab.ENV_ID], "t1")
        self.assertEqual(saved[zab.ENV_AGENT], "claude")
        self.assertEqual(saved["MY_VAR"], "outer_val")
        self.assertEqual(saved["PATH"], "/custom/bin")
        self.assertNotIn("TERM", saved)
        self.assertNotIn("TMUX", saved)
        self.assertNotIn("TMUX_PANE", saved)
        self.assertIsNotNone(args[2])
        mock_attach.assert_called_once_with("zab-t1")

    def test_fallback_when_tmux_missing(self):
        cfg = {"tmux": {"enable": True}, "agents": {"claude": {"command": ["claude"]}}}
        with mock.patch.object(zab.shutil, "which", return_value=None),              mock.patch.object(zab, "_resolve", return_value=("t1", "title")),              mock.patch.object(zab, "reconcile"),              mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})),              mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_exec.assert_called_once()

    def test_fallback_when_new_session_fails(self):
        cfg = {"tmux": {"enable": True}, "agents": {"claude": {"command": ["claude"]}}}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "tmux_has_session", return_value=False), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab, "tmux_create_session", side_effect=zab.subprocess.CalledProcessError(1, "tmux")), \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_exec.assert_called_once()

    def test_attach_when_concurrent_session_created(self):
        cfg = {"tmux": {"enable": True}, "agents": {"claude": {"command": ["claude"]}}}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "tmux_has_session", side_effect=[False, True, True]), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab, "tmux_create_session", side_effect=zab.subprocess.CalledProcessError(1, "tmux")), \
             mock.patch.object(zab, "tmux_tag"), \
             mock.patch.object(zab, "tmux_attach", return_value=0) as mock_attach, \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            res = zab.cmd_launch(cfg, "/dummy/cfg.json")
        self.assertEqual(res, 0)
        mock_attach.assert_called_once_with("zab-t1")
        mock_exec.assert_not_called()

    def test_inner_launch_loads_env_and_deletes_file(self):
        env_file = self.root / "t1.env"
        fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "w") as f:
            json.dump({"CUSTOM_KEY": "custom_val", "PATH": "/usr/bin", "TERM_PROGRAM": "zed"}, f)
        pane_env = {
            "TERM": "tmux-256color",
            "TMUX": "/tmp/sock,1,0",
            "TMUX_PANE": "%1",
            "TERM_PROGRAM": "tmux",
            "OLD": "drop",
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"),
        }
        with mock.patch.dict(os.environ, pane_env, clear=True), \
             mock.patch.object(zab.os, "execvpe") as mock_exec, \
             mock.patch.object(zab, "_spawn_watcher") as mock_watch:
            zab.cmd_inner_launch("t1", "antigravity", "antigravity", 100.0, "s1", ["agy", "--resume", "s1"], env_file=str(env_file))
            self.assertFalse(env_file.exists())
            self.assertEqual(os.environ["CUSTOM_KEY"], "custom_val")
            self.assertEqual(os.environ["TERM"], "tmux-256color")
            self.assertEqual(os.environ["TMUX"], "/tmp/sock,1,0")
            self.assertEqual(os.environ["TMUX_PANE"], "%1")
            self.assertEqual(os.environ["TERM_PROGRAM"], "tmux")
            self.assertNotIn("OLD", os.environ)
            self.assertEqual(os.environ[zab.ENV_PID], str(os.getpid()))
            self.assertEqual(os.environ[zab.ENV_ID], "t1")
            self.assertEqual(os.environ[zab.ENV_AGENT], "antigravity")
            mock_watch.assert_called_once()
            mock_exec.assert_called_once_with("agy", ["agy", "--resume", "s1"], mock.ANY)

    def test_inner_launch_spawns_no_watcher_for_claude(self):
        with mock.patch.dict(
                 os.environ,
                 {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state")},
                 clear=True,
             ), \
             mock.patch.object(zab.os, "execvpe") as mock_exec, \
             mock.patch.object(zab, "_spawn_watcher") as mock_watch:
            zab.cmd_inner_launch("t1", "claude", "claude", 100.0, "s1", ["claude", "--resume", "s1"])
        mock_watch.assert_not_called()
        mock_exec.assert_called_once()

    def test_main_timeout_kill_with_and_without_config(self):
        with mock.patch.object(zab, "cmd_timeout_kill", return_value=0) as mock_tk:
            zab.main(["timeout-kill", "--socket", "s1", "--session", "sess1", "--delay", "5.0"])
            mock_tk.assert_called_with("s1", "sess1", 5.0, {})

            mock_tk.reset_mock()
            zab.main(["--config", "/path/to/cfg.json", "timeout-kill", "--socket", "s2", "--session", "sess2", "--delay", "10.0"])
            mock_tk.assert_called_with("s2", "sess2", 10.0, {})

    def test_inner_launch_missing_env_file_keeps_env_and_execs(self):
        missing_file = self.root / "nonexistent.env"
        with mock.patch.dict(
                 os.environ,
                 {"INHERITED": "yes", "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state")},
                 clear=True,
             ), \
             mock.patch.object(zab, "_spawn_watcher"), \
             mock.patch.object(zab.os, "execvpe") as mock_exec:
            zab.cmd_inner_launch("t1", "pi-agent", None, 100.0, "s1", ["pi-agent"], env_file=str(missing_file))
            self.assertEqual(os.environ["INHERITED"], "yes")
            mock_exec.assert_called_once()


class FakeTmux:
    """Just enough tmux for reconcile: session options live in memory."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.calls = []
        self.killed = []

    def _find(self, name):
        for s in self.sessions:
            if s["name"] == name:
                return s
        return None

    @staticmethod
    def _key(option):
        return option.lstrip("@").removeprefix("zab_")

    def __call__(self, socket, *args, capture=False):
        self.calls.append(args)
        cmd, rest = args[0], list(args[1:])
        if cmd == "list-sessions":
            live = [s for s in self.sessions if s["name"] not in self.killed]
            out = "".join(
                "{}\t{}\t{}\t{}\t{}\n".format(
                    s["name"],
                    1 if s["attached"] else 0,
                    s.get("tid", ""),
                    "1" if s.get("remote") else "",
                    s.get("detached_at", ""),
                )
                for s in live
            )
            return mock.Mock(returncode=0, stdout=out)
        if cmd == "kill-session":
            self.killed.append(rest[rest.index("-t") + 1])
            return mock.Mock(returncode=0, stdout="")
        if cmd == "set-option":
            target = self._find(rest[rest.index("-t") + 1])
            if target is None:
                return mock.Mock(returncode=1, stdout="")
            if "-u" in rest:
                target.pop(self._key(rest[-1]), None)
            else:
                target[self._key(rest[-2])] = rest[-1]
            return mock.Mock(returncode=0, stdout="")
        if cmd == "display-message":
            s = self._find(rest[rest.index("-t") + 1])
            if s is None:
                return mock.Mock(returncode=1, stdout="")
            return mock.Mock(returncode=0, stdout=f"{s.get('detach_token', '')}:{1 if s['attached'] else 0}")
        raise AssertionError(f"unexpected tmux call {args}")


def zed_db_for(root: Path, tids) -> str:
    db = root / f"zed/db{len(list(root.glob('zed/*.sqlite')))}.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    make_zed_db(db, [(t, t) for t in tids])
    return str(db)


class ReconcileTest(TmpHome):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0

    def session(self, name, attached=False, **kw):
        s = {"name": name, "attached": attached}
        s.update(kw)
        return s

    def reconcile(self, sessions, tids, *, zed=True, timeout=30, db=None, remote=False):
        self.tmux = FakeTmux(sessions)
        cfg = {
            "tmux": {"detachedTimeout": timeout},
            "zedDb": db if db is not None else zed_db_for(self.root, tids),
            "remoteLookup": True,
        }
        ssh = "10.0.0.1 1 10.0.0.2 2" if remote else ""
        with mock.patch.object(zab, "_tmux", self.tmux), \
             mock.patch.object(zab, "zed_running", return_value=zed), \
             mock.patch.dict(os.environ, {"SSH_CONNECTION": ssh}):
            return zab.reconcile("sock1", cfg, now=self.now)

    def test_kills_attached_session_whose_thread_is_gone(self):
        sessions = [self.session("zab-t1", attached=True), self.session("zab-t2", attached=True)]
        killed = self.reconcile(sessions, ["t2"])
        self.assertEqual(killed, ["zab-t1"])
        self.assertEqual(self.tmux.killed, ["zab-t1"])

    def test_kills_a_tagged_session_whatever_its_name_says(self):
        sessions = [self.session("zab-renamed", attached=True, tid="t1"), self.session("zab-t2", tid="t2")]
        killed = self.reconcile(sessions, ["t2"])
        self.assertEqual(killed, ["zab-renamed"])

    def test_never_touches_sessions_we_did_not_create(self):
        killed = self.reconcile([self.session("vim", attached=True, tid="t1")], ["t2"])
        self.assertEqual(killed, [])

    def test_keeps_session_with_row(self):
        killed = self.reconcile([self.session("zab-t1", attached=True)], ["t1"])
        self.assertEqual(killed, [])
        self.assertEqual(self.tmux.killed, [])

    def test_kills_detached_past_timeout(self):
        killed = self.reconcile(
            [self.session("zab-t1", attached=False, detached_at=str(int(self.now - 1900)))], ["t1"]
        )
        self.assertEqual(killed, ["zab-t1"])

    def test_keeps_detached_within_timeout(self):
        killed = self.reconcile(
            [self.session("zab-t1", attached=False, detached_at=str(int(self.now - 60)))], ["t1"]
        )
        self.assertEqual(killed, [])
        self.assertNotIn(("set-option", "-t", "zab-t1", "@zab_detached_at", str(int(self.now - 60))), self.tmux.calls)

    def test_stamps_first_detached_sighting(self):
        sessions = [self.session("zab-t1", attached=False)]
        killed = self.reconcile(sessions, ["t1"])
        self.assertEqual(killed, [])
        self.assertEqual(sessions[0]["detached_at"], str(int(self.now)))

    def test_reattached_session_drops_stale_stamp(self):
        sessions = [self.session("zab-t1", attached=True, detached_at=str(int(self.now - 1900)))]
        killed = self.reconcile(sessions, ["t1"])
        self.assertEqual(killed, [])
        self.assertNotIn("detached_at", sessions[0])

    def fake_proc(self, entries):
        root = self.root / "proc"
        for pid, (comm, argv0) in entries.items():
            d = root / pid
            d.mkdir(parents=True, exist_ok=True)
            (d / "comm").write_text(comm + "\n")
            (d / "cmdline").write_bytes(argv0.encode() + b"\0--flag\0")
        return str(root)

    def test_zed_running_matches_the_nix_wrapper(self):
        root = self.fake_proc({"1": (".zed-editor-wra", "/nix/store/x/libexec/zed-editor")})
        self.assertTrue(zab.zed_running(root))

    def test_zed_running_ignores_a_plain_wrapper(self):
        root = self.fake_proc({"1": ("python3", "/home/me/.local/bin/zed-agent-bridge")})
        self.assertFalse(zab.zed_running(root))

    def test_zed_running_ignores_our_own_processes(self):
        root = self.fake_proc({"1": ("tmux: server", "tmux"), "2": ("python3", "/nix/store/x/bin/python3")})
        self.assertFalse(zab.zed_running(root))

    def test_zed_running_without_proc(self):
        self.assertFalse(zab.zed_running(str(self.root / "nope")))

    def test_unknown_when_zed_is_not_running(self):
        killed = self.reconcile([self.session("zab-t1", attached=True)], ["t2"], zed=False)
        self.assertEqual(killed, [])

    def test_unknown_when_db_is_missing(self):
        killed = self.reconcile([self.session("zab-t1", attached=True)], ["t2"], db=str(self.root / "nope.sqlite"))
        self.assertEqual(killed, [])

    def test_unknown_when_db_is_not_a_database(self):
        bad = self.root / "zed/broken.sqlite"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("not sqlite")
        killed = self.reconcile([self.session("zab-t1", attached=True)], ["t2"], db=str(bad))
        self.assertEqual(killed, [])

    def test_unknown_when_thread_table_is_empty(self):
        killed = self.reconcile([self.session("zab-t1", attached=True)], [])
        self.assertEqual(killed, [])

    def test_remote_thread_is_not_killed_for_a_missing_row(self):
        killed = self.reconcile([self.session("zab-t1", attached=True)], ["t2"], remote=True)
        self.assertEqual(killed, [])
        killed = self.reconcile([self.session("zab-t1", attached=True, remote=True)], ["t2"])
        self.assertEqual(killed, [])

    def test_ignores_foreign_sessions(self):
        killed = self.reconcile(
            [self.session("other", attached=False, detached_at=str(int(self.now - 9999)))], ["t1"]
        )
        self.assertEqual(killed, [])

    def test_removals_are_skipped_when_no_session_matches_the_list(self):
        # A wrong or half-written database would otherwise kill every session at once.
        sessions = [self.session("zab-t1", attached=True), self.session("zab-t2", attached=True)]
        killed = self.reconcile(sessions, ["other"])
        self.assertEqual(killed, [])

    def test_only_the_session_whose_thread_is_gone_dies(self):
        sessions = [self.session("zab-t1", attached=True), self.session("zab-t2", attached=True)]
        killed = self.reconcile(sessions, ["t2", "t3"])
        self.assertEqual(killed, ["zab-t1"])

    def test_timeout_zero_keeps_detached_but_still_drops_removed_threads(self):
        killed = self.reconcile(
            [self.session("zab-t1", attached=False, detached_at=str(int(self.now - 99999)))], ["t1"], timeout=0
        )
        self.assertEqual(killed, [])
        sessions = [self.session("zab-t1", attached=False), self.session("zab-t2")]
        killed = self.reconcile(sessions, ["t2"], timeout=0)
        self.assertEqual(killed, ["zab-t1"])

    def test_timeout_kill_stamps_kills_own_and_sweeps(self):
        sessions = [
            self.session("zab-t1", attached=False),
            self.session("zab-t2", attached=False, detached_at=str(int(time.time() - 9999))),
        ]
        self.tmux = FakeTmux(sessions)
        cfg = {"tmux": {"detachedTimeout": 30}, "zedDb": zed_db_for(self.root, ["t1", "t2"])}
        with mock.patch.object(zab, "_tmux", self.tmux), \
             mock.patch.object(zab, "zed_running", return_value=True), \
             mock.patch.object(zab.time, "sleep"), \
             mock.patch.dict(os.environ, {"SSH_CONNECTION": ""}):
            zab.cmd_timeout_kill("sock1", "zab-t1", 30.0, cfg)
        self.assertIn("zab-t1", self.tmux.killed)
        self.assertIn("zab-t2", self.tmux.killed)
        self.assertIn("detach_token", sessions[0])
        self.assertIn("detached_at", sessions[0])

    def test_timeout_kill_keeps_a_reattached_session(self):
        sessions = [self.session("zab-t1", attached=True)]
        self.tmux = FakeTmux(sessions)
        cfg = {"tmux": {"detachedTimeout": 30}, "zedDb": zed_db_for(self.root, ["t1"])}
        with mock.patch.object(zab, "_tmux", self.tmux), \
             mock.patch.object(zab, "zed_running", return_value=True), \
             mock.patch.object(zab.time, "sleep"), \
             mock.patch.dict(os.environ, {"SSH_CONNECTION": ""}):
            zab.cmd_timeout_kill("sock1", "zab-t1", 30.0, cfg)
        self.assertEqual(self.tmux.killed, [])

    def test_timeout_kill_without_config_only_kills_own_session(self):
        sessions = [
            self.session("zab-t1", attached=False),
            self.session("zab-t2", attached=False, detached_at=str(int(time.time() - 9999))),
        ]
        self.tmux = FakeTmux(sessions)
        with mock.patch.object(zab, "_tmux", self.tmux), \
             mock.patch.object(zab.time, "sleep"):
            zab.cmd_timeout_kill("sock1", "zab-t1", 30.0)
        self.assertEqual(self.tmux.killed, ["zab-t1"])

    def test_create_session_tags_tid_and_remote(self):
        with mock.patch.object(zab, "_tmux") as mock_tmux, mock.patch.object(zab.subprocess, "run"):
            zab.tmux_create_session("sess1", ["bash"], socket="sock1", tid="t1", remote=True)
        calls = [c[0] for c in mock_tmux.call_args_list]
        self.assertIn(("sock1", "set-option", "-t", "sess1", "@zab_tid", "t1"), calls)
        self.assertIn(("sock1", "set-option", "-t", "sess1", "@zab_remote", "1"), calls)

    def test_create_session_without_tid_sets_no_tags(self):
        with mock.patch.object(zab, "_tmux") as mock_tmux, mock.patch.object(zab.subprocess, "run"):
            zab.tmux_create_session("sess1", ["bash"], socket="sock1")
        calls = [c[0] for c in mock_tmux.call_args_list]
        self.assertFalse(any("@zab_tid" in c for c in calls))
        self.assertFalse(any("@zab_remote" in c for c in calls))

    def test_launch_sweeps_and_tags_a_reused_session(self):
        cfg = {"tmux": {"enable": True}, "agents": {}}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "tmux_has_session", return_value=True), \
             mock.patch.object(zab, "reconcile") as mock_rec, \
             mock.patch.object(zab, "tmux_tag") as mock_tag, \
             mock.patch.object(zab, "tmux_attach") as mock_attach:
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        mock_rec.assert_called_once_with(zab.TMUX_SOCKET, cfg)
        mock_tag.assert_called_once_with("zab-t1", "t1", remote=False)
        mock_attach.assert_called_once_with("zab-t1")

    def test_launch_passes_tid_and_remote_to_create_session(self):
        cfg = {"tmux": {"enable": True, "detachedTimeout": 30}, "agents": {}}
        with mock.patch.object(zab.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(zab, "_resolve", return_value=("t1", "title")), \
             mock.patch.object(zab, "tmux_has_session", side_effect=[False, True]), \
             mock.patch.object(zab, "plan_launch", return_value=("claude", ["claude"], None, {})), \
             mock.patch.object(zab, "reconcile"), \
             mock.patch.object(zab, "tmux_create_session") as mock_create, \
             mock.patch.object(zab, "tmux_attach"):
            zab.cmd_launch(cfg, "/dummy/cfg.json")
        self.assertEqual(mock_create.call_args.kwargs["tid"], "t1")
        self.assertFalse(mock_create.call_args.kwargs["remote"])

    def test_watcher_reconciles_periodically(self):
        calls, ticks = [], []

        def fake_sleep(_secs):
            ticks.append(1)
            if len(ticks) > zab.WATCH_SWEEP_TICKS * 2:
                raise StopIteration

        cfg = {"tmux": {}}
        with mock.patch.object(zab, "watch_once", return_value="s1"), \
             mock.patch.object(zab, "reconcile", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(zab.os, "getppid", return_value=os.getpid()), \
             mock.patch.object(zab.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(StopIteration):
                zab._watch("t1", "pi-agent", lambda c, s: None, "/w", 0.0, None, os.getpid(), cfg)
        self.assertEqual(calls, [(zab.TMUX_SOCKET, cfg)] * 3)


if __name__ == "__main__":
    unittest.main()
