"""
host_server.py - LAN Distributed Coordinator, Global Deduplicator, Dual Verifier,
Live Web Dashboard, and AI Brain Control Plane for The Elf Calculator.

Run on the Host PC:
    python -X utf8 elf_swarm/host_server.py --port 18765

Other PCs on the LAN simply open ElfSwarmWorker.exe (or download it from
http://<HOST_IP>:18765/download/ElfSwarmWorker.exe), enter the Host IP (or press
Enter for UDP auto-discovery), and immediately start contributing zero-duplicate compute!
"""

import argparse
import csv
import hashlib
import json
import os
import random
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from elf.io import load_puzzles, load_submission_raw, parse_program, write_submission
from elf.vm import run as vm_run
import replay_submission as replay_ref

SWARM_DIR = Path(__file__).resolve().parent
STATE_DIR = SWARM_DIR / "state"
DIST_DIR = SWARM_DIR / "dist"
DB_PATH = STATE_DIR / "swarm.sqlite"
WIN_OUT_DIR = REPO / "results" / "dec26" / "yp_swarm_lan"
BEST_CSV = REPO / "submissions" / "trio_122155" / "local" / "best.csv"
TASKS_CSV = REPO / "submissions" / "trio_122155" / "tasks.csv"
PUZZLES_CSV = REPO / "data" / "puzzles.csv"

STRATEGIES = ("core_holdout", "mitm_lns", "sa_walk", "recombine", "register_rescue")

DEFAULT_POLICY = {
    "group_weights": {"A": 0.15, "B": 0.40, "C": 0.45},
    "strategy_weights": {
        "core_holdout": 0.35,
        "mitm_lns": 0.25,
        "sa_walk": 0.18,
        "recombine": 0.14,
        "register_rescue": 0.08,
    },
    "default_seconds": 20.0,
    "lease_timeout_sec": 120,
    "priority_puzzles": {},     # {"scored_0865": 5.0}
    "paused_puzzles": [],       # ["scored_0478"]
    "strategy_params": {
        "core_holdout": {"holdout_k": 2, "p_deep": 0.32, "slack": 2},
        "mitm_lns": {"p_deep": 0.28, "slack": 2},
        "sa_walk": {"sa_temp": 0.65, "p_deep": 0.22, "slack": 3},
        "recombine": {"p_deep": 0.25, "slack": 1},
        "register_rescue": {"p_deep": 0.38, "slack": 1},
    },
}


def detect_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def prog_hash(prog) -> str:
    return hashlib.sha256(json.dumps(prog, separators=(",", ":")).encode("ascii")).hexdigest()[:16]


def now_iso() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class SwarmCoordinator:
    def __init__(self, db_path: Path = DB_PATH, best_csv: Path = BEST_CSV):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        WIN_OUT_DIR.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.best_csv = best_csv
        self.lock = threading.RLock()
        self.rng = random.Random()
        self.start_time = time.time()
        self.session_wins = 0
        self.start_score = 0
        self.policy = json.loads(json.dumps(DEFAULT_POLICY))

        # Load puzzles + dual-verifier reference
        self.puzzles = {p.id: p for p in load_puzzles(PUZZLES_CSV)}
        self.ref_puzzles = replay_ref.load_puzzles(PUZZLES_CSV)

        # Load A/B/C group metadata
        self.task_meta = {}
        if TASKS_CSV.is_file():
            with TASKS_CSV.open(encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    self.task_meta[row["id"]] = row

        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_db()
        self._load_best_csv()
        self._load_saved_policy()

    def _init_db(self):
        with self.lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS workers (
                    worker_id TEXT PRIMARY KEY,
                    name TEXT,
                    ip TEXT,
                    cpu_cores INTEGER,
                    threads INTEGER,
                    gpu_name TEXT,
                    gpu_vram_mb INTEGER,
                    version TEXT,
                    status TEXT,
                    registered_at REAL,
                    last_heartbeat REAL,
                    total_moves INTEGER DEFAULT 0,
                    total_tasks INTEGER DEFAULT 0,
                    total_wins INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS puzzles (
                    puzzle_id TEXT PRIMARY KEY,
                    group_name TEXT,
                    part TEXT,
                    family TEXT,
                    baseline_steps INTEGER,
                    current_steps INTEGER,
                    program_hash TEXT,
                    program_json TEXT,
                    total_leases INTEGER DEFAULT 0,
                    total_moves INTEGER DEFAULT 0,
                    best_near_peak INTEGER DEFAULT 999,
                    best_near_len INTEGER DEFAULT 9999,
                    last_improved_at REAL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS seed_cursors (
                    puzzle_id TEXT,
                    program_hash TEXT,
                    strategy TEXT,
                    next_seed INTEGER DEFAULT 1,
                    PRIMARY KEY (puzzle_id, program_hash, strategy)
                );
                CREATE TABLE IF NOT EXISTS work_units (
                    lease_id TEXT PRIMARY KEY,
                    work_key TEXT UNIQUE,
                    puzzle_id TEXT,
                    program_hash TEXT,
                    strategy TEXT,
                    seed_start INTEGER,
                    seed_count INTEGER,
                    params_json TEXT,
                    worker_id TEXT,
                    status TEXT,
                    leased_at REAL,
                    expires_at REAL,
                    completed_at REAL,
                    moves INTEGER DEFAULT 0,
                    best_len INTEGER DEFAULT 0,
                    improved INTEGER DEFAULT 0,
                    elites_found INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_wu_status ON work_units(status, expires_at);
                CREATE INDEX IF NOT EXISTS idx_wu_strat ON work_units(strategy, status);

                CREATE TABLE IF NOT EXISTS elite_pool (
                    puzzle_id TEXT,
                    value_hash TEXT,
                    length INTEGER,
                    program_json TEXT,
                    source_worker TEXT,
                    strategy TEXT,
                    created_at REAL,
                    PRIMARY KEY (puzzle_id, value_hash)
                );
                CREATE TABLE IF NOT EXISTS injected_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    puzzle_id TEXT,
                    strategy TEXT,
                    seconds REAL,
                    params_json TEXT,
                    remaining INTEGER,
                    created_at REAL,
                    note TEXT
                );
                CREATE TABLE IF NOT EXISTS wins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    puzzle_id TEXT,
                    group_name TEXT,
                    old_steps INTEGER,
                    new_steps INTEGER,
                    worker_id TEXT,
                    worker_name TEXT,
                    strategy TEXT,
                    seed_start INTEGER,
                    csv_path TEXT
                );
                CREATE TABLE IF NOT EXISTS brain_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    actor TEXT,
                    action TEXT,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS kv_store (
                    k TEXT PRIMARY KEY,
                    v TEXT
                );
            """)
            self.conn.commit()

    def _load_saved_policy(self):
        with self.lock:
            row = self.conn.execute("SELECT v FROM kv_store WHERE k='policy'").fetchone()
            if row:
                try:
                    loaded = json.loads(row["v"])
                    self.policy.update(loaded)
                except Exception:
                    pass

    def _save_policy(self):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO kv_store(k, v) VALUES('policy', ?)",
                (json.dumps(self.policy, ensure_ascii=False),),
            )
            self.conn.commit()

    def _load_best_csv(self):
        raw = load_submission_raw(self.best_csv)
        with self.lock:
            cur_rows = {
                r["puzzle_id"]: r["current_steps"]
                for r in self.conn.execute("SELECT puzzle_id, current_steps FROM puzzles").fetchall()
            }
            for pid, pstr in raw.items():
                prog = parse_program(pstr)
                steps = len(prog)
                if pid in cur_rows and cur_rows[pid] <= steps:
                    continue
                meta = self.task_meta.get(pid, {})
                grp = meta.get("machine", "A")
                part = meta.get("part", "main")
                fam = meta.get("family", "other")
                base = int(meta.get("baseline_steps", steps))
                ph = prog_hash(prog)
                pj = json.dumps(prog, separators=(",", ":"))
                self.conn.execute(
                    """INSERT INTO puzzles(puzzle_id, group_name, part, family, baseline_steps, current_steps, program_hash, program_json)
                       VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(puzzle_id) DO UPDATE SET
                         current_steps=excluded.current_steps,
                         program_hash=excluded.program_hash,
                         program_json=excluded.program_json""",
                    (pid, grp, part, fam, base, steps, ph, pj),
                )
            self.conn.commit()
            self.start_score = self.current_score()

    def current_score(self) -> int:
        with self.lock:
            row = self.conn.execute("SELECT COALESCE(SUM(current_steps), 0) AS s FROM puzzles").fetchone()
            return int(row["s"])

    def log_brain(self, actor: str, action: str, detail: str):
        with self.lock:
            self.conn.execute(
                "INSERT INTO brain_log(ts, actor, action, detail) VALUES(?,?,?,?)",
                (now_iso(), actor, action, detail),
            )
            self.conn.commit()

    def register_worker(self, data: dict, client_ip: str) -> dict:
        wid = f"w_{uuid.uuid4().hex[:8]}"
        now = time.time()
        with self.lock:
            self.conn.execute(
                """INSERT INTO workers(worker_id, name, ip, cpu_cores, threads, gpu_name, gpu_vram_mb, version, status, registered_at, last_heartbeat)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    wid,
                    str(data.get("name", "PC"))[:48],
                    client_ip,
                    int(data.get("cpu_cores", 1)),
                    int(data.get("threads", 1)),
                    str(data.get("gpu_name", "None"))[:64],
                    int(data.get("gpu_vram_mb", 0)),
                    str(data.get("version", "unknown"))[:24],
                    "online",
                    now,
                    now,
                ),
            )
            self.conn.commit()
        return {"ok": True, "worker_id": wid, "current_score": self.current_score()}

    def heartbeat(self, worker_id: str, total_moves: int):
        now = time.time()
        with self.lock:
            self.conn.execute(
                "UPDATE workers SET last_heartbeat=?, status='online', total_moves=MAX(total_moves, ?) WHERE worker_id=?",
                (now, int(total_moves), worker_id),
            )
            # Extend active leases for this worker so long tasks aren't reclaimed
            timeout = float(self.policy.get("lease_timeout_sec", 120))
            self.conn.execute(
                "UPDATE work_units SET expires_at=? WHERE worker_id=? AND status='leased'",
                (now + timeout, worker_id),
            )
            self.conn.commit()

    def deregister_worker(self, worker_id: str):
        with self.lock:
            self.conn.execute("UPDATE workers SET status='offline' WHERE worker_id=?", (worker_id,))
            self.conn.execute(
                "UPDATE work_units SET status='reclaimed' WHERE worker_id=? AND status='leased'",
                (worker_id,),
            )
            self.conn.commit()

    def _reclaim_expired(self):
        now = time.time()
        self.conn.execute(
            "UPDATE work_units SET status='reclaimed' WHERE status='leased' AND expires_at < ?",
            (now,),
        )
        self.conn.execute(
            "UPDATE workers SET status='stale' WHERE status='online' AND last_heartbeat < ?",
            (now - 60,),
        )

    def _choose_puzzle_and_strategy(self):
        # 1. First check AI Brain injected priority queue!
        inj = self.conn.execute(
            "SELECT * FROM injected_queue WHERE remaining > 0 ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if inj:
            self.conn.execute("UPDATE injected_queue SET remaining = remaining - 1 WHERE id=?", (inj["id"],))
            params = json.loads(inj["params_json"]) if inj["params_json"] else {}
            return inj["puzzle_id"], inj["strategy"], float(inj["seconds"]), params

        # 2. Weighted group + strategy selection following current AI Brain policy
        gw = self.policy.get("group_weights", DEFAULT_POLICY["group_weights"])
        sw = self.policy.get("strategy_weights", DEFAULT_POLICY["strategy_weights"])
        paused = set(self.policy.get("paused_puzzles", []))
        prios = self.policy.get("priority_puzzles", {})

        groups = [g for g, w in gw.items() if w > 0]
        g_weights = [float(gw[g]) for g in groups]
        chosen_grp = self.rng.choices(groups, weights=g_weights, k=1)[0]

        strats = [s for s, w in sw.items() if w > 0]
        s_weights = [float(sw[s]) for s in strats]
        chosen_strat = self.rng.choices(strats, weights=s_weights, k=1)[0]

        rows = self.conn.execute(
            "SELECT puzzle_id, current_steps, baseline_steps, total_leases, best_near_peak FROM puzzles WHERE group_name=? AND part='main'",
            (chosen_grp,),
        ).fetchall()
        cands = [r for r in rows if r["puzzle_id"] not in paused]
        if not cands:
            cands = list(rows)

        # Score puzzles: favor unimproved / longer / less-explored / AI-boosted / near-peak (for register_rescue)
        weights = []
        for r in cands:
            pid = r["puzzle_id"]
            w = 1.0 / (1.0 + 0.12 * r["total_leases"]) ** 0.7
            if r["current_steps"] == r["baseline_steps"]:
                w *= 1.6  # still tied with baseline -> high headroom
            if chosen_strat == "register_rescue" and r["best_near_peak"] <= 50:
                w *= 6.0
            if pid in prios:
                w *= max(0.01, float(prios[pid]))
            weights.append(w)

        picked = self.rng.choices(cands, weights=weights, k=1)[0]
        sec = float(self.policy.get("default_seconds", 20.0))
        sparams = dict(self.policy.get("strategy_params", {}).get(chosen_strat, {}))
        return picked["puzzle_id"], chosen_strat, sec, sparams

    def lease_work(self, worker_id: str) -> dict:
        now = time.time()
        with self.lock:
            self._reclaim_expired()
            self.conn.execute(
                "UPDATE workers SET last_heartbeat=?, status='online' WHERE worker_id=?",
                (now, worker_id),
            )

            # First try to re-issue any reclaimed work unit whose program_hash is still current!
            reclaimed = self.conn.execute(
                """SELECT w.* FROM work_units w
                   JOIN puzzles p ON w.puzzle_id = p.puzzle_id AND w.program_hash = p.program_hash
                   WHERE w.status = 'reclaimed'
                   ORDER BY w.leased_at ASC LIMIT 1"""
            ).fetchone()

            timeout = float(self.policy.get("lease_timeout_sec", 120))
            if reclaimed:
                lease_id = reclaimed["lease_id"]
                pid = reclaimed["puzzle_id"]
                strat = reclaimed["strategy"]
                seed_start = int(reclaimed["seed_start"])
                seed_count = int(reclaimed["seed_count"])
                params = json.loads(reclaimed["params_json"])
                seconds = float(params.get("_seconds", self.policy.get("default_seconds", 20.0)))
                self.conn.execute(
                    "UPDATE work_units SET status='leased', worker_id=?, leased_at=?, expires_at=? WHERE lease_id=?",
                    (worker_id, now, now + timeout, lease_id),
                )
                pz_row = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
            else:
                # Allocate a brand-new globally unique, strictly non-overlapping seed block!
                pid, strat, seconds, params = self._choose_puzzle_and_strategy()
                pz_row = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
                ph = pz_row["program_hash"]
                seed_count = 1
                # Monotonic cursor guarantees ZERO duplicate seeds across all LAN machines!
                cur_row = self.conn.execute(
                    "SELECT next_seed FROM seed_cursors WHERE puzzle_id=? AND program_hash=? AND strategy=?",
                    (pid, ph, strat),
                ).fetchone()
                seed_start = int(cur_row["next_seed"]) if cur_row else 1
                self.conn.execute(
                    """INSERT INTO seed_cursors(puzzle_id, program_hash, strategy, next_seed)
                       VALUES(?,?,?,?)
                       ON CONFLICT(puzzle_id, program_hash, strategy) DO UPDATE SET next_seed=excluded.next_seed""",
                    (pid, ph, strat, seed_start + seed_count),
                )
                params_stored = dict(params)
                params_stored["_seconds"] = seconds
                pjson = json.dumps(params_stored, sort_keys=True, separators=(",", ":"))
                work_key = hashlib.sha256(
                    f"{pid}|{ph}|{strat}|{seed_start}|{seed_count}|{pjson}".encode("utf8")
                ).hexdigest()
                lease_id = f"ls_{uuid.uuid4().hex[:12]}"
                self.conn.execute(
                    """INSERT INTO work_units(lease_id, work_key, puzzle_id, program_hash, strategy,
                       seed_start, seed_count, params_json, worker_id, status, leased_at, expires_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (lease_id, work_key, pid, ph, strat, seed_start, seed_count, pjson,
                     worker_id, "leased", now, now + timeout),
                )
                self.conn.execute(
                    "UPDATE puzzles SET total_leases = total_leases + 1 WHERE puzzle_id=?",
                    (pid,),
                )

            # Fetch up to 6 diverse equal-length elites for cross-pollination!
            el_rows = self.conn.execute(
                "SELECT program_json FROM elite_pool WHERE puzzle_id=? AND length <= ? ORDER BY created_at DESC LIMIT 6",
                (pid, int(pz_row["current_steps"])),
            ).fetchall()
            elites = [json.loads(r["program_json"]) for r in el_rows]
            self.conn.commit()

        p = self.puzzles[pid]
        return {
            "ok": True,
            "lease_id": lease_id,
            "puzzle_id": pid,
            "group": pz_row["group_name"],
            "registers": p.registers,
            "limit": p.limit,
            "start": list(p.start),
            "targets": list(p.targets),
            "program": json.loads(pz_row["program_json"]),
            "elites": elites,
            "strategy": strat,
            "seed_start": seed_start,
            "seed_count": seed_count,
            "seconds": seconds,
            "params": params,
        }

    def _dual_verify(self, pid: str, prog: list) -> tuple[bool, int, str]:
        p = self.puzzles.get(pid)
        if not p:
            return False, 0, "unknown puzzle"
        try:
            n1 = vm_run(p, prog)
            n2 = replay_ref.replay(self.ref_puzzles[pid], json.dumps(prog, separators=(",", ":")))
            if n1 == n2 == len(prog):
                return True, n1, "ok"
            return False, 0, f"mismatch {n1} vs {n2}"
        except Exception as exc:
            return False, 0, str(exc)

    def submit_result(self, data: dict) -> dict:
        worker_id = str(data.get("worker_id", ""))
        lease_id = str(data.get("lease_id", ""))
        pid = str(data.get("puzzle_id", ""))
        moves = int(data.get("moves", 0))
        best_len = int(data.get("best_len", 0))
        near_peak = int(data.get("best_near_peak", 999))
        near_len = int(data.get("best_near_len", 9999))
        now = time.time()

        accepted_win = False
        elites_added = 0
        win_msg = ""

        # Dual-verify any claimed improvement BEFORE acquiring DB write lock
        claimed_prog = data.get("program") if data.get("improved") else None
        verified_ok, verified_len = False, 0
        if claimed_prog is not None:
            verified_ok, verified_len, err = self._dual_verify(pid, claimed_prog)
            if not verified_ok:
                self.log_brain("verifier", "reject_invalid", f"{pid} from {worker_id}: {err}")

        # Verify submitted equal-length elites
        verified_elites = []
        for el in (data.get("elites") or [])[:5]:
            ep = el.get("program")
            vh = str(el.get("value_hash", ""))
            if not ep or not vh:
                continue
            try:
                if vm_run(self.puzzles[pid], ep) == len(ep):
                    verified_elites.append((vh, len(ep), ep))
            except Exception:
                pass

        with self.lock:
            wu = self.conn.execute("SELECT * FROM work_units WHERE lease_id=?", (lease_id,)).fetchone()
            pz = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
            wk = self.conn.execute("SELECT name FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            wname = wk["name"] if wk else worker_id
            strat = wu["strategy"] if wu else "unknown"
            seed_start = int(wu["seed_start"]) if wu else 0

            if pz:
                cur_steps = int(pz["current_steps"])
                if verified_ok and verified_len < cur_steps:
                    # STRICT IMPROVEMENT — Dual-Verified!
                    ph = prog_hash(claimed_prog)
                    pj = json.dumps(claimed_prog, separators=(",", ":"))
                    out_csv = WIN_OUT_DIR / f"{pid}_{verified_len}.csv"
                    tmp_csv = WIN_OUT_DIR / f".stage_{pid}_{verified_len}_{os.getpid()}.tmp"
                    write_submission(tmp_csv, {pid: claimed_prog}, [pid])
                    if not out_csv.exists():
                        tmp_csv.replace(out_csv)
                    else:
                        tmp_csv.unlink(missing_ok=True)

                    self.conn.execute(
                        """UPDATE puzzles SET current_steps=?, program_hash=?, program_json=?,
                           last_improved_at=?, best_near_peak=999, best_near_len=9999 WHERE puzzle_id=?""",
                        (verified_len, ph, pj, now, pid),
                    )
                    self.conn.execute(
                        "DELETE FROM elite_pool WHERE puzzle_id=? AND length > ?",
                        (pid, verified_len),
                    )
                    self.conn.execute(
                        """INSERT INTO wins(ts, puzzle_id, group_name, old_steps, new_steps,
                           worker_id, worker_name, strategy, seed_start, csv_path)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (now_iso(), pid, pz["group_name"], cur_steps, verified_len,
                         worker_id, wname, strat, seed_start, str(out_csv)),
                    )
                    self.conn.execute(
                        "UPDATE workers SET total_wins = total_wins + 1 WHERE worker_id=?",
                        (worker_id,),
                    )
                    self.session_wins += (cur_steps - verified_len)
                    accepted_win = True
                    win_msg = f"NEW BEST {pid}: {cur_steps} -> {verified_len} (by {wname} via {strat})"
                    self.log_brain("swarm", "WIN", win_msg)

                # Store diverse equal-length elites
                new_cur = verified_len if accepted_win else cur_steps
                for vh, elen, ep in verified_elites:
                    if elen <= new_cur:
                        res = self.conn.execute(
                            """INSERT OR IGNORE INTO elite_pool(puzzle_id, value_hash, length, program_json, source_worker, strategy, created_at)
                               VALUES(?,?,?,?,?,?,?)""",
                            (pid, vh, elen, json.dumps(ep, separators=(",", ":")), wname, strat, now),
                        )
                        if res.rowcount:
                            elites_added += 1

                # Update near-peak diagnostic (e.g. 49-reg shorter DAGs)
                if near_len < new_cur and near_peak < int(pz["best_near_peak"]):
                    self.conn.execute(
                        "UPDATE puzzles SET best_near_peak=?, best_near_len=? WHERE puzzle_id=?",
                        (near_peak, near_len, pid),
                    )
                self.conn.execute(
                    "UPDATE puzzles SET total_moves = total_moves + ? WHERE puzzle_id=?",
                    (moves, pid),
                )

            if wu:
                self.conn.execute(
                    """UPDATE work_units SET status='done', completed_at=?, moves=?, best_len=?,
                       improved=?, elites_found=? WHERE lease_id=?""",
                    (now, moves, best_len, 1 if accepted_win else 0, elites_added, lease_id),
                )
            self.conn.execute(
                """UPDATE workers SET last_heartbeat=?, status='online',
                   total_tasks = total_tasks + 1, total_moves = total_moves + ? WHERE worker_id=?""",
                (now, moves, worker_id),
            )
            self.conn.commit()

        if accepted_win:
            print(f"\n★★★ [{now_iso()}] {win_msg} | 集群最新总分: {self.current_score():,} ★★★\n", flush=True)
            # Trigger background sync.py to merge into submissions/trio_122155/local/best.csv safely
            threading.Thread(target=self.trigger_sync, daemon=True).start()

        return {"ok": True, "accepted_win": accepted_win, "elites_added": elites_added, "score": self.current_score()}

    def trigger_sync(self) -> dict:
        try:
            r = subprocess.run(
                [sys.executable, "-X", "utf8", "A_续算/sync.py"],
                cwd=str(REPO),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self._load_best_csv()
            return {"ok": r.returncode == 0, "stdout": r.stdout.strip(), "stderr": r.stderr.strip(), "score": self.current_score()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # --- AI Brain Control Plane Methods ---
    def get_brain_state(self) -> dict:
        now = time.time()
        with self.lock:
            self._reclaim_expired()
            score = self.current_score()
            workers = [
                dict(r) for r in self.conn.execute(
                    "SELECT worker_id, name, ip, cpu_cores, threads, gpu_name, gpu_vram_mb, status, total_moves, total_tasks, total_wins, last_heartbeat FROM workers ORDER BY status ASC, registered_at DESC"
                ).fetchall()
            ]
            online_workers = [w for w in workers if w["status"] == "online"]
            total_threads = sum(w["threads"] for w in online_workers)
            total_moves = sum(w["total_moves"] for w in workers)
            uptime = max(1.0, now - self.start_time)

            strat_stats = {}
            for r in self.conn.execute(
                """SELECT strategy, COUNT(*) AS tasks, COALESCE(SUM(moves),0) AS moves,
                          COALESCE(SUM(improved),0) AS wins, COALESCE(SUM(elites_found),0) AS elites,
                          COALESCE(SUM(completed_at - leased_at), 0) AS wall_sec
                   FROM work_units WHERE status='done' GROUP BY strategy"""
            ).fetchall():
                strat_stats[r["strategy"]] = dict(r)

            group_stats = {}
            for r in self.conn.execute(
                """SELECT group_name, COUNT(*) AS count, SUM(current_steps) AS steps,
                          SUM(baseline_steps - current_steps) AS saved_vs_base,
                          SUM(CASE WHEN current_steps = baseline_steps AND part='main' THEN 1 ELSE 0 END) AS main_tied,
                          SUM(total_leases) AS leases
                   FROM puzzles GROUP BY group_name"""
            ).fetchall():
                group_stats[r["group_name"]] = dict(r)

            recent_wins = [
                dict(r) for r in self.conn.execute(
                    "SELECT ts, puzzle_id, group_name, old_steps, new_steps, worker_name, strategy, seed_start FROM wins ORDER BY id DESC LIMIT 15"
                ).fetchall()
            ]
            near_peak = [
                dict(r) for r in self.conn.execute(
                    "SELECT puzzle_id, group_name, current_steps, best_near_len, best_near_peak, total_leases FROM puzzles WHERE best_near_peak <= 50 ORDER BY best_near_peak ASC, total_leases ASC LIMIT 15"
                ).fetchall()
            ]
            hot_unimproved = [
                dict(r) for r in self.conn.execute(
                    "SELECT puzzle_id, group_name, current_steps, total_leases, total_moves FROM puzzles WHERE part='main' AND current_steps = baseline_steps ORDER BY current_steps DESC LIMIT 15"
                ).fetchall()
            ]
            active_leases = int(self.conn.execute("SELECT COUNT(*) FROM work_units WHERE status='leased'").fetchone()[0])
            done_tasks = int(self.conn.execute("SELECT COUNT(*) FROM work_units WHERE status='done'").fetchone()[0])
            elites_total = int(self.conn.execute("SELECT COUNT(*) FROM elite_pool").fetchone()[0])
            inj_pending = int(self.conn.execute("SELECT COALESCE(SUM(remaining),0) FROM injected_queue WHERE remaining > 0").fetchone()[0])
            recent_brain = [
                dict(r) for r in self.conn.execute(
                    "SELECT ts, actor, action, detail FROM brain_log ORDER BY id DESC LIMIT 12"
                ).fetchall()
            ]

        return {
            "time": now_iso(),
            "uptime_sec": round(uptime, 1),
            "current_score": score,
            "start_score": self.start_score,
            "session_saved": self.start_score - score,
            "online_workers": len(online_workers),
            "total_threads": total_threads,
            "active_leases": active_leases,
            "done_tasks": done_tasks,
            "elites_in_pool": elites_total,
            "injected_pending": inj_pending,
            "total_moves": total_moves,
            "avg_moves_per_sec": round(total_moves / uptime, 1),
            "workers": workers,
            "group_stats": group_stats,
            "strategy_stats": strat_stats,
            "near_peak_puzzles": near_peak,
            "top_unimproved_main": hot_unimproved,
            "recent_wins": recent_wins,
            "policy": self.policy,
            "recent_brain_log": recent_brain,
        }

    def update_policy(self, patch: dict, actor: str = "ai_brain") -> dict:
        with self.lock:
            for k in ("group_weights", "strategy_weights", "default_seconds", "lease_timeout_sec",
                      "priority_puzzles", "paused_puzzles", "strategy_params"):
                if k in patch:
                    if isinstance(patch[k], dict) and isinstance(self.policy.get(k), dict) and k in ("strategy_params", "priority_puzzles"):
                        self.policy[k].update(patch[k])
                    else:
                        self.policy[k] = patch[k]
            self._save_policy()
            note = str(patch.get("note", "updated policy"))
            self.log_brain(actor, "set_policy", note)
        return {"ok": True, "policy": self.policy}

    def inject_tasks(self, data: dict, actor: str = "ai_brain") -> dict:
        ids = data.get("puzzle_ids") or ([data["puzzle_id"]] if "puzzle_id" in data else [])
        strat = str(data.get("strategy", "core_holdout"))
        if strat not in STRATEGIES:
            return {"ok": False, "error": f"unknown strategy {strat}, expected one of {STRATEGIES}"}
        seconds = float(data.get("seconds", self.policy.get("default_seconds", 20.0)))
        count = max(1, int(data.get("count", 1)))
        params = data.get("params") or {}
        note = str(data.get("note", f"inject {len(ids)}x{count} {strat}"))
        inserted = 0
        with self.lock:
            for raw_id in ids:
                pid = f"scored_{int(raw_id):04d}" if isinstance(raw_id, int) or str(raw_id).isdigit() else str(raw_id)
                if pid not in self.puzzles:
                    continue
                self.conn.execute(
                    "INSERT INTO injected_queue(puzzle_id, strategy, seconds, params_json, remaining, created_at, note) VALUES(?,?,?,?,?,?,?)",
                    (pid, strat, seconds, json.dumps(params, separators=(",", ":")), count, time.time(), note),
                )
                inserted += 1
            self.conn.commit()
            self.log_brain(actor, "inject_task", f"{note} (inserted={inserted}, each={count})")
        return {"ok": True, "inserted": inserted, "total_units": inserted * count}

    def inject_program(self, data: dict, actor: str = "ai_brain") -> dict:
        pid = str(data.get("puzzle_id", ""))
        prog = data.get("program")
        if pid not in self.puzzles or not isinstance(prog, list):
            return {"ok": False, "error": "invalid puzzle_id or program"}
        ok, n, msg = self._dual_verify(pid, prog)
        if not ok:
            return {"ok": False, "error": f"verification failed: {msg}"}
        sub = self.submit_result({
            "worker_id": actor,
            "lease_id": "",
            "puzzle_id": pid,
            "improved": True,
            "best_len": n,
            "moves": 1,
            "program": prog,
            "elites": [{"length": n, "value_hash": prog_hash(prog), "program": prog}],
        })
        self.log_brain(actor, "inject_program", f"{pid} len={n} accepted_win={sub['accepted_win']}")
        return sub

    def get_puzzle_detail(self, pid: str) -> dict:
        if pid.isdigit():
            pid = f"scored_{int(pid):04d}"
        with self.lock:
            pz = self.conn.execute("SELECT * FROM puzzles WHERE puzzle_id=?", (pid,)).fetchone()
            if not pz:
                return {"ok": False, "error": "not found"}
            cursors = [
                dict(r) for r in self.conn.execute(
                    "SELECT strategy, next_seed FROM seed_cursors WHERE puzzle_id=? AND program_hash=?",
                    (pid, pz["program_hash"]),
                ).fetchall()
            ]
            elites = int(self.conn.execute("SELECT COUNT(*) FROM elite_pool WHERE puzzle_id=?", (pid,)).fetchone()[0])
            recent = [
                dict(r) for r in self.conn.execute(
                    "SELECT strategy, seed_start, status, moves, best_len, improved, worker_id FROM work_units WHERE puzzle_id=? ORDER BY leased_at DESC LIMIT 15",
                    (pid,),
                ).fetchall()
            ]
        p = self.puzzles[pid]
        return {
            "ok": True,
            "puzzle_id": pid,
            "group": pz["group_name"],
            "part": pz["part"],
            "family": pz["family"],
            "registers": p.registers,
            "limit": p.limit,
            "start_count": len(p.start),
            "target_count": len(p.targets),
            "baseline_steps": pz["baseline_steps"],
            "current_steps": pz["current_steps"],
            "program_hash": pz["program_hash"],
            "total_leases": pz["total_leases"],
            "total_moves": pz["total_moves"],
            "best_near_peak": pz["best_near_peak"],
            "best_near_len": pz["best_near_len"],
            "elites_count": elites,
            "seed_cursors": cursors,
            "recent_work": recent,
        }


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Elf Swarm — 局域网集群 & AI 大脑控制台</title>
<style>
  :root { --bg:#0b1020; --card:#131b31; --border:#253359; --text:#e6edf7; --muted:#8fa3c8; --acc:#4fd1c5; --gold:#f6ad55; --ok:#68d391; }
  * { box-sizing:border-box; }
  body { margin:0; font-family: "Segoe UI", system-ui, sans-serif; background:var(--bg); color:var(--text); padding:20px; }
  h1 { margin:0 0 6px; font-size:24px; display:flex; align-items:center; gap:12px; }
  .sub { color:var(--muted); margin-bottom:18px; font-size:14px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:14px; margin-bottom:18px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; }
  .kpi-label { color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.5px; }
  .kpi-val { font-size:28px; font-weight:700; margin-top:6px; color:var(--acc); }
  .kpi-val.gold { color:var(--gold); }
  .kpi-val.ok { color:var(--ok); }
  .btn { display:inline-block; background:linear-gradient(135deg,#38b2ac,#3182ce); color:#fff; text-decoration:none; padding:10px 18px; border-radius:8px; font-weight:600; font-size:14px; border:none; cursor:pointer; }
  .btn:hover { opacity:.92; }
  .row2 { display:grid; grid-template-columns:1.3fr 1fr; gap:14px; margin-bottom:14px; }
  @media(max-width:960px){ .row2{ grid-template-columns:1fr; } }
  table { width:100%; border-collapse:collapse; font-size:13px; margin-top:8px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid #1e2a4a; }
  th { color:var(--muted); font-weight:600; }
  .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }
  .pill.on { background:rgba(104,211,145,.15); color:#68d391; }
  .pill.off { background:rgba(160,174,192,.15); color:#a0aec0; }
  pre { background:#090e1c; padding:10px; border-radius:8px; overflow:auto; font-size:12px; color:#cbd5e0; max-height:240px; }
  .bar { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:16px; }
</style>
</head>
<body>
<div class="bar">
  <div>
    <h1>🎄 The Elf Calculator · 局域网集群 & AI 大脑控制台</h1>
    <div class="sub">主机地址：<code id="hostAddr">__HOST_IP__:__HOST_PORT__</code> ｜ 其他电脑运行 <code>ElfSwarmWorker.exe</code> 输入该 IP（或直接回车自动发现）即可加入无重复协同计算</div>
  </div>
  <div style="display:flex;gap:10px;flex-wrap:wrap">
    <a class="btn" href="/download/ElfSwarmWorker.exe">⬇ Windows 客户端 (.exe 免安装)</a>
    <a class="btn" style="background:linear-gradient(135deg,#667eea,#764ba2)" href="/download/ElfSwarmWorker-mac.zip">⬇ macOS 客户端 (.zip 支持 M1–M4 & Intel)</a>
  </div>
</div>

<div class="grid">
  <div class="card"><div class="kpi-label">当前全局最佳总分</div><div class="kpi-val gold" id="kScore">—</div></div>
  <div class="card"><div class="kpi-label">本次局域网净省步数</div><div class="kpi-val ok" id="kSaved">—</div></div>
  <div class="card"><div class="kpi-label">在线节点 / 总并发线程</div><div class="kpi-val" id="kWorkers">—</div></div>
  <div class="card"><div class="kpi-label">集群吞吐 (Moves/s)</div><div class="kpi-val" id="kRate">—</div></div>
  <div class="card"><div class="kpi-label">无重复已完成任务 / 活跃租约</div><div class="kpi-val" id="kTasks">—</div></div>
  <div class="card"><div class="kpi-label">共享精英池 (去重等长解)</div><div class="kpi-val" id="kElites">—</div></div>
</div>

<div class="row2">
  <div class="card">
    <h3 style="margin:0">💻 已接入局域网计算节点</h3>
    <table>
      <thead><tr><th>节点名</th><th>IP</th><th>线程</th><th>GPU</th><th>状态</th><th>任务数</th><th>降分</th></tr></thead>
      <tbody id="tbWorkers"></tbody>
    </table>
  </div>
  <div class="card">
    <h3 style="margin:0">⚡ 各求解策略产出统计</h3>
    <table>
      <thead><tr><th>策略</th><th>完成批</th><th>探索步数</th><th>新精英</th><th>降分</th></tr></thead>
      <tbody id="tbStrats"></tbody>
    </table>
  </div>
</div>

<div class="row2">
  <div class="card">
    <h3 style="margin:0">🏆 最近降分战报 (双重回放验证通过)</h3>
    <table>
      <thead><tr><th>时间</th><th>题号</th><th>组别</th><th>步数变化</th><th>贡献节点</th><th>策略</th></tr></thead>
      <tbody id="tbWins"></tbody>
    </table>
  </div>
  <div class="card">
    <h3 style="margin:0">🧠 AI 大脑当前策略 & 决策日志</h3>
    <pre id="preBrain">加载中...</pre>
  </div>
</div>

<script>
async function refresh() {
  try {
    const r = await fetch('/api/brain/state');
    const d = await r.json();
    document.getElementById('kScore').textContent = d.current_score.toLocaleString();
    document.getElementById('kSaved').textContent = (d.session_saved > 0 ? '-' : '') + d.session_saved + ' 步';
    document.getElementById('kWorkers').textContent = d.online_workers + ' 台 / ' + d.total_threads + ' 核';
    document.getElementById('kRate').textContent = Math.round(d.avg_moves_per_sec).toLocaleString();
    document.getElementById('kTasks').textContent = d.done_tasks + ' / ' + d.active_leases;
    document.getElementById('kElites').textContent = d.elites_in_pool;

    document.getElementById('tbWorkers').innerHTML = d.workers.map(w =>
      `<tr><td>${w.name}</td><td>${w.ip}</td><td>${w.threads}/${w.cpu_cores}</td><td>${w.gpu_name}</td>` +
      `<td><span class="pill ${w.status==='online'?'on':'off'}">${w.status}</span></td>` +
      `<td>${w.total_tasks}</td><td><b>${w.total_wins}</b></td></tr>`
    ).join('') || '<tr><td colspan="7" style="color:#8fa3c8">尚无节点接入 — 请打开 ElfSwarmWorker.exe</td></tr>';

    const strats = Object.entries(d.strategy_stats || {});
    document.getElementById('tbStrats').innerHTML = strats.map(([k, v]) =>
      `<tr><td><code>${k}</code></td><td>${v.tasks}</td><td>${Number(v.moves).toLocaleString()}</td><td>${v.elites}</td><td><b>${v.wins}</b></td></tr>`
    ).join('') || '<tr><td colspan="5" style="color:#8fa3c8">等待首批任务返回...</td></tr>';

    document.getElementById('tbWins').innerHTML = (d.recent_wins || []).map(w =>
      `<tr><td>${w.ts}</td><td><b>${w.puzzle_id}</b></td><td>${w.group_name}</td><td style="color:#68d391">${w.old_steps} → ${w.new_steps}</td><td>${w.worker_name}</td><td><code>${w.strategy}</code></td></tr>`
    ).join('') || '<tr><td colspan="6" style="color:#8fa3c8">暂无新降分（持续全局无重复搜索中）</td></tr>';

    const brainView = {
      group_weights: d.policy.group_weights,
      strategy_weights: d.policy.strategy_weights,
      default_seconds: d.policy.default_seconds,
      priority_puzzles: d.policy.priority_puzzles,
      injected_pending: d.injected_pending,
      recent_log: (d.recent_brain_log || []).slice(0, 6)
    };
    document.getElementById('preBrain').textContent = JSON.stringify(brainView, null, 2);
  } catch (e) {}
}
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def make_handler(coord: SwarmCoordinator, host_ip: str, port: int):
    class SwarmHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # keep console clean

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n) if n > 0 else b"{}"
            return json.loads(raw.decode("utf8"))

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/" or path == "/index.html":
                html = DASHBOARD_HTML.replace("__HOST_IP__", host_ip).replace("__HOST_PORT__", str(port)).encode("utf8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            elif path in ("/download/ElfSwarmWorker.exe", "/download/ElfSwarmWorker-mac.zip",
                          "/download/ElfSwarmWorker-mac-arm64", "/download/ElfSwarmWorker-mac-x64"):
                fname = path.split("/")[-1]
                target = DIST_DIR / fname
                if not target.is_file():
                    self._send_json(404, {"error": f"{fname} not built yet"})
                    return
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/brain/state" or path == "/api/status":
                self._send_json(200, coord.get_brain_state())
            elif path.startswith("/api/brain/puzzle/"):
                pid = path.split("/")[-1]
                self._send_json(200, coord.get_puzzle_detail(pid))
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"bad json: {exc}"})
                return

            client_ip = self.client_address[0]
            if path == "/api/register":
                self._send_json(200, coord.register_worker(body, client_ip))
            elif path == "/api/heartbeat":
                coord.heartbeat(str(body.get("worker_id", "")), int(body.get("total_moves", 0)))
                self._send_json(200, {"ok": True})
            elif path == "/api/deregister":
                coord.deregister_worker(str(body.get("worker_id", "")))
                self._send_json(200, {"ok": True})
            elif path == "/api/lease":
                self._send_json(200, coord.lease_work(str(body.get("worker_id", ""))))
            elif path == "/api/submit":
                self._send_json(200, coord.submit_result(body))
            elif path == "/api/brain/policy":
                self._send_json(200, coord.update_policy(body, actor=str(body.get("actor", "ai_brain"))))
            elif path == "/api/brain/inject_task":
                self._send_json(200, coord.inject_tasks(body, actor=str(body.get("actor", "ai_brain"))))
            elif path == "/api/brain/inject_program":
                self._send_json(200, coord.inject_program(body, actor=str(body.get("actor", "ai_brain"))))
            elif path == "/api/brain/sync":
                self._send_json(200, coord.trigger_sync())
            else:
                self._send_json(404, {"error": "not found"})

    return SwarmHandler


def start_udp_discovery(coord: SwarmCoordinator, host_ip: str, http_port: int, udp_port: int = 18766):
    def loop():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", udp_port))
        except OSError:
            return
        while True:
            try:
                data, addr = sock.recvfrom(512)
                if data.strip() == b"ELF_SWARM_DISCOVER":
                    reply = json.dumps({
                        "host": host_ip,
                        "port": http_port,
                        "score": coord.current_score(),
                        "version": "1.0",
                    }).encode("utf8")
                    sock.sendto(reply, addr)
            except Exception:
                time.sleep(0.2)
    t = threading.Thread(target=loop, daemon=True)
    t.start()


def main():
    ap = argparse.ArgumentParser(description="Elf Swarm LAN Host Server + AI Brain API")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--udp-port", type=int, default=18766)
    ap.add_argument("--host-ip", default="")
    args = ap.parse_args()

    host_ip = args.host_ip or detect_lan_ip()
    coord = SwarmCoordinator()
    start_udp_discovery(coord, host_ip, args.port, args.udp_port)

    srv = ThreadingHTTPServer((args.bind, args.port), make_handler(coord, host_ip, args.port))
    print("=" * 68, flush=True)
    print("  🎄 The Elf Calculator · 局域网集群主机 (Host) + AI 大脑接口已启动", flush=True)
    print("=" * 68, flush=True)
    print(f"  局域网 IP / 端口 : {host_ip}:{args.port} (UDP 自动发现端口 {args.udp_port})", flush=True)
    print(f"  实时监控网页     : http://{host_ip}:{args.port}/", flush=True)
    print(f"  客户端一键下载   : http://{host_ip}:{args.port}/download/ElfSwarmWorker.exe", flush=True)
    print(f"  AI 大脑控制 API  : http://127.0.0.1:{args.port}/api/brain/state", flush=True)
    print(f"  当前全局最佳总分 : {coord.current_score():,} 步", flush=True)
    print("=" * 68, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在安全关闭局域网主机...", flush=True)
        srv.shutdown()


if __name__ == "__main__":
    main()
