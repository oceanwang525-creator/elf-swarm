"""
host_server.py - the host of the swarm. It gives out work without duplicates, shares it by the speed of the computers,
checks every result twice, shows the web page, and takes orders from AI agents (MCP: http://127.0.0.1:18765/mcp).

    python -X utf8 host_server.py [--port 18765] [--data FOLDER] [--share FOLDER]

Other computers start ElfSwarm.exe (also at http://<HOST_IP>:18765/download/ElfSwarm.exe) and type the address of
the host, or press Enter to find it in the local network.
Who may do what: this computer everything. Other computers of a private network may compute and look; orders need the key.
Public addresses need the key for everything. The key is in state/key.txt.
"""

import argparse
import csv
import hashlib
import hmac
import ipaddress
import json
import math
import os
import random
import re
import secrets
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SWARM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SWARM_DIR))
import connect_agent  # noqa: E402
import swarm_core as core  # noqa: E402
from hive import CROWN_IDLE, OWNER, Hive, Refused  # noqa: E402
from swarm_core import PARAMS, STRATEGIES, VERSION  # noqa: E402
from swarm_mcp import LIVE, TOOLS, Protocol, Tools  # noqa: E402

STATE_DIR = SWARM_DIR / "state"
DIST_DIR = SWARM_DIR / "dist"

DEFAULT_POLICY = {
    "class_weights": {"i60": 0.30, "i50": 0.24, "i40": 0.17, "mix60": 0.14, "mix50": 0.09, "mix40": 0.05, "done": 0.01},
    "group_weights": {},                                        # only used when set: factor for the groups A, B, C of the main project
    "strategy_weights": {"core_holdout": 0.35, "mitm_lns": 0.25, "sa_walk": 0.18, "recombine": 0.14, "register_rescue": 0.08},
    "default_seconds": 20.0,
    "lease_timeout_sec": 120,
    "paused": False,
    "priority_puzzles": {},                                     # {"scored_0865": 5.0}
    "paused_puzzles": [],                                       # ["scored_0478"]
    "variety": 0.6,                                             # how often a task begins with another program of the same length instead of the best one
    "strategy_params": {
        "core_holdout": {"holdout_k": 2, "p_deep": 0.32, "slack": 2},
        "mitm_lns": {"p_deep": 0.28, "slack": 2},
        "sa_walk": {"sa_temp": 0.65, "p_deep": 0.22, "slack": 3},
        "recombine": {"p_deep": 0.25, "slack": 1},
        "register_rescue": {"p_deep": 0.38, "slack": 1},
    },
}
# Fast computers get more of the hard puzzles: the weight of a class is multiplied by (speed of one thread)^affinity.
# Within a class the puzzles with longer programs improve more often (found out from all earlier wins): factor exp(LONGER x standard deviations).
# One that has improved in the last twelve hours is less likely to improve again soon.
LONGER, JUST_IMPROVED = 0.58, 0.7
AFFINITY = {"i60": 0.8, "mix60": 0.5, "i50": 0.4, "mix50": 0.1, "i40": 0.0, "mix40": -0.3, "done": -0.6}

TABLES = """
CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY, name TEXT, ip TEXT, cpu_cores INTEGER, threads INTEGER, gpu_name TEXT, gpu_vram_mb INTEGER, version TEXT, status TEXT,
    registered_at REAL, last_heartbeat REAL, total_moves INTEGER DEFAULT 0, total_tasks INTEGER DEFAULT 0, total_wins INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS puzzles (
    puzzle_id TEXT PRIMARY KEY, group_name TEXT, part TEXT, family TEXT, baseline_steps INTEGER, current_steps INTEGER, program_hash TEXT, program_json TEXT,
    total_leases INTEGER DEFAULT 0, total_moves INTEGER DEFAULT 0, best_near_peak INTEGER DEFAULT 999, best_near_len INTEGER DEFAULT 9999, last_improved_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS seed_cursors (
    puzzle_id TEXT, program_hash TEXT, strategy TEXT, next_seed INTEGER DEFAULT 1, PRIMARY KEY (puzzle_id, program_hash, strategy)
);
CREATE TABLE IF NOT EXISTS work_units (
    lease_id TEXT PRIMARY KEY, work_key TEXT UNIQUE, puzzle_id TEXT, program_hash TEXT, strategy TEXT, seed_start INTEGER, seed_count INTEGER, params_json TEXT, worker_id TEXT,
    status TEXT, leased_at REAL, expires_at REAL, completed_at REAL, moves INTEGER DEFAULT 0, best_len INTEGER DEFAULT 0, improved INTEGER DEFAULT 0, elites_found INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_wu_status ON work_units(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_wu_strat ON work_units(strategy, status);
CREATE TABLE IF NOT EXISTS elite_pool (
    puzzle_id TEXT, value_hash TEXT, length INTEGER, program_json TEXT, source_worker TEXT, strategy TEXT, created_at REAL, PRIMARY KEY (puzzle_id, value_hash)
);
CREATE TABLE IF NOT EXISTS near_pool (
    puzzle_id TEXT, value_hash TEXT, length INTEGER, peak INTEGER, graph_json TEXT, source TEXT, runs INTEGER DEFAULT 0, created_at REAL, PRIMARY KEY (puzzle_id, value_hash)
);
CREATE TABLE IF NOT EXISTS injected_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT, puzzle_id TEXT, strategy TEXT, seconds REAL, params_json TEXT, remaining INTEGER, created_at REAL, note TEXT
);
CREATE TABLE IF NOT EXISTS wins (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, puzzle_id TEXT, group_name TEXT, old_steps INTEGER, new_steps INTEGER, worker_id TEXT, worker_name TEXT, strategy TEXT,
    seed_start INTEGER, csv_path TEXT
);
CREATE TABLE IF NOT EXISTS brain_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, actor TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS kv_store (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS score_log (at REAL, score INTEGER);
CREATE TABLE IF NOT EXISTS worker_rules (name TEXT PRIMARY KEY, max_threads INTEGER, paused INTEGER DEFAULT 0, strategies TEXT, classes TEXT, note TEXT, set_by TEXT);
"""
COLUMNS = {                                                     # added to databases of version 2
    "puzzles": {"class": "TEXT DEFAULT 'done'", "leases_since": "INTEGER DEFAULT 0"},
    "work_units": {"class": "TEXT DEFAULT ''", "tag": "TEXT DEFAULT ''", "elapsed": "REAL DEFAULT 0", "saved": "INTEGER DEFAULT 0", "slot": "INTEGER DEFAULT 0", "origin": "TEXT DEFAULT 'best'"},
    "injected_queue": {"worker": "TEXT DEFAULT ''", "tag": "TEXT DEFAULT ''", "actor": "TEXT DEFAULT ''", "urgent": "INTEGER DEFAULT 0", "total": "INTEGER DEFAULT 0", "last_at": "REAL DEFAULT 0"},
    "wins": {"at": "REAL DEFAULT 0"},
}


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))                          # sends nothing, only asks the system for the way out
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def own_addresses() -> set:
    try:
        return {detect_lan_ip(), *socket.gethostbyname_ex(socket.gethostname())[2]}
    except OSError:
        return {detect_lan_ip()}


OWN_ADDRESSES = own_addresses()


def prog_hash(prog) -> str:
    return hashlib.sha256(json.dumps(prog, separators=(",", ":")).encode("ascii")).hexdigest()[:16]


def pack(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def now_iso() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def number(x, low, high, what, kind=float):
    try:
        v = kind(x)
    except (TypeError, ValueError):
        raise Refused(f"{what} 要是数字，不是 {x!r}。") from None
    if not low <= v <= high:                                    # also refuses nan
        raise Refused(f"{what} 要在 {low} 到 {high} 之间。")
    return v


class SwarmCoordinator:
    def __init__(self, state: Path | str = "", data: core.Data | None = None, share: str = "", quiet: bool = False):
        self.data, self.state = data or core.find_data(), Path(state or STATE_DIR)
        lack = core.explain_missing(self.data)
        if lack:
            raise FileNotFoundError(lack)
        self.state.mkdir(parents=True, exist_ok=True)
        self.quiet, self.share, self.lock, self.rng = quiet, Path(share) if share else None, threading.RLock(), random.Random()
        self.start_time, self.session_wins, self.start_score, self.tuned_at = time.time(), 0, 0, 0.0
        self.usual = json.loads(json.dumps(DEFAULT_POLICY))      # where autotune starts from
        self.policy, self.past = json.loads(json.dumps(DEFAULT_POLICY)), {"start": 0, "goals": {"note": "", "list": []}, "history": [], "class": {}, "public": {}}
        self.puzzles = core.load_puzzles(self.data.puzzles)
        self.speed, self.elites, self.shared, self.best_stamp = {}, {}, {}, 0
        self.changed, self.stopped = threading.Event(), threading.Event()

        self.task_meta = {}
        if self.data.tasks and self.data.tasks.is_file():
            with self.data.tasks.open(encoding="utf-8-sig") as f:
                self.task_meta = {row["id"]: row for row in csv.DictReader(f)}

        self.conn = sqlite3.connect(str(self.state / "swarm.sqlite"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(TABLES)
            for table, columns in COLUMNS.items():
                have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                for c, kind in columns.items():
                    if c not in have:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {c} {kind}")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_wu_done ON work_units(completed_at)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_wu_puzzle ON work_units(puzzle_id, leased_at)")
            self.conn.commit()
        # Two hosts that work on the same programs must not try the same seeds: each has a range of its own.
        self.seed_base = int(self.recall("seed_base") or self.remember("seed_base", (secrets.randbits(30) << 24) + 1))
        self.hive = Hive(self.conn, self.lock, self.do)
        past = self._read_experience()
        self._load_policy()
        self._load_best_csv()
        self._take_over(past)
        self.start_score, self.noted, self.server = self.current_score(), (self.rows("SELECT score FROM score_log ORDER BY at DESC LIMIT 1") or [{"score": 0}])[0]["score"], None
        self.note_score()
        self.elites = {r[0]: r[1] for r in self.conn.execute("SELECT puzzle_id, COUNT(*) FROM elite_pool GROUP BY puzzle_id")}
        self.measure()

    # ---- small helpers for the database
    def recall(self, k):
        with self.lock:
            r = self.conn.execute("SELECT v FROM kv_store WHERE k=?", (k,)).fetchone()
        return json.loads(r["v"]) if r else None

    def remember(self, k, v):
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO kv_store(k, v) VALUES(?,?)", (k, pack(v)))
            self.conn.commit()
        return v

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---- what earlier runs have taught us
    def _read_experience(self) -> dict:
        """The file of experience, if there is one. Its gains decide where the computing time goes as long as nobody has decided otherwise."""
        try:
            x = json.loads(self.data.experience.read_text(encoding="utf8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            self.log_brain("host", "experience", f"cannot read it: {e}")
            return {}
        self.past |= {k: x[k] for k in self.past if k in x}
        won = {c: float((x.get("class") or {}).get(c, {}).get("steps", 0)) for c in core.CLASSES}
        if sum(won.values()) >= 20:                              # half from the gains so far, half from the default: gains also depend on where somebody has looked
            total = sum(won.values())
            self.usual["class_weights"] = {c: round(0.5 * won[c] / total + 0.5 * DEFAULT_POLICY["class_weights"][c], 3) for c in core.CLASSES}
            self.policy["class_weights"] = dict(self.usual["class_weights"])
        return x

    def _take_over(self, x: dict):
        """Enters lessons and programs of the file of experience, once for every edition of it."""
        if not x or self.recall("experience") == x.get("made"):
            return
        now, kept, known = time.time(), 0, {r["puzzle_id"]: r["current_steps"] for r in self.rows("SELECT puzzle_id, current_steps FROM puzzles")}
        good, near = [], []
        for pid, programs in (x.get("programs") or {}).items():
            for prog in programs if pid in known else []:
                try:
                    n = core.check(self.puzzles[pid], prog)
                    if n < known[pid]:
                        self._new_best(pid, prog, n, "以往的运行", "earlier")
                        known[pid] = n
                    if n == known[pid]:
                        good.append((pid, self.value_hash(pid, prog), len(prog), pack(prog), "以往的运行", "earlier", now))
                except ValueError:
                    continue
        for pid, graphs in (x.get("near") or {}).items():
            near += [(pid, hashlib.sha256(pack(sorted(s[3] for s in g)).encode()).hexdigest()[:20], len(g), 49, pack(g), "以往的运行", now) for g in graphs if pid in known and len(g) < known[pid]]
        with self.lock:
            kept = self.conn.executemany("INSERT OR IGNORE INTO elite_pool(puzzle_id, value_hash, length, program_json, source_worker, strategy, created_at) VALUES(?,?,?,?,?,?,?)", good).rowcount
            self.conn.executemany("INSERT OR IGNORE INTO near_pool(puzzle_id, value_hash, length, peak, graph_json, source, created_at) VALUES(?,?,?,?,?,?,?)", near)
            for n in x.get("lessons") or []:
                self.conn.execute("""INSERT INTO hive_lessons(key, at, who, kind, title, text) VALUES(?,?,?,?,?,?)
                                     ON CONFLICT(key) DO UPDATE SET title=excluded.title, text=excluded.text, kind=excluded.kind""", (n["key"], float(x.get("made") or now), "以往的运行", n["kind"], n["title"], n["text"]))
            self.conn.commit()
        self.remember("experience", x.get("made"))
        self.hive.tell("lesson", "主机", f"读入以往的经验：{len(x.get('lessons') or [])} 条教训，{kept} 个等长解当起点，{len(near)} 个更短但寄存器超出的解")

    def value_hash(self, pid, prog) -> str:
        """The same for two programs that compute the same numbers."""
        return hashlib.sha256(pack(sorted(e[3] for e in core.equations(self.puzzles[pid], prog))).encode()).hexdigest()[:20]

    def _load_policy(self):
        old = self.recall("policy")
        if isinstance(old, dict):
            for k, v in old.items():
                if k in DEFAULT_POLICY:
                    self.policy[k] = v
            if "class_weights" not in old:                       # policy of version 2: its default weights of the groups said nothing about the puzzles
                self.policy["group_weights"] = {}

    def log_brain(self, actor: str, action: str, detail: str):
        with self.lock:
            self.conn.execute("INSERT INTO brain_log(ts, actor, action, detail) VALUES(?,?,?,?)", (now_iso(), actor, action, detail))
            self.conn.commit()

    def current_score(self) -> int:
        with self.lock:
            return int(self.conn.execute("SELECT COALESCE(SUM(current_steps), 0) FROM puzzles").fetchone()[0])

    # ---- best programs
    def _load_best_csv(self):
        """Takes over everything in best.csv that is new or shorter. Every program is checked first."""
        stamp = self.data.best.stat().st_mtime_ns
        if stamp == self.best_stamp:
            return
        have = {r["puzzle_id"]: r["current_steps"] for r in self.rows("SELECT puzzle_id, current_steps FROM puzzles")}
        bad = 0
        for pid, prog in core.read_programs(self.data.best).items():
            if pid not in self.puzzles or have.get(pid, 10**9) <= len(prog):
                continue
            try:
                n = core.check(self.puzzles[pid], prog)
            except ValueError as e:
                bad += 1
                self.log_brain("verifier", "bad_best_csv", f"{pid}: {e}")
                continue
            meta = self.task_meta.get(pid, {})
            with self.lock:
                self.conn.execute(
                    """INSERT INTO puzzles(puzzle_id, group_name, part, family, baseline_steps, current_steps, program_hash, program_json, class) VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(puzzle_id) DO UPDATE SET current_steps=excluded.current_steps, program_hash=excluded.program_hash, program_json=excluded.program_json, leases_since=0""",
                    (pid, meta.get("machine", "A"), meta.get("part", "main"), meta.get("family", "other"), int(meta.get("baseline_steps", n)), n, prog_hash(prog), pack(prog), ""))
        with self.lock:
            for r in self.conn.execute("SELECT puzzle_id, current_steps, class FROM puzzles").fetchall():
                c = core.classify(self.puzzles[r["puzzle_id"]], r["current_steps"]) if r["puzzle_id"] in self.puzzles else "done"
                if c != r["class"]:
                    self.conn.execute("UPDATE puzzles SET class=? WHERE puzzle_id=?", (c, r["puzzle_id"]))
            self.conn.commit()
        self.best_stamp = stamp
        if bad:
            self.hive.tell("alarm", "主机", f"best.csv 里有 {bad} 个程序没有通过校验，已忽略")

    def _new_best(self, pid, prog, n, who, strategy, seed=0, worker_id="") -> int:
        """Enters a checked program if it is shorter than the best one. Returns the steps saved."""
        with self.lock:
            pz = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
            if not pz or n >= pz["current_steps"]:
                return 0
            old, now, path = pz["current_steps"], time.time(), ""
            if self.data.wins:                                   # the main project checks and merges it once more
                path = self.data.wins / f"{pid}_{n}.csv"
                if not path.exists():
                    core.write_programs(path, {pid: prog})
            self.conn.execute(
                "UPDATE puzzles SET current_steps=?, program_hash=?, program_json=?, last_improved_at=?, best_near_peak=999, best_near_len=9999, leases_since=0, class=? WHERE puzzle_id=?",
                (n, prog_hash(prog), pack(prog), now, core.classify(self.puzzles[pid], n), pid))
            self.conn.execute("DELETE FROM elite_pool WHERE puzzle_id=? AND length > ?", (pid, n))
            self.elites[pid] = self.conn.execute("SELECT COUNT(*) FROM elite_pool WHERE puzzle_id=?", (pid,)).fetchone()[0]
            self.conn.execute(
                "INSERT INTO wins(ts, at, puzzle_id, group_name, old_steps, new_steps, worker_id, worker_name, strategy, seed_start, csv_path) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (now_iso(), now, pid, pz["group_name"], old, n, worker_id, who, strategy, seed, str(path)))
            self.session_wins += old - n
            self.conn.commit()
        self.changed.set()
        return old - n

    def absorb(self, programs: dict, source: str) -> dict:
        """Takes over what is shorter in the programs of another host or file."""
        have = {r["puzzle_id"]: r["current_steps"] for r in self.rows("SELECT puzzle_id, current_steps FROM puzzles")}
        better = steps = bad = 0
        for pid, prog in programs.items():
            if pid not in self.puzzles or not isinstance(prog, list) or len(prog) >= have.get(pid, 0):
                continue
            try:
                won = self._new_best(pid, prog, core.check(self.puzzles[pid], prog), source, "merge")
                better, steps = better + (won > 0), steps + won
            except ValueError:
                bad += 1
        if better or bad:
            self.hive.tell("win" if better else "alarm", source, f"合并进 {better} 题更短的解，省 {steps} 步" + (f"；{bad} 个没通过校验，已丢弃" if bad else "") + f"。总分 {self.current_score():,}")
        return {"ok": True, "better": better, "steps": steps, "refused": bad, "score": self.current_score()}

    def best_programs(self) -> dict:
        return {r["puzzle_id"]: json.loads(r["program_json"]) for r in self.rows("SELECT puzzle_id, program_json FROM puzzles ORDER BY puzzle_id")}

    def trigger_sync(self) -> dict:
        """Brings the best programs to where they belong: best.csv of this host, or the main project, which merges them itself."""
        self.changed.clear()
        try:
            if self.data.mode == "alone":
                self._load_best_csv()                            # somebody may have put a better file there in the meantime
                core.write_programs(self.data.best, self.best_programs())
                self.best_stamp = self.data.best.stat().st_mtime_ns
                return {"ok": True, "score": self.current_score()}
            r = subprocess.run([sys.executable, "-X", "utf8", "A_续算/sync.py"], cwd=str(self.data.project), capture_output=True, text=True, encoding="utf8", errors="replace", timeout=180, **core.QUIET)
            self._load_best_csv()
            return {"ok": r.returncode == 0, "stdout": r.stdout.strip()[-2000:], "stderr": r.stderr.strip()[-2000:], "score": self.current_score()}
        except Exception as e:
            self.changed.set()                                   # once more later
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def share_folder(self) -> str:
        note = self.state / "share.txt"
        return str(self.share or (note.read_text(encoding="utf-8-sig").strip().strip('"') if note.is_file() else ""))

    def set_share(self, name) -> str:
        name = name.strip().strip('"')
        if name:
            if not Path(name).is_absolute():
                raise Refused("请写完整的路径，例如 D:\\坚果云\\elf。")
            try:
                Path(name).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise Refused(f"这个文件夹用不了：{e.strerror or e}") from None
        self.share = None
        (self.state / "share.txt").write_text(name, encoding="utf8")
        return name

    def swap_with_others(self):
        """Folder shared by several hosts, for example in a cloud drive: every host writes its own file there and reads those of the others."""
        folder = self.share_folder()
        if not folder:
            return
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        mine, score = folder / f"elf_swarm_{re.sub(r'[^0-9A-Za-z_-]', '_', socket.gethostname())}_{self.seed_base >> 24:x}.csv", self.current_score()
        if self.shared.get("mine") != score or not mine.exists():
            core.write_programs(mine, self.best_programs())
            self.shared["mine"] = score
        for f in sorted(folder.glob("elf_swarm_*.csv")):
            try:
                stamp = f.stat().st_mtime_ns
                if f == mine or self.shared.get(f.name) == stamp:
                    continue
                self.absorb(core.read_programs(f), f"共享：{f.stem[10:]}")
                self.shared[f.name] = stamp
            except (OSError, ValueError):                        # half a file: the drive is still copying
                continue

    # ---- computers
    def register_worker(self, data: dict, client_ip: str) -> dict:
        wid, now, name, threads = f"w_{uuid.uuid4().hex[:8]}", time.time(), str(data.get("name") or "PC")[:48], int(data.get("threads", 1))
        with self.lock:
            self.conn.execute("UPDATE work_units SET status='reclaimed' WHERE status='leased' AND worker_id IN (SELECT worker_id FROM workers WHERE name=? AND ip=? AND status<>'offline' AND last_heartbeat < ?)", (name, client_ip, now - 40))
            self.conn.execute("UPDATE workers SET status='offline' WHERE name=? AND ip=? AND last_heartbeat < ?", (name, client_ip, now - 40))
            if self.conn.execute("SELECT 1 FROM workers WHERE name=? AND status='online'", (name,)).fetchone():       # a second program on the same computer
                name = next(f"{name}#{k}" for k in range(2, 1000) if not self.conn.execute("SELECT 1 FROM workers WHERE name=? AND status='online'", (f"{name}#{k}",)).fetchone())
            self.conn.execute(
                "INSERT INTO workers(worker_id, name, ip, cpu_cores, threads, gpu_name, gpu_vram_mb, version, status, registered_at, last_heartbeat) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (wid, name, client_ip, int(data.get("cpu_cores", 1)), threads, str(data.get("gpu_name", "None"))[:64], int(data.get("gpu_vram_mb", 0)), str(data.get("version", "unknown"))[:24], "online", now, now))
            self.conn.commit()
        self.hive.tell("worker", name, f"上线：{threads} 线程，显卡 {str(data.get('gpu_name', 'None'))[:64]}")
        return {"ok": True, "worker_id": wid, "current_score": self.current_score()}

    def heartbeat(self, worker_id: str, total_moves: int) -> dict:
        """The answer is what the program on that computer shows to the people there."""
        now = time.time()
        with self.lock:
            w = self.conn.execute("SELECT name FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            self.conn.execute("UPDATE workers SET last_heartbeat=?, status='online', total_moves=MAX(total_moves, ?) WHERE worker_id=?", (now, int(total_moves), worker_id))
            self.conn.execute("UPDATE work_units SET expires_at=MAX(expires_at, ?) WHERE worker_id=? AND status='leased'", (now + float(self.policy["lease_timeout_sec"]), worker_id))
            self.conn.commit()
            if not w:
                return {"ok": False, "error": "unknown worker_id, register first"}
            mine = self.conn.execute("SELECT COUNT(*) AS wins, COALESCE(SUM(old_steps - new_steps), 0) AS saved FROM wins WHERE worker_name=?", (w["name"],)).fetchone()
            tasks = self.conn.execute("SELECT COALESCE(SUM(total_tasks), 0) FROM workers WHERE name=?", (w["name"],)).fetchone()[0]
            team = self.conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(threads), 0) AS threads FROM workers WHERE status='online'").fetchone()
            last = self.conn.execute("SELECT id, puzzle_id, old_steps, new_steps, worker_name FROM wins ORDER BY id DESC LIMIT 1").fetchone()
            rule, q = self.rule(w["name"]), self.hive.queen()
        return {
            "ok": True, "score": self.current_score(), "saved_24h": self.saved_since(86400), "computers": team["n"], "threads": team["threads"], "my_wins": mine["wins"], "my_saved": mine["saved"], "my_tasks": tasks,
            "queen": q["name"] if q and not q["vacant"] else "", "paused": bool(self.policy["paused"] or rule["paused"]), "max_threads": rule["max_threads"] if rule["max_threads"] is not None else -1,
            "speed": self.speed.get(w["name"], 0.0), "last_win": dict(last) if last else None,
        }

    def deregister_worker(self, worker_id: str):
        with self.lock:
            w = self.conn.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            self.conn.execute("UPDATE workers SET status='offline' WHERE worker_id=?", (worker_id,))
            self.conn.execute("UPDATE work_units SET status='reclaimed' WHERE worker_id=? AND status='leased'", (worker_id,))
            self.conn.commit()
        if w and w["status"] == "online":
            self.hive.tell("worker", w["name"], f"正常退出，共完成 {w['total_tasks']} 批")

    def _reclaim_expired(self):
        now = time.time()
        with self.lock:
            lost = self.conn.execute("SELECT name FROM workers WHERE status='online' AND last_heartbeat < ?", (now - 60,)).fetchall()
            self.conn.execute("UPDATE work_units SET status='reclaimed' WHERE status='leased' AND expires_at < ?", (now,))
            self.conn.execute("UPDATE workers SET status='stale' WHERE status='online' AND last_heartbeat < ?", (now - 60,))
            self.conn.commit()
        for r in lost:
            self.hive.tell("worker", r["name"], "失去联系，它没做完的任务会交给别的电脑")

    def rule(self, name) -> dict:
        r = self.conn.execute("SELECT * FROM worker_rules WHERE name=?", (name,)).fetchone()
        r = dict(r) if r else {"max_threads": None, "paused": 0, "strategies": None, "classes": None, "note": "", "set_by": ""}
        r["strategies"], r["classes"] = json.loads(r["strategies"] or "[]"), json.loads(r["classes"] or "[]")
        return r

    def measure(self):
        """Speed of one thread of every computer (1 = the middle one), from its attempts per second in the last six hours.
        rate(computer, kind of work) = speed(computer) x usual rate(kind): fitted by turns, because the computers do not all do the same work."""
        R = [(r["name"], r["kind"], math.log(r["m"] / r["t"]), r["t"]) for r in self.rows(
            """SELECT w.name AS name, u.strategy || '/' || u.class AS kind, SUM(u.moves) AS m, SUM(u.elapsed) AS t FROM work_units u JOIN workers w ON w.worker_id = u.worker_id
               WHERE u.status='done' AND u.completed_at > ? AND u.elapsed > 0 GROUP BY 1, 2""", (time.time() - 6 * 3600,)) if r["m"] and r["t"] > 2]
        total = {}
        for name, _, _, t in R:
            total[name] = total.get(name, 0) + t
        R = [r for r in R if total[r[0]] >= 60]
        speed, usual = {r[0]: 0.0 for r in R}, {}
        for _ in range(12):
            for side, other, me, you in ((usual, speed, 1, 0), (speed, usual, 0, 1)):
                part = {}
                for r in R:
                    x = part.setdefault(r[me], [0.0, 0.0])
                    x[0] += r[3] * (r[2] - other[r[you]])
                    x[1] += r[3]
                side.update({k: a / b for k, (a, b) in part.items()})
        mid = statistics.median(speed.values()) if speed else 0.0
        self.speed = {n: round(min(4.0, max(0.25, math.exp(v - mid))), 3) for n, v in speed.items()}

    def computers(self, hours=24) -> list:
        """One entry per computer name, the latest start of each."""
        now, out = time.time(), {}
        for w in self.rows("SELECT * FROM workers WHERE last_heartbeat > ? OR status='online' ORDER BY registered_at DESC", (now - hours * 3600,)):
            if w["name"] in out:
                for k in ("total_tasks", "total_wins", "total_moves"):
                    out[w["name"]][k] += w[k]
                continue
            with self.lock:
                w["rule"] = self.rule(w["name"])
            limit = 0 if w["rule"]["paused"] else min(w["threads"], w["rule"]["max_threads"] if w["rule"]["max_threads"] is not None else w["threads"])
            w["speed"], w["active_threads"] = self.speed.get(w["name"], 1.0), limit
            w["measured"], w["power"] = w["name"] in self.speed, round(limit * w["speed"], 1) if w["status"] == "online" else 0.0
            out[w["name"]] = w
        total = sum(w["power"] for w in out.values()) or 1
        for w in out.values():
            w["share"] = round(w["power"] / total, 3)
        return sorted(out.values(), key=lambda w: (w["status"] != "online", -w["power"]))

    # ---- the agents and their computers
    def place(self, ip) -> str:
        """Which computer an address stands for; the host itself has several."""
        ip = str(ip or "").split("%")[0].removeprefix("::ffff:")
        return "host" if ip.startswith("127.") or ip == "::1" or ip in OWN_ADDRESSES else ip

    def keepers(self) -> dict:
        """The agent that looks after each computer: of the agents on it the one that came first. The queen has no computer of her own, she has all of them."""
        queen, out = self.hive.crown_row().get("agent_id"), {}
        A = self.hive.rows("SELECT * FROM hive_agents WHERE gone=0 AND last_seen > ? ORDER BY joined_at", (time.time() - CROWN_IDLE,))
        for w in self.computers(24 * 30) if A else ():
            a = next((a for a in A if a["agent_id"] != queen and (a["home"].lower() == w["name"].lower() if a["home"] else self.place(a["place"]) == self.place(w["ip"]))), None)
            if a:
                out[w["name"]] = a
        return out

    def tell_keepers(self):
        old = self.recall("keepers") or {}
        new = {k: a for k, a in self.keepers().items() if old.get(k) != a["agent_id"]}
        if new:
            self.remember("keepers", {**old, **{k: a["agent_id"] for k, a in new.items()}})
            for k, a in new.items():
                self.hive.tell("agent", a["name"], f"现在是 {k} 的蜂皇，这台电脑归 TA 管", agent_id=a["agent_id"])

    # ---- giving out work
    def _choose(self, name: str, rule: dict):
        """What this computer does next: puzzle, strategy, seconds, parameters, label."""
        fits = lambda s, c: (not rule["strategies"] or s in rule["strategies"]) and (not rule["classes"] or c in rule["classes"])
        P = self.policy
        for q in self.conn.execute("""SELECT q.*, p.class AS c FROM injected_queue q JOIN puzzles p ON p.puzzle_id = q.puzzle_id WHERE q.remaining > 0 AND COALESCE(q.worker, '') IN ('', ?)
                                      ORDER BY COALESCE(q.worker, '') = '', q.urgent DESC, q.last_at, q.id LIMIT 300""", (name,)).fetchall():
            if q["worker"] or fits(q["strategy"], q["c"]):
                self.conn.execute("UPDATE injected_queue SET remaining = remaining - 1, last_at = ? WHERE id=?", (time.time(), q["id"]))
                return q["puzzle_id"], q["strategy"], float(q["seconds"]), json.loads(q["params_json"] or "{}"), q["tag"] or ""

        speed, paused, prio, gw = self.speed.get(name, 1.0), set(P["paused_puzzles"]), P["priority_puzzles"], P["group_weights"]
        strategies = {s: float(w) for s, w in P["strategy_weights"].items() if s in STRATEGIES and float(w) > 0 and (not rule["strategies"] or s in rule["strategies"])} or {s: 1.0 for s in rule["strategies"] or STRATEGIES}
        strat = self.rng.choices(list(strategies), list(strategies.values()))[0]
        table = {}
        for r in self.conn.execute("SELECT puzzle_id, class, group_name, part, leases_since, best_near_peak, current_steps, last_improved_at FROM puzzles"):
            if r["puzzle_id"] not in paused and r["puzzle_id"] in self.puzzles:
                table.setdefault(r["class"], []).append(r)
        weights = {c: float(P["class_weights"].get(c, 0)) * speed ** AFFINITY.get(c, 0) for c in table if not rule["classes"] or c in rule["classes"]}
        if not any(w > 0 for w in weights.values()):
            weights = {c: 1.0 for c in weights or table}
        cls = self.rng.choices(list(weights), list(weights.values()))[0]
        steps, lately = [r["current_steps"] for r in table[cls]], time.time() - 43200
        middle, spread = statistics.fmean(steps), statistics.pstdev(steps) or 1.0

        def weight(r):
            w = (1 + 0.10 * r["leases_since"]) ** -0.8           # tried less since its last improvement: more
            w *= math.exp(LONGER * min(2.0, max(-2.0, (r["current_steps"] - middle) / spread))) * (JUST_IMPROVED if r["last_improved_at"] > lately else 1.0)
            if strat == "register_rescue":
                w *= 8.0 if r["best_near_peak"] <= 50 else 0.3
            if strat == "recombine":
                w *= 1.0 if self.elites.get(r["puzzle_id"]) else 0.1
            if gw:
                w *= float(gw.get(r["group_name"], 0)) + 1e-9
            return w * max(0.01, float(prio.get(r["puzzle_id"], 1.0)))

        pick = self.rng.choices(table[cls], [weight(r) for r in table[cls]])[0]["puzzle_id"]
        seconds = float(P["default_seconds"]) * min(2.0, max(0.75, 1 / speed))                   # a slow computer needs longer for the same number of attempts
        if name not in self.speed:
            seconds = min(seconds, 6.0)                                                          # a new computer: short tasks until its speed is known
        return pick, strat, round(seconds, 1), dict(P["strategy_params"].get(strat, {})), ""

    def lease_work(self, worker_id: str, slot: int = 0) -> dict:
        now = time.time()
        self._reclaim_expired()
        with self.lock:
            w = self.conn.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            if not w:                                            # known to an earlier database of this host
                return {"ok": False, "wait": 1, "error": "unknown worker_id, register first"}
            self.conn.execute("UPDATE workers SET last_heartbeat=?, status='online' WHERE worker_id=?", (now, worker_id))
            rule = self.rule(w["name"])
            if self.policy["paused"] or rule["paused"] or (rule["max_threads"] is not None and slot >= rule["max_threads"]):
                self.conn.commit()
                return {"ok": False, "wait": 5, "error": "paused by the queen or the owner"}

            again, origin = None, "best"                         # work that another computer did not finish, if the program has not changed since
            for r in self.conn.execute("""SELECT u.*, p.class AS c FROM work_units u JOIN puzzles p ON u.puzzle_id = p.puzzle_id AND u.program_hash = p.program_hash
                                          WHERE u.status = 'reclaimed' ORDER BY u.leased_at LIMIT 40""").fetchall():
                if (not rule["strategies"] or r["strategy"] in rule["strategies"]) and (not rule["classes"] or r["c"] in rule["classes"]):
                    again = r
                    break
            if again:
                lease_id, pid, strat, seed, count, params = again["lease_id"], again["puzzle_id"], again["strategy"], again["seed_start"], again["seed_count"], json.loads(again["params_json"])
                seconds = float(params.pop("_seconds", self.policy["default_seconds"]))
                self.conn.execute("UPDATE work_units SET status='leased', worker_id=?, slot=?, leased_at=?, expires_at=? WHERE lease_id=?", (worker_id, int(slot), now, now + max(float(self.policy["lease_timeout_sec"]), 3 * seconds), lease_id))
                pz = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
            else:
                pid, strat, seconds, params, tag = self._choose(w["name"], rule)
                pz = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
                ph, count = pz["program_hash"], 1
                r = self.conn.execute("SELECT next_seed FROM seed_cursors WHERE puzzle_id=? AND program_hash=? AND strategy=?", (pid, ph, strat)).fetchone()
                seed = int(r["next_seed"]) if r else self.seed_base
                self.conn.execute("""INSERT INTO seed_cursors(puzzle_id, program_hash, strategy, next_seed) VALUES(?,?,?,?)
                                     ON CONFLICT(puzzle_id, program_hash, strategy) DO UPDATE SET next_seed=excluded.next_seed""", (pid, ph, strat, seed + count))
                lease_id = f"L_{uuid.uuid4().hex[:12]}"
                self.conn.execute(
                    """INSERT INTO work_units(lease_id, work_key, puzzle_id, program_hash, strategy, seed_start, seed_count, params_json, worker_id, status, leased_at, expires_at, class, tag, slot)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (lease_id, f"{pid}:{ph}:{strat}:{seed}", pid, ph, strat, seed, count, pack({**params, "_seconds": seconds}), worker_id, "leased", now,
                     now + max(float(self.policy["lease_timeout_sec"]), 3 * seconds), pz["class"], tag, int(slot)))
                self.conn.execute("UPDATE puzzles SET total_leases = total_leases + 1, leases_since = leases_since + 1 WHERE puzzle_id=?", (pid,))
            elites = [json.loads(r["program_json"]) for r in self.conn.execute(
                "SELECT program_json FROM elite_pool WHERE puzzle_id=? AND length <= ? ORDER BY RANDOM() LIMIT 6", (pid, int(pz["current_steps"]))).fetchall()]
            program = json.loads(pz["program_json"])
            if strat != "recombine" and elites and self.rng.random() < float(self.policy.get("variety", 0)):      # begins somewhere else: another program of the same length
                program, elites[0], origin = elites[0], program, "other"
            self.conn.execute("UPDATE work_units SET origin=? WHERE lease_id=?", (origin, lease_id))
            self.conn.commit()

        p = self.puzzles[pid]
        return {
            "ok": True, "lease_id": lease_id, "puzzle_id": pid, "class": pz["class"], "score": self.current_score(), "group": pz["group_name"], "registers": p.registers, "limit": p.limit, "start": list(p.start), "targets": list(p.targets),
            "program": program, "elites": elites, "strategy": strat, "seed_start": seed, "seed_count": count, "seconds": seconds, "params": params,
        }

    def submit_result(self, data: dict) -> dict:
        worker_id, lease_id, pid = (str(data.get(k, "")) for k in ("worker_id", "lease_id", "puzzle_id"))
        if pid not in self.puzzles:
            return {"ok": False, "error": "unknown puzzle"}
        moves, now, length = max(0, int(data.get("moves", 0))), time.time(), 0
        prog = data.get("program") if data.get("improved") else None
        if prog is not None:
            try:
                length = core.check(self.puzzles[pid], prog)
            except ValueError as e:
                self.log_brain("verifier", "reject_invalid", f"{pid} from {worker_id}: {e}")
        good = []                                                # other programs of the same length
        for el in (data.get("elites") or [])[:5]:
            try:
                good.append((str(el["value_hash"])[:40], core.run(self.puzzles[pid], el["program"]), el["program"]))
            except (ValueError, KeyError, TypeError):
                continue

        with self.lock:
            wu = self.conn.execute("SELECT * FROM work_units WHERE lease_id=?", (lease_id,)).fetchone()
            w = self.conn.execute("SELECT name FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            name, strat, seed = w["name"] if w else worker_id or "?", wu["strategy"] if wu else "unknown", int(wu["seed_start"]) if wu else 0
            saved = self._new_best(pid, prog, length, name, strat, seed, worker_id) if length else 0
            pz, added = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone(), 0
            if pz:
                for vh, n, program in good:
                    if n <= pz["current_steps"]:
                        added += self.conn.execute("INSERT OR IGNORE INTO elite_pool(puzzle_id, value_hash, length, program_json, source_worker, strategy, created_at) VALUES(?,?,?,?,?,?,?)",
                                                   (pid, vh, n, pack(program), name, strat, now)).rowcount
                self.elites[pid] = self.elites.get(pid, 0) + added
                near_peak, near_len = int(data.get("best_near_peak", 999)), int(data.get("best_near_len", 9999))
                if near_len < pz["current_steps"] and near_peak < pz["best_near_peak"]:              # shorter, but needs too many registers
                    self.conn.execute("UPDATE puzzles SET best_near_peak=?, best_near_len=? WHERE puzzle_id=?", (near_peak, near_len, pid))
                self.conn.execute("UPDATE puzzles SET total_moves = total_moves + ? WHERE puzzle_id=?", (moves, pid))
            if wu:
                took = now - wu["leased_at"]
                try:
                    took = min(took, max(0.0, float(data.get("elapsed_sec") or took)))
                except (TypeError, ValueError):
                    pass
                self.conn.execute("UPDATE work_units SET status='done', completed_at=?, moves=?, best_len=?, improved=?, elites_found=?, elapsed=?, saved=? WHERE lease_id=?",
                                  (now, moves, int(data.get("best_len", 0)), int(saved > 0), added, took, saved, lease_id))
            self.conn.execute("UPDATE workers SET last_heartbeat=?, status='online', total_tasks = total_tasks + 1, total_moves = total_moves + ?, total_wins = total_wins + ? WHERE worker_id=?",
                              (now, moves if not w else 0, int(saved > 0), worker_id))
            self.conn.commit()
        if saved:
            self.report_win(pid, length + saved, length, name, strat)
        return {"ok": True, "accepted_win": saved > 0, "elites_added": added, "score": self.current_score()}

    def report_win(self, pid, old, new, who, strat):
        text = f"{pid}：{old} → {new}（{who}，{strat}），总分 {self.current_score():,}"
        self.log_brain("swarm", "WIN", text)
        self.hive.tell("win", who, text)
        if not self.quiet:
            print(f"★ [{now_iso()}] {text}", flush=True)

    # ---- orders of the queen. dry: only says what would happen, or raises Refused
    def do(self, order: dict, actor: str, dry: bool = False) -> str:
        if not isinstance(order, dict):
            raise Refused('一条命令要写成 {"do": "assign", ...}。')
        kinds = {"assign": self.order_assign, "set_policy": self.order_policy, "set_worker": self.order_worker, "cancel": self.order_cancel}
        if order.get("do") not in kinds:
            raise Refused(f"不认识的命令 {order.get('do')!r}，可用的有：{'、'.join(kinds)}。")
        return kinds[order["do"]]({k: v for k, v in order.items() if k not in ("do", "agent_id")}, actor, dry)

    def puzzle_id(self, x) -> str:
        pid = f"scored_{int(x):04d}" if str(x).strip().isdigit() else str(x).strip()
        if pid not in self.puzzles:
            raise Refused(f"没有题目 {x!r}。写题号就行，例如 865。")
        return pid

    def pick_puzzles(self, how: dict) -> list:
        """how: class (one or several), count, by = room | fresh | stuck | long | near | random"""
        cls = how.get("class") or [c for c in core.CLASSES if c != "done"]
        cls = [cls] if isinstance(cls, str) else list(cls)
        if set(cls) - set(core.CLASSES):
            raise Refused(f"没有这样的类别。可用的有：{'、'.join(core.CLASSES)}。")
        count, by = number(how.get("count", 10), 1, 300, "count", int), how.get("by", "room")
        R = [r for r in self.puzzle_list(cls) if r["puzzle_id"] not in self.policy["paused_puzzles"]]
        keys = {"room": lambda r: -r["per_target"], "fresh": lambda r: r["leases_since"], "stuck": lambda r: -r["leases_since"], "long": lambda r: -r["steps"], "near": lambda r: r["near_peak"], "random": lambda r: self.rng.random()}
        if by not in keys:
            raise Refused(f"by 只能是：{'、'.join(keys)}。")
        if by == "near":
            R = [r for r in R if r["near_peak"] <= 60]
        return [r["puzzle_id"] for r in sorted(R, key=keys[by])[:count]]

    def params(self, given) -> dict:
        out = {}
        for k, v in (given or {}).items():
            if k not in PARAMS:
                raise Refused(f"没有参数 {k!r}。可用的有：" + "；".join(f"{n}（{t}，{a}-{b}）" for n, (a, b, _, t) in PARAMS.items()) + "。")
            out[k] = number(v, *PARAMS[k][:2], k, PARAMS[k][2])
        return out

    def order_assign(self, a, actor, dry):
        extra = set(a) - {"puzzles", "pick", "strategy", "params", "seconds", "times", "worker", "tag", "urgent", "note"}
        if extra:
            raise Refused(f"assign 没有这些项：{'、'.join(sorted(extra))}。")
        ids = a.get("puzzles") or []
        ids = [self.puzzle_id(x) for x in (ids if isinstance(ids, (list, tuple)) else str(ids).replace(",", " ").split())]
        if a.get("pick"):
            ids += self.pick_puzzles(a["pick"])
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise Refused('没有选到题目。写 puzzles=[865, 445]，或者 pick={"class": "i50", "count": 10, "by": "room"}。')
        strategies = a.get("strategy") or "core_holdout"
        strategies = [strategies] if isinstance(strategies, str) else list(strategies)
        for s in strategies:
            if s not in STRATEGIES:
                raise Refused(f"没有策略 {s!r}。可用的有：{'、'.join(STRATEGIES)}。")
        params, seconds = self.params(a.get("params")), number(a.get("seconds") or self.policy["default_seconds"], 1, 600, "seconds")
        times, worker, tag = number(a.get("times", 1), 1, 1000, "times", int), str(a.get("worker") or ""), str(a.get("tag") or "")[:40]
        if worker and not self.rows("SELECT 1 FROM workers WHERE name=? LIMIT 1", (worker,)):
            raise Refused(f"没有叫 {worker!r} 的电脑。")
        total = len(ids) * len(strategies) * times
        if total > 20000:
            raise Refused(f"一次最多 20000 批，这里有 {total} 批。")
        threads = sum(w["active_threads"] for w in self.computers() if w["status"] == "online" and (not worker or w["name"] == worker))
        text = f"派 {total} 批：{len(ids)} 题 × {'、'.join(strategies)} × {times} 次，每批 {seconds:g} 秒" + (f"，参数 {pack(params)}" if params else "") + (f"，只给 {worker}" if worker else "") + (f"，标签 {tag}" if tag else "")
        text += f"。按现在的 {threads} 线程约需 {total * seconds / threads / 60:.0f} 分钟" if threads else "。现在没有电脑在线，会先排着"
        text += "（" + "、".join(x.removeprefix("scored_") for x in ids[:12]) + ("…" if len(ids) > 12 else "") + "）"
        if not dry:
            with self.lock:
                for s in strategies:
                    for pid in ids:
                        self.conn.execute("INSERT INTO injected_queue(puzzle_id, strategy, seconds, params_json, remaining, total, created_at, note, worker, tag, actor, urgent, last_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                          (pid, s, seconds, pack({**self.policy["strategy_params"].get(s, {}), **params}), times, times, time.time(), str(a.get("note") or "")[:300], worker, tag, actor, int(bool(a.get("urgent"))), self.rng.random()))
                self.conn.commit()
            self.log_brain(actor, "assign", text)
        return text

    def order_cancel(self, a, actor, dry):
        tag, where, args = a.get("tag"), "remaining > 0", []
        if tag:
            where, args = where + " AND tag=?", [str(tag)]
        elif a.get("puzzles"):
            ids = [self.puzzle_id(x) for x in (a["puzzles"] if isinstance(a["puzzles"], (list, tuple)) else [a["puzzles"]])]
            where, args = where + f" AND puzzle_id IN ({','.join('?' * len(ids))})", ids
        elif not a.get("all"):
            raise Refused("要撤哪些？写 tag、puzzles，或者 all=true。")
        if a.get("worker"):
            where, args = where + " AND worker=?", [*args, str(a["worker"])]
        n = self.rows(f"SELECT COALESCE(SUM(remaining), 0) AS n FROM injected_queue WHERE {where}", args)[0]["n"]
        if not dry:
            with self.lock:
                self.conn.execute(f"UPDATE injected_queue SET remaining=0 WHERE {where}", args)
                self.conn.commit()
            self.log_brain(actor, "cancel", f"{n} {tag or ''}")
        return f"撤掉还没派出的 {n} 批" + (f"（标签 {tag}）" if tag else "")

    def order_worker(self, a, actor, dry):
        name = str(a.get("worker") or "")
        have = [w["name"] for w in self.computers(24 * 30)]
        if name not in have:
            raise Refused(f"没有叫 {name!r} 的电脑。有：{'、'.join(have) or '（还没有电脑接入）'}。")
        with self.lock:
            r = {"max_threads": None, "paused": 0, "strategies": [], "classes": [], "note": ""} if a.get("reset") else self.rule(name)
        if a.get("max_threads") is not None:
            r["max_threads"] = number(a["max_threads"], 0, 1024, "max_threads", int)
        if a.get("paused") is not None:
            r["paused"] = int(bool(a["paused"]))
        for k, known in (("strategies", STRATEGIES), ("classes", core.CLASSES)):
            if a.get(k) is not None:
                r[k] = [a[k]] if isinstance(a[k], str) else list(a[k])
                if set(r[k]) - set(known):
                    raise Refused(f"{k} 只能从这些里选：{'、'.join(known)}。")
        r["note"] = str(a.get("note") or r["note"] or "")[:200]
        text = f"{name}：" + "，".join(([ "暂停"] if r["paused"] else []) + ([f"最多 {r['max_threads']} 线程"] if r["max_threads"] is not None else []) + ([f"只做 {'、'.join(r['strategies'])}"] if r["strategies"] else [])
                                       + ([f"只做 {'、'.join(r['classes'])} 类的题"] if r["classes"] else []) or ["不限制"])
        if not dry:
            with self.lock:
                self.conn.execute("INSERT OR REPLACE INTO worker_rules(name, max_threads, paused, strategies, classes, note, set_by) VALUES(?,?,?,?,?,?,?)",
                                  (name, r["max_threads"], r["paused"], pack(r["strategies"]), pack(r["classes"]), r["note"], actor if r["max_threads"] is not None or r["paused"] or r["strategies"] or r["classes"] else ""))
                self.conn.commit()
            self.log_brain(actor, "set_worker", text)
        return text

    def order_policy(self, a, actor, dry):
        P, said = json.loads(json.dumps(self.policy)), []

        def weights(k, known, what):
            if a.get(k) is None:
                return
            if not isinstance(a[k], dict) or set(a[k]) - set(known):
                raise Refused(f"{k} 要写成 {{名称: 权重}}，名称只能是：{'、'.join(known)}。")
            given, old = {n: number(v, 0, 1000, n) for n, v in a[k].items()}, {n: float(P[k].get(n, 0)) for n in known if n not in a[k]}
            total, rest = sum(given.values()), sum(old.values())
            whole = 1.0 if total <= 1.001 else 100.0             # shares of 1 or of 100: what is not named divides up the remainder
            if total > 100.1 or not old or not rest:
                whole = total
            if not total and not rest:
                raise Refused(f"{k} 不能全是 0。")
            P[k] = {n: round(given[n] / whole if n in given else (1 - total / whole) * old[n] / rest, 4) for n in known} if whole else given
            said.append(what + " " + " ".join(f"{n}={v:.0%}" for n, v in sorted(P[k].items(), key=lambda x: -x[1]) if v))
        weights("class_weights", core.CLASSES, "题型")
        weights("strategy_weights", STRATEGIES, "策略")
        if a.get("group_weights") is not None:
            P["group_weights"] = {str(k): number(v, 0, 1000, str(k)) for k, v in a["group_weights"].items()}
            said.append(f"分组 {pack(P['group_weights'])}")
        for k in ("seconds", "default_seconds"):
            if a.get(k) is not None:
                P["default_seconds"] = number(a[k], 1, 600, k)
                said.append(f"每批 {P['default_seconds']:g} 秒")
        if a.get("variety") is not None:
            P["variety"] = number(a["variety"], 0, 1, "variety")
            said.append(f"{P['variety']:.0%} 的任务换一个等长解当起点")
        if a.get("lease_timeout_sec") is not None:
            P["lease_timeout_sec"] = number(a["lease_timeout_sec"], 30, 3600, "lease_timeout_sec")
        if a.get("paused") is not None:
            P["paused"] = bool(a["paused"])
            said.append("全体暂停" if P["paused"] else "全体继续")
        prio = a.get("priority") if a.get("priority") is not None else a.get("priority_puzzles")
        if prio is not None:
            for x, v in (prio.items() if isinstance(prio, dict) else [(p["puzzle"], p["factor"]) for p in prio]):
                P["priority_puzzles"][self.puzzle_id(x)] = number(v, 0.01, 1000, f"{x} 的倍数")
            P["priority_puzzles"] = {k: v for k, v in P["priority_puzzles"].items() if v != 1}
            said.append(f"优先题 {pack({k.removeprefix('scored_'): v for k, v in P['priority_puzzles'].items()})}")
        if a.get("paused_puzzles") is not None:
            P["paused_puzzles"] = sorted({self.puzzle_id(x) for x in a["paused_puzzles"]})
        if a.get("pause"):
            P["paused_puzzles"] = sorted(set(P["paused_puzzles"]) | {self.puzzle_id(x) for x in a["pause"]})
        if a.get("resume"):
            P["paused_puzzles"] = [] if a["resume"] == ["all"] else sorted(set(P["paused_puzzles"]) - {self.puzzle_id(x) for x in a["resume"]})
        if any(a.get(k) is not None for k in ("paused_puzzles", "pause", "resume")):
            said.append(f"跳过 {len(P['paused_puzzles'])} 题")
        given = a.get("strategy_params") or {}
        for s, v in given.items() if isinstance(given, dict) else [(x.get("strategy"), {k: v for k, v in x.items() if k != "strategy"}) for x in given]:
            if s not in STRATEGIES:
                raise Refused(f"没有策略 {s!r}。")
            P["strategy_params"][s] = {**P["strategy_params"].get(s, {}), **self.params(v)}
            said.append(f"{s} 参数 {pack(P['strategy_params'][s])}")
        if not said:
            raise Refused("没有要改的内容。可以改：class_weights、strategy_weights、strategy_params、seconds、variety、priority、pause、resume、paused。")
        text = "改策略：" + "；".join(said) + (f"（{str(a['note'])[:300]}）" if a.get("note") else "")
        if not dry:
            with self.lock:
                self.policy = P
                self.remember("policy", P)
            self.log_brain(actor, "set_policy", text)
        return text

    # ---- the interface of version 2 (brain_cli.py, ai_brain_agent.py)
    def update_policy(self, patch: dict, actor: str = "ai_brain") -> dict:
        if actor == "adaptive_brain" and self.hive.in_charge():
            return {"ok": False, "skipped": True, "error": f"蜂王 {self.hive.queen()['name']} 在指挥，自动调优待命"}
        try:
            text = self.order_policy({k: v for k, v in patch.items() if k != "actor"}, actor, False)
        except Refused as e:
            return {"ok": False, "error": str(e)}
        self.tuned_at = time.time()                              # somebody else looks after the weights: no adjusting of our own
        return {"ok": True, "text": text, "policy": self.policy}

    def inject_tasks(self, data: dict, actor: str = "ai_brain") -> dict:
        ids = data.get("puzzle_ids") or ([data["puzzle_id"]] if "puzzle_id" in data else [])
        try:
            self.order_assign({"puzzles": ids, "strategy": data.get("strategy"), "times": data.get("count", 1), "seconds": data.get("seconds"), "params": data.get("params"), "note": data.get("note")}, actor, False)
        except Refused as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "inserted": len(ids), "total_units": len(ids) * int(data.get("count", 1))}

    def inject_program(self, data: dict, actor: str = "ai_brain") -> dict:
        try:
            pid = self.puzzle_id(data.get("puzzle_id", ""))
            r = self.hand_in(pid, data.get("program"), actor)
        except (Refused, ValueError) as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "accepted_win": r["saved"] > 0, "score": self.current_score(), **r}

    def hand_in(self, pid, prog, who) -> dict:
        """A program that an agent has made itself."""
        n = core.check(self.puzzles[pid], prog)
        saved = self._new_best(pid, prog, n, who, "agent")
        best = self.rows("SELECT current_steps FROM puzzles WHERE puzzle_id=?", (pid,))[0]["current_steps"]
        added = 0
        if n <= best:                                            # also useful if it only ties: recombine lives on different programs
            with self.lock:
                added = self.conn.execute("INSERT OR IGNORE INTO elite_pool(puzzle_id, value_hash, length, program_json, source_worker, strategy, created_at) VALUES(?,?,?,?,?,?,?)", (pid, self.value_hash(pid, prog), n, pack(prog), who, "agent", time.time())).rowcount
                self.elites[pid] = self.elites.get(pid, 0) + added
                self.conn.commit()
        if saved:
            self.report_win(pid, n + saved, n, who, "agent")
        return {"steps": n, "best": best, "saved": saved, "kept": bool(added)}

    # ---- looking at things
    def puzzle_list(self, classes=None) -> list:
        """per_target: steps for each target. The puzzles with the most have improved most often so far."""
        R = self.rows("SELECT * FROM puzzles")
        for r in R:
            p = self.puzzles[r["puzzle_id"]]
            r["targets"] = len(set(p.targets) - set(p.start))
        return [{"puzzle_id": r["puzzle_id"], "class": r["class"], "steps": r["current_steps"], "targets": r["targets"], "per_target": round(r["current_steps"] / max(1, r["targets"]), 2),
                 "saved": r["baseline_steps"] - r["current_steps"], "leases": r["total_leases"], "leases_since": r["leases_since"], "near_peak": r["best_near_peak"], "near_len": r["best_near_len"],
                 "elites": self.elites.get(r["puzzle_id"], 0), "last_improved": r["last_improved_at"]} for r in R if not classes or r["class"] in classes]

    def yields(self, by="strategy", hours=24.0, tag="", worker="") -> list:
        keys = {"strategy": "u.strategy", "class": "u.class", "worker": "w.name", "tag": "u.tag", "params": "u.strategy || ' ' || u.params_json", "puzzle": "u.puzzle_id", "origin": "u.origin"}
        if by not in keys:
            raise Refused(f"by 只能是：{'、'.join(keys)}。")
        where, args = "u.status='done' AND u.completed_at > ?", [time.time() - 3600 * hours]
        for column, value in (("u.tag", tag), ("w.name", worker)):
            if value:
                where, args = where + f" AND {column}=?", [*args, value]
        return self.rows(f"""SELECT {keys[by]} AS k, COUNT(*) AS tasks, SUM(u.elapsed) / 3600.0 AS core_hours, SUM(u.saved) AS saved, SUM(u.improved) AS wins, SUM(u.elites_found) AS elites, SUM(u.moves) AS moves
                             FROM work_units u LEFT JOIN workers w ON w.worker_id = u.worker_id WHERE {where} GROUP BY 1 ORDER BY saved DESC, wins DESC, elites * 1.0 / COUNT(*) DESC LIMIT 60""", args)

    def queue(self) -> list:
        return self.rows("""SELECT tag, actor, strategy, worker, seconds, COUNT(DISTINCT puzzle_id) AS puzzles, SUM(remaining) AS remaining, SUM(MAX(total, remaining)) AS total
                            FROM injected_queue WHERE remaining > 0 GROUP BY tag, actor, strategy, worker, seconds ORDER BY MIN(id) LIMIT 40""")

    def saved_since(self, seconds) -> int:
        return int(self.rows("SELECT COALESCE(SUM(old_steps - new_steps), 0) AS n FROM wins WHERE at > ?", (time.time() - seconds,))[0]["n"])

    def get_brain_state(self) -> dict:
        self._reclaim_expired()
        W, now = self.computers(), time.time()
        online = [w for w in W if w["status"] == "online"]
        one = lambda q, *a: int(self.rows(f"SELECT COALESCE({q}", a)[0]["n"] or 0)
        moves = self.rows("SELECT COALESCE(SUM(moves), 0) AS m FROM work_units WHERE status='done' AND completed_at > ?", (now - 600,))[0]["m"]
        score, uptime = self.current_score(), max(1.0, now - self.start_time)
        return {
            "time": now_iso(), "version": VERSION, "mode": self.data.mode, "uptime_sec": round(uptime, 1), "current_score": score, "start_score": self.start_score, "session_saved": self.start_score - score,
            "saved_24h": self.saved_since(86400), "online_workers": len(online), "total_threads": sum(w["threads"] for w in online), "active_threads": sum(w["active_threads"] for w in online), "power": round(sum(w["power"] for w in online), 1),
            "active_leases": one("COUNT(*), 0) AS n FROM work_units WHERE status='leased'"), "done_tasks": one("COUNT(*), 0) AS n FROM work_units WHERE status='done'"),
            "elites_in_pool": one("COUNT(*), 0) AS n FROM elite_pool"), "injected_pending": one("SUM(remaining), 0) AS n FROM injected_queue WHERE remaining > 0"),
            "total_moves": sum(w["total_moves"] for w in W), "avg_moves_per_sec": round(moves / min(600.0, uptime), 1),
            "workers": [{k: w[k] for k in ("worker_id", "name", "ip", "cpu_cores", "threads", "active_threads", "gpu_name", "gpu_vram_mb", "status", "total_moves", "total_tasks", "total_wins", "last_heartbeat", "speed", "measured", "power", "share", "rule")} for w in W],
            "class_stats": {r["class"]: r for r in self.rows("SELECT class, COUNT(*) AS count, SUM(current_steps) AS steps, SUM(baseline_steps - current_steps) AS saved_vs_base, SUM(total_leases) AS leases FROM puzzles GROUP BY class")},
            "group_stats": {r["group_name"]: r for r in self.rows("""SELECT group_name, COUNT(*) AS count, SUM(current_steps) AS steps, SUM(baseline_steps - current_steps) AS saved_vs_base,
                SUM(CASE WHEN current_steps = baseline_steps AND part='main' THEN 1 ELSE 0 END) AS main_tied, SUM(total_leases) AS leases FROM puzzles GROUP BY group_name""")},
            "strategy_stats": {r["strategy"]: r for r in self.rows("""SELECT strategy, COUNT(*) AS tasks, COALESCE(SUM(moves),0) AS moves, COALESCE(SUM(improved),0) AS wins, COALESCE(SUM(elites_found),0) AS elites,
                COALESCE(SUM(completed_at - leased_at), 0) AS wall_sec, COALESCE(SUM(saved),0) AS saved FROM work_units WHERE status='done' GROUP BY strategy""")},
            "near_peak_puzzles": self.rows("SELECT puzzle_id, group_name, class, current_steps, best_near_len, best_near_peak, total_leases FROM puzzles WHERE best_near_peak <= 50 ORDER BY best_near_peak, total_leases LIMIT 15"),
            "top_unimproved_main": self.rows("SELECT puzzle_id, group_name, class, current_steps, total_leases, total_moves FROM puzzles WHERE part='main' AND class <> 'done' AND current_steps = baseline_steps ORDER BY current_steps DESC LIMIT 15"),
            "recent_wins": self.rows("SELECT ts, puzzle_id, group_name, old_steps, new_steps, worker_name, strategy, seed_start FROM wins ORDER BY id DESC LIMIT 15"),
            "running": self.running(), "queue": self.queue(), "policy": self.policy, "recent_brain_log": self.rows("SELECT ts, actor, action, detail FROM brain_log ORDER BY id DESC LIMIT 12"),
        }

    def running(self) -> list:
        """What every thread of the computers is doing at the moment."""
        now, out = time.time(), []
        for r in self.rows("""SELECT w.name AS worker, u.slot, u.puzzle_id, u.class, u.strategy, u.tag, u.leased_at, u.params_json FROM work_units u JOIN workers w ON w.worker_id = u.worker_id
                              WHERE u.status='leased' AND w.status='online' ORDER BY w.name, u.slot LIMIT 2000"""):
            seconds = float(json.loads(r.pop("params_json")).get("_seconds", 0) or 0)
            out.append({**r, "leased_at": round(r["leased_at"], 1), "passed": round(now - r["leased_at"], 1), "seconds": seconds})
        return out

    def history(self) -> dict:
        """The total score over time, with the runs before this host."""
        points = [list(p) for p in self.past["history"]]
        points += [[r["at"], r["score"]] for r in self.rows("SELECT at, score FROM score_log WHERE at > ? ORDER BY at", (points[-1][0] if points else 0,))]
        out = []
        for i, (t, s) in enumerate(points):                      # only the changes, and not more than one a minute
            if out and s == out[-1][1]:
                continue
            if out and i + 1 < len(points) and t - out[-1][0] < 60:
                out[-1][1] = s
            else:
                out.append([round(t), s])
        score = self.current_score()
        return {"start": self.past["start"] or (out[0][1] if out else score), "score": score, "goals": self.past["goals"], "points": out[-1500:] + [[round(time.time()), score]], "host_since": round(self.start_time)}

    def puzzle_map(self) -> dict:
        """All puzzles in short: number, class, steps, steps saved since the public level, tasks, tasks since the last improvement, time of it, near miss (steps, registers), other programs."""
        public, order = self.past["public"], list(core.CLASSES)
        return {"classes": order, "notes": core.CLASS_NOTES, "rows": [
            [int(r["puzzle_id"][-4:]), order.index(r["class"]) if r["class"] in order else len(order) - 1, r["current_steps"], max(0, int(public.get(r["puzzle_id"], r["baseline_steps"])) - r["current_steps"]), r["total_leases"], r["leases_since"],
             round(r["last_improved_at"]), r["best_near_len"] if r["best_near_peak"] < 99 else 0, r["best_near_peak"] if r["best_near_peak"] < 99 else 0, self.elites.get(r["puzzle_id"], 0)]
            for r in self.rows("SELECT puzzle_id, class, current_steps, baseline_steps, total_leases, leases_since, last_improved_at, best_near_len, best_near_peak FROM puzzles ORDER BY puzzle_id")]}

    def experience(self) -> dict:
        """What has been learned up to now, in the form of the file of experience: for a package that goes to another computer."""
        good, near, now = {}, {}, {r["puzzle_id"]: r["current_steps"] for r in self.rows("SELECT puzzle_id, current_steps FROM puzzles")}
        for r in self.rows("SELECT puzzle_id, length, program_json FROM elite_pool ORDER BY created_at DESC"):
            if r["length"] == now.get(r["puzzle_id"]) and len(good.setdefault(r["puzzle_id"], [])) < 8:
                good[r["puzzle_id"]].append(json.loads(r["program_json"]))
        for r in self.rows("SELECT puzzle_id, length, graph_json FROM near_pool ORDER BY length, created_at DESC"):
            if r["length"] < now.get(r["puzzle_id"], 0) and len(near.setdefault(r["puzzle_id"], [])) < 12:
                near[r["puzzle_id"]].append(json.loads(r["graph_json"]))
        return {"version": 1, "made": round(time.time()), "score": self.current_score(), "start": self.past["start"], "goals": self.past["goals"], "public": self.past["public"], "class": self.past["class"],
                "history": self.history()["points"], "programs": {k: v for k, v in good.items() if v}, "near": {k: v for k, v in near.items() if v},
                "lessons": [{"key": r["key"] or f"n{r['id']}-{round(r['at'])}", "kind": r["kind"], "title": r["title"], "text": r["text"]} for r in self.rows("SELECT * FROM hive_lessons WHERE gone=0 ORDER BY id")]}

    def note_score(self):
        score = self.current_score()
        if score != self.noted:
            with self.lock:
                self.conn.execute("INSERT INTO score_log(at, score) VALUES(?,?)", (time.time(), score))
                self.conn.commit()
            self.noted = score

    def get_puzzle_detail(self, pid: str) -> dict:
        try:
            pid = self.puzzle_id(pid)
        except Refused as e:
            return {"ok": False, "error": str(e)}
        r, p = next((x for x in self.rows("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,))), None), self.puzzles[pid]
        if not r:
            return {"ok": False, "error": "no program for this puzzle yet"}
        info = next(x for x in self.puzzle_list() if x["puzzle_id"] == pid)
        return {
            "ok": True, "puzzle_id": pid, "group": r["group_name"], "part": r["part"], "family": r["family"], "class": r["class"], "registers": p.registers, "limit": p.limit, "start_count": len(p.start), "target_count": len(p.targets),
            "baseline_steps": r["baseline_steps"], "current_steps": r["current_steps"], "per_target": info["per_target"], "program_hash": r["program_hash"], "total_leases": r["total_leases"], "leases_since": r["leases_since"],
            "total_moves": r["total_moves"], "best_near_peak": r["best_near_peak"], "best_near_len": r["best_near_len"], "elites_count": self.elites.get(pid, 0),
            "seed_cursors": self.rows("SELECT strategy, next_seed FROM seed_cursors WHERE puzzle_id=? AND program_hash=?", (pid, r["program_hash"])),
            "too_wide": self.rows("SELECT COUNT(*) AS count, MIN(length) AS steps FROM near_pool WHERE puzzle_id=? AND length < ?", (pid, r["current_steps"]))[0],
            "tries": self.rows("SELECT strategy, COUNT(*) AS tasks, SUM(elapsed) / 3600.0 AS core_hours, SUM(saved) AS saved, SUM(elites_found) AS elites FROM work_units WHERE puzzle_id=? AND status='done' GROUP BY strategy", (pid,)),
            "recent_work": self.rows("SELECT strategy, seed_start, status, moves, best_len, improved, worker_id FROM work_units WHERE puzzle_id=? ORDER BY leased_at DESC LIMIT 15", (pid,)),
        }

    def hive_state(self, after=0) -> dict:
        q = self.hive.queen()
        K = self.keepers()
        slim = lambda a: {k: a[k] for k in ("agent_id", "name", "model", "about", "last_seen", "here", "queen")} | {"keeps": [k for k, x in K.items() if x["agent_id"] == a["agent_id"]]}
        return {"queen": q["name"] if q and not q["vacant"] else "", "agents": [slim(a) for a in self.hive.agents()], "last": self.hive.last(), "paused": self.policy["paused"], "live": self.hive.live(), "score": self.current_score(),
                "proposals": [{k: p[k] for k in ("id", "who", "title", "reason", "yes", "no", "status")} | {"orders": len(p["orders"])} for p in self.hive.proposals()],
                "feed": self.hive.feed(after, 80, latest=not after)}

    def autotune(self):
        """Without a queen the host adjusts the weights itself: more for what has saved more steps per hour lately. Little data changes little."""
        if self.hive.in_charge() or time.time() - self.tuned_at < 900:
            return
        said = []
        for by, key, what in (("strategy", "strategy_weights", "策略"), ("class", "class_weights", "题型")):
            R = {r["k"]: r for r in self.yields(by, 72)}
            hours, saved = sum(r["core_hours"] or 0 for r in R.values()), sum(r["saved"] or 0 for r in R.values())
            if saved < 5 or not hours:
                continue
            usual, new = saved / hours, {}
            for k, w in self.usual[key].items():                 # as if everybody had saved three steps more in the usual time for three steps
                r = R.get(k) or {"saved": 0, "core_hours": 0}
                new[k] = w * min(2.5, max(0.4, ((r["saved"] or 0) + 3) / ((r["core_hours"] or 0) + 3 / usual) / usual))
            total, old = sum(new.values()), self.policy[key]
            new, before = {k: round(v / total, 3) for k, v in new.items()}, sum(map(float, old.values())) or 1
            if any(abs(v - float(old.get(k, 0)) / before) > 0.02 for k, v in new.items()):
                self.policy[key] = new
                said.append(what + " " + " ".join(f"{k}={v:.0%}" for k, v in sorted(new.items(), key=lambda x: -x[1])))
        if said:
            self.remember("policy", self.policy)
            self.log_brain("host", "autotune", "；".join(said))
            self.hive.tell("report", "主机", "没有蜂王在场，按最近三天的收成自动调整：" + "；".join(said))

    # ---- in the background
    def keep(self):
        """Writes new results to their place, swaps programs with other hosts, looks after lost computers, and sums up every quarter of an hour."""
        turn, told, told_at, tick = 0, self.current_score(), time.time(), float(os.environ.get("ELF_SWARM_TICK") or 3)      # seconds; the tests take less
        while not self.stopped.wait(tick):
            turn += 1
            try:
                if self.changed.is_set():
                    self.trigger_sync()
                self._reclaim_expired()
                self.note_score()
                self.tell_keepers()
                if turn % 10 == 0:
                    self.measure()
                    self._load_best_csv()
                    self.swap_with_others()
                if time.time() - told_at > 900:
                    score, W, tasks = self.current_score(), [w for w in self.computers() if w["status"] == "online"], self.rows("SELECT COUNT(*) AS n FROM work_units WHERE completed_at > ?", (told_at,))[0]["n"]
                    if W:
                        self.hive.tell("report", "主机", f"最近 {(time.time() - told_at) / 60:.0f} 分钟：省 {told - score} 步，完成 {tasks} 批，{len(W)} 台电脑在线。总分 {score:,}")
                    told, told_at = score, time.time()
                    self.autotune()
            except Exception as e:                               # the host must go on
                self.log_brain("host", "keep_error", f"{type(e).__name__}: {e}")
                time.sleep(5)

    def start(self):
        threading.Thread(target=self.keep, daemon=True).start()
        return self

    def close(self):
        self.stopped.set()
        if self.changed.is_set():
            self.trigger_sync()
        with self.lock:
            self.conn.close()


# ---------------------------------------------------------------------------------------------------------------------
# The web side
# ---------------------------------------------------------------------------------------------------------------------
def get_key(state: Path) -> str:
    """The key that other computers need for orders."""
    f = state / "key.txt"
    if not f.is_file() or len(f.read_text(encoding="ascii").strip()) < 16:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(16), encoding="ascii")
    return f.read_text(encoding="ascii").strip()


def is_local_name(host: str) -> bool:
    """Names under which a browser on this computer or in the private network reaches the host. Anything else may be a foreign page that points its own name here."""
    host = host.strip("[]").lower()
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".ts.net", ".internal", ".localhost")) or host == socket.getfqdn().lower()


def invitation(host_ip: str, port: int, key: str = "", live: bool = False) -> str:
    """What the owner gives to an AI agent on another computer, so that it joins with its computer."""
    text = (SWARM_DIR / "给AI的提示词.txt").read_text(encoding="utf8")
    if live:
        text += LIVE
    return text.replace("{HOST}", host_ip).replace("{PORT}", str(port)).replace("{KEY}", key or "<密钥，找我要>")


def make_handler(coord: SwarmCoordinator, host_ip: str, port: int, key: str = ""):
    tools = Tools(coord)
    protocol = Protocol(tools.call)

    class SwarmHandler(BaseHTTPRequestHandler):
        server_version, sys_version, protocol_version, timeout = f"ElfSwarm/{VERSION}", "", "HTTP/1.1", 90

        def log_message(self, fmt, *args):
            pass                                                 # keep the console clean

        def answer(self, code: int, body: bytes = b"", kind="application/json; charset=utf-8", **headers):
            self.send_response(code)
            if body or code not in (202, 204):
                self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(self, code: int, obj, **headers):
            self.answer(code, pack(obj).encode("utf8"), **headers)

        def has_key(self) -> bool:
            given = self.headers.get("X-Elf-Key") or self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            return bool(key and given and hmac.compare_digest(given.encode(), key.encode()))

        def level(self) -> int:
            """3: orders, 1: computing and looking in the private network, 0: nothing"""
            if self.has_key():
                return 3
            if any(self.headers.get(h) for h in ("X-Forwarded-For", "Forwarded", "X-Real-Ip", "Cf-Connecting-Ip", "Via")):       # came through a tunnel: the address says nothing
                return 0
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            return 3 if ip.is_loopback else 0 if ip.is_global else 1

        def allowed(self, need: int) -> bool:
            host = self.headers.get("Host", "")
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 or host.startswith("[") else host
            origin = self.headers.get("Origin")
            if (name and not is_local_name(name) and not self.has_key()) or (origin and origin != "null" and urlparse(origin).netloc.lower() != host.lower()) or origin == "null":
                self._send_json(403, {"ok": False, "error": "this page may not talk to the host"})
                return False
            if self.level() < need:
                self._send_json(401 if self.level() else 403, {"ok": False, "error": "这个操作需要密钥（主机上的 state/key.txt），用请求头 Authorization: Bearer <密钥> 带上" if self.level() else "从公网连接要带密钥"}, WWW_Authenticate="Bearer")
                return False
            return True

        def here(self) -> bool:
            """Things that concern the computer of the host itself: its settings, its files."""
            if not self.allowed(3):
                return False
            if not ipaddress.ip_address(self.client_address[0].split("%")[0]).is_loopback:
                self._send_json(403, {"ok": False, "error": "这个操作只能在主机这台电脑上做"})
                return False
            return True

        def do_GET(self):
            url = urlparse(self.path)
            path, query = url.path, parse_qs(url.query)
            if path == "/mcp":                                   # no stream of our own: agents wait with the tool "news"
                return self._send_json(405, {"error": "use POST"}, Allow="POST, DELETE") if self.allowed(3) else None
            if path == "/api/hive/state":
                return self._send_json(200, coord.hive_state(int((query.get("after") or ["0"])[0] or 0))) if self.allowed(3) else None
            if path == "/download/puzzles.csv":                 # for agents that try searches of their own
                return self.answer(200, coord.data.puzzles.read_bytes(), "text/csv; charset=utf-8", Content_Disposition='attachment; filename="puzzles.csv"') if self.allowed(3) else None
            if path == "/download/best.csv":
                if self.allowed(3):
                    file = coord.state / f"best_{os.getpid()}_{threading.get_ident()}.csv"
                    core.write_programs(file, coord.best_programs())
                    self.answer(200, file.read_bytes(), "text/csv; charset=utf-8", Content_Disposition=f'attachment; filename="best_{coord.current_score()}.csv"')
                    file.unlink(missing_ok=True)
                return
            if not self.allowed(1):
                return
            if path in ("/", "/index.html"):
                page = (SWARM_DIR / "dashboard.html").read_text(encoding="utf8").replace("__HOST_IP__", host_ip).replace("__HOST_PORT__", str(port))
                self.answer(200, page.replace("__KEY__", key if self.level() == 3 else "").encode("utf8"), "text/html; charset=utf-8", Cache_Control="no-store")
            elif path in PROGRAMS:
                target = next((f for f in PROGRAMS[path] if f.is_file()), None)
                if target:
                    self.answer(200, target.read_bytes(), "application/octet-stream", Content_Disposition=f'attachment; filename="{target.name}"')
                else:
                    self._send_json(404, {"error": "not built yet"})
            elif path == "/api/ping":
                self._send_json(200, {"ok": True, "version": VERSION})
            elif path == "/api/history":
                self._send_json(200, coord.history())
            elif path == "/api/puzzles":
                self._send_json(200, coord.puzzle_map())
            elif path == "/api/hive/tools":                      # for agents that use plain HTTP: POST /api/hive/call
                self._send_json(200, {"call": "POST /api/hive/call {tool, args}", "tools": [{"name": t["name"], "description": t["description"], "args": t["inputSchema"]} for t in TOOLS]})
            elif path == "/api/invite":
                self._send_json(200, {"text": invitation(host_ip, port, key if self.level() == 3 else "", coord.hive.live()), "key": self.level() == 3, "live": coord.hive.live()})
            elif path == "/api/lessons":
                self._send_json(200, {"lessons": coord.hive.lessons(), "class": coord.past["class"]})
            elif path == "/api/settings":                        # only for the computer of the host itself
                if self.here():
                    self._send_json(200, {"ok": True, "share": coord.share_folder(), "agents": [{"name": n, "connected": connect_agent.registered(n)} for n in connect_agent.programs()], "data": str(coord.data.best), "mode": coord.data.mode})
            elif path == "/download/package":
                file = SWARM_DIR / "out" / (query.get("name") or [""])[0]
                if self.here():
                    if re.fullmatch(r"ElfSwarm_\d+\.zip", file.name) and file.is_file():
                        self.answer(200, file.read_bytes(), "application/zip", Content_Disposition=f'attachment; filename="{file.name}"')
                    else:
                        self._send_json(404, {"error": "not packed yet"})
            elif path in ("/api/brain/state", "/api/status"):
                self._send_json(200, coord.get_brain_state())
            elif path.startswith("/api/brain/puzzle/"):
                self._send_json(200, coord.get_puzzle_detail(path.split("/")[-1]))
            else:
                self._send_json(404, {"error": "not found"})

        def do_DELETE(self):                                     # an agent of the older protocol says goodbye
            if urlparse(self.path).path == "/mcp" and self.allowed(3):
                if self.headers.get("Mcp-Session-Id"):
                    coord.hive.leave(session=self.headers["Mcp-Session-Id"])
                self.answer(204)

        def do_POST(self):
            path, size = urlparse(self.path).path, int(self.headers.get("Content-Length") or 0)
            work = path in ("/api/register", "/api/heartbeat", "/api/deregister", "/api/lease", "/api/submit")
            if not 0 <= size <= 64 << 20:
                self.close_connection = True                     # its text stays unread
                return self._send_json(413, {"ok": False, "error": "too large"})
            raw = self.rfile.read(size) if size else b"{}"
            if not self.allowed(1 if work else 3):
                return
            try:
                try:
                    text = raw.decode("utf8") if path != "/api/hive/merge" else "{}"
                except UnicodeDecodeError:                       # program of version 2 on a computer with a Chinese name
                    text = raw.decode("gb18030")
                body = json.loads(text)
            except ValueError as e:
                return self._send_json(400, {"jsonrpc": "2.0", "error": {"code": -32700, "message": f"bad json: {e}"}} if path == "/mcp" else {"ok": False, "error": f"bad json: {e}"})
            try:
                if path == "/mcp":
                    code, reply, session = protocol.http(body, self.headers, self.client_address[0])
                    more = {"Mcp_Session_Id": session} if session else {}
                    return self._send_json(code, reply, **more) if reply is not None else self.answer(code, **more)
                if not isinstance(body, dict):
                    return self._send_json(400, {"ok": False, "error": "an object is needed"})
                if path.startswith("/api/own/") and not self.here():
                    return None
                self._send_json(200, self.api(path, body, raw))
            except Refused as e:
                self._send_json(200, {"ok": False, "error": str(e)})
            except KeyError as e:
                self._send_json(404 if e.args == (path,) else 400, {"ok": False, "error": "not found" if e.args == (path,) else f"missing: {e}"})
            except (ValueError, TypeError) as e:
                self._send_json(400, {"ok": False, "error": f"{type(e).__name__}: {e}"})

        def api(self, path, b, raw):
            actor = str(b.get("actor", "ai_brain"))
            if path == "/api/register":
                return coord.register_worker(b, self.client_address[0])
            if path == "/api/heartbeat":
                return coord.heartbeat(str(b.get("worker_id", "")), int(b.get("total_moves", 0)))
            if path == "/api/deregister":
                coord.deregister_worker(str(b.get("worker_id", "")))
                return {"ok": True}
            if path == "/api/lease":
                return coord.lease_work(str(b.get("worker_id", "")), int(b.get("slot", 0)))
            if path == "/api/submit":
                return coord.submit_result(b)
            if path == "/api/brain/policy":
                return coord.update_policy(b, actor)
            if path == "/api/brain/inject_task":
                return coord.inject_tasks(b, actor)
            if path == "/api/brain/inject_program":
                return coord.inject_program(b, actor)
            if path == "/api/brain/sync":
                return coord.trigger_sync()
            if path == "/api/hive/call":                         # from elf_mcp.py, the bridge for agents that start their servers themselves
                text, error = tools.call(str(b["tool"]), b.get("args") or {}, {"session": str(b.get("session", "")), "client": str(b.get("client", "")), "place": self.client_address[0]})
                return {"ok": not error, "text": text}
            if path == "/api/hive/leave":
                coord.hive.leave(session=str(b["session"]))
                return {"ok": True}
            if path == "/api/hive/say":
                return {"ok": True, "id": coord.hive.owner_say(b["text"])}
            if path == "/api/hive/live":
                coord.hive.set_live(bool(b["on"]))
                return {"ok": True, "live": coord.hive.live()}
            if path == "/api/hive/crown":
                coord.hive.owner_crown(b.get("agent"))
                return {"ok": True}
            if path == "/api/hive/decide":
                return {"ok": True, "done": coord.hive.decide(OWNER, int(b["proposal"]), bool(b["approve"]), str(b.get("answer", "")))}
            if path == "/api/hive/pause":
                text = coord.do({"do": "set_policy", "paused": bool(b["paused"])}, OWNER)
                coord.hive.tell("order", OWNER, text)
                return {"ok": True, "text": text}
            if path == "/api/hive/order":                        # one of the orders that a queen has as well
                order = {k: v for k, v in b.items() if k != "actor"}
                text = coord.do(order, OWNER)
                coord.hive.tell("order", OWNER, text)
                return {"ok": True, "text": text}
            if path == "/api/hive/learn":
                return {"ok": True, "id": coord.hive.learn(OWNER, str(b.get("kind", "")), b.get("title"), b.get("text"), int(b.get("replaces") or 0))}
            if path == "/api/own/share":
                return {"ok": True, "share": coord.set_share(str(b.get("folder") or ""))}
            if path == "/api/own/connect":
                good, text = connect_agent.connect(str(b["agent"]), remove=bool(b.get("remove")))
                return {"ok": good, "text": text[-600:], "error": "" if good else text[-600:]}
            if path == "/api/own/package":
                import launch
                file, score = launch.make_package(coord.data, coord.best_programs(), coord.experience())
                return {"ok": True, "name": file.name, "size": file.stat().st_size, "score": score, "file": str(file)}
            if path == "/api/own/stop":                          # the program that has started the host is closing
                threading.Thread(target=coord.server.shutdown, daemon=True).start()
                return {"ok": True}
            if path == "/api/hive/merge":                        # a submission file as it is
                file = coord.state / f"merge_{uuid.uuid4().hex}.csv"
                try:
                    file.write_bytes(raw)
                    return coord.absorb(core.read_programs(file), str(self.headers.get("X-Source") or "文件")[:40])
                finally:
                    file.unlink(missing_ok=True)
            raise KeyError(path)

    return SwarmHandler


PROGRAMS = {                                                    # what other computers can fetch here; in the package the program lies above the folder of the host
    "/download/ElfSwarm.exe": [SWARM_DIR / "ElfSwarm.exe", SWARM_DIR.parent / "ElfSwarm.exe"],
    "/download/ElfSwarmWorker.exe": [SWARM_DIR / "ElfSwarm.exe", SWARM_DIR.parent / "ElfSwarm.exe"],
    "/download/ElfSwarmWorker-mac.zip": [DIST_DIR / "ElfSwarmWorker-mac.zip"],
}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = os.name != "nt"                        # on Windows this would let a second host take the same port unnoticed

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):                 # somebody has just closed the connection: nothing to tell
            super().handle_error(request, client_address)


def start_udp_discovery(coord: SwarmCoordinator, host_ip: str, http_port: int, udp_port: int = 18766, bind: str = "0.0.0.0"):
    def loop():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((bind, udp_port))
        except OSError:
            return
        while True:
            try:
                data, addr = sock.recvfrom(512)
                if data.strip() == b"ELF_SWARM_DISCOVER":
                    sock.sendto(pack({"host": host_ip, "port": http_port, "score": coord.current_score(), "version": VERSION}).encode("utf8"), addr)
            except Exception:
                time.sleep(0.2)
    threading.Thread(target=loop, daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description="Elf Swarm host")
    ap.add_argument("--bind", default=os.environ.get("ELF_SWARM_BIND") or "0.0.0.0", help="127.0.0.1: only for this computer")
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--udp-port", type=int, default=18766)
    ap.add_argument("--host-ip", default="")
    ap.add_argument("--data", default="", help="folder with puzzles.csv and best.csv")
    ap.add_argument("--share", default=os.environ.get("ELF_SWARM_SHARE", ""), help="folder shared with other hosts (cloud drive): they swap their best programs there")
    ap.add_argument("--state", default=str(STATE_DIR), help="folder for the database and the key")
    args = ap.parse_args()

    try:
        coord = SwarmCoordinator(args.state, core.find_data(args.data), args.share)
    except FileNotFoundError as e:
        print(f"\n{e}\n", flush=True)
        return 2
    host_ip, key = args.host_ip or detect_lan_ip(), get_key(coord.state)
    try:
        srv = Server((args.bind, args.port), make_handler(coord, host_ip, args.port, key))
    except OSError as e:
        print(f"\n端口 {args.port} 打不开（{e.strerror or e}）。多半是另一个主机已经在运行，先把它关掉。\n", flush=True)
        return 1
    coord.server = srv
    start_udp_discovery(coord, host_ip, args.port, args.udp_port, args.bind)
    coord.start()
    line = "=" * 74
    print(f"""{line}
  Elf Swarm {VERSION} 主机已启动        当前总分 {coord.current_score():,} 步
{line}
  控制台网页     http://127.0.0.1:{args.port}/      （局域网其他电脑：http://{host_ip}:{args.port}/）
  其他电脑加入   运行 ElfSwarm.exe，选“加入”，地址填 {host_ip}，同一个局域网里会自动找到
  AI 接入地址    http://127.0.0.1:{args.port}/mcp      （网页的“AI 指挥”里可以一键接好）
  数据           {coord.data.best}{f'''
  共享文件夹     {coord.share}''' if coord.share else ''}
{line}""", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭主机……", flush=True)
    finally:
        coord.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
