"""End-to-end verification test for Elf Swarm LAN Host, 2x native C++20 Worker EXEs, Dedup, and AI Brain."""

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import elf_swarm.host_server as hs


def main():
    test_db = REPO / "elf_swarm" / "state" / "_e2e_test.sqlite"
    for p in (test_db, Path(str(test_db) + "-wal"), Path(str(test_db) + "-shm")):
        p.unlink(missing_ok=True)

    coord = hs.SwarmCoordinator(db_path=test_db)
    coord.update_policy({"default_seconds": 2.0, "note": "e2e fast test"}, actor="test")
    host_ip = hs.detect_lan_ip()
    port, udp_port = 18799, 18798
    hs.start_udp_discovery(coord, host_ip, port, udp_port)
    srv = hs.ThreadingHTTPServer(("127.0.0.1", port), hs.make_handler(coord, host_ip, port))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.4)

    try:
        # 1. UDP Auto-Discovery
        us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        us.settimeout(2.0)
        us.sendto(b"ELF_SWARM_DISCOVER", ("127.0.0.1", udp_port))
        data, _ = us.recvfrom(1024)
        disc = json.loads(data.decode())
        us.close()
        assert disc["port"] == port and disc["score"] == coord.current_score(), f"UDP bad: {disc}"
        print(f"[PASS] UDP Auto-Discovery: {disc}", flush=True)

        # 2. Web Dashboard + EXE download
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
            html = r.read().decode("utf8")
            assert "ElfSwarmWorker.exe" in html and r.status == 200
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/download/ElfSwarmWorker.exe") as r:
            exe_bytes = r.read()
            assert len(exe_bytes) == (REPO / "elf_swarm" / "dist" / "ElfSwarmWorker.exe").stat().st_size
        print(f"[PASS] Web Dashboard & EXE Download ({len(exe_bytes):,} bytes exact match)", flush=True)

        # 3. AI Brain CLI: focus inject
        r_foc = subprocess.run(
            [sys.executable, "-X", "utf8", "elf_swarm/brain_cli.py", "--host", f"http://127.0.0.1:{port}",
             "focus", "--ids", "865", "445", "--strategy", "core_holdout", "--count", "2", "--seconds", "2.0", "--holdout-k", "2"],
            cwd=str(REPO), capture_output=True, text=True, check=True,
        )
        foc_j = json.loads(r_foc.stdout)
        assert foc_j["ok"] and foc_j["total_units"] == 4
        print(f"[PASS] AI Brain CLI focus inject: {foc_j}", flush=True)

        # 4. Two concurrent compiled ElfSwarmWorker.exe clients (simulating 2 LAN PCs, 8 threads total)
        exe = str((REPO / "elf_swarm" / "dist" / "ElfSwarmWorker.exe").resolve())
        p1 = subprocess.Popen(
            [exe, "--host", "127.0.0.1", "--port", str(port), "--threads", "4", "--name", "LAN-PC-Alpha", "--max-tasks", "6"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf8", errors="replace",
        )
        p2 = subprocess.Popen(
            [exe, "--host", "127.0.0.1", "--port", str(port), "--threads", "4", "--name", "LAN-PC-Beta", "--max-tasks", "6"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf8", errors="replace",
        )
        o1, e1 = p1.communicate(timeout=45)
        o2, e2 = p2.communicate(timeout=45)
        assert p1.returncode == 0 and p2.returncode == 0, f"Worker rc: {p1.returncode}, {p2.returncode}, {e1}, {e2}"
        print("[PASS] 2x ElfSwarmWorker.exe (8 concurrent native C++20 threads) completed cleanly!", flush=True)
        for label, out in (("Alpha", o1), ("Beta", o2)):
            lines = [ln for ln in out.splitlines() if "连接成功" in ln or "#" in ln or "★★★" in ln or "GPU 检测" in ln]
            for ln in lines[:4]:
                print(f"  [{label}] {ln}", flush=True)

        # 5. Adaptive AI Brain Agent (--once) + brain_cli diagnose
        r_ag = subprocess.run(
            [sys.executable, "-X", "utf8", "elf_swarm/ai_brain_agent.py", "--host", f"http://127.0.0.1:{port}", "--once"],
            cwd=str(REPO), capture_output=True, text=True, check=True,
        )
        print("[PASS] Adaptive AI Brain step:", r_ag.stdout.strip(), flush=True)

        r_diag = subprocess.run(
            [sys.executable, "-X", "utf8", "elf_swarm/brain_cli.py", "--host", f"http://127.0.0.1:{port}", "diagnose", "--top", "5"],
            cwd=str(REPO), capture_output=True, text=True, check=True,
        )
        diag = json.loads(r_diag.stdout)

        # 6. Mathematical Zero-Duplicate Verification across both independent .exe clients!
        rows = coord.conn.execute(
            "SELECT puzzle_id, strategy, seed_start, work_key, worker_id, status, moves, elites_found FROM work_units WHERE status='done'"
        ).fetchall()
        keys = [r["work_key"] for r in rows]
        tuples = [(r["puzzle_id"], r["strategy"], r["seed_start"]) for r in rows]
        assert len(rows) >= 12, f"Expected >=12 done tasks, got {len(rows)}"
        assert len(keys) == len(set(keys)), "DUPLICATE work_key detected!"
        assert len(tuples) == len(set(tuples)), f"DUPLICATE (puzzle, strategy, seed) detected: {tuples}"

        # Also verify the 4 injected tasks (865 x2, 445 x2) got distinct seeds 1 & 2!
        seeds_865 = sorted(r["seed_start"] for r in rows if r["puzzle_id"] == "scored_0865" and r["strategy"] == "core_holdout")
        seeds_445 = sorted(r["seed_start"] for r in rows if r["puzzle_id"] == "scored_0445" and r["strategy"] == "core_holdout")
        assert seeds_865 == [1, 2], f"Expected disjoint seeds [1, 2] for 865, got {seeds_865}"
        assert seeds_445 == [1, 2], f"Expected disjoint seeds [1, 2] for 445, got {seeds_445}"

        total_moves = sum(r["moves"] for r in rows)
        total_elites = sum(r["elites_found"] for r in rows)
        print(
            f"[PASS] Global Dedup Verified: {len(rows)} tasks done across 2 EXEs, "
            f"{len(set(tuples))} unique (puzzle,strategy,seed), 0 duplicates! "
            f"865 seeds={seeds_865}, 445 seeds={seeds_445}, total_moves={total_moves:,}, elites={total_elites}, "
            f"cluster_rate={diag['avg_moves_per_sec']:,.0f}/s",
            flush=True,
        )
        print("[PASS] Strategy ROI:", json.dumps(diag["strategy_roi"], ensure_ascii=False), flush=True)
        print("\nALL END-TO-END TESTS PASSED 100%!", flush=True)
    finally:
        srv.shutdown()
        coord.conn.close()
        for p in (test_db, Path(str(test_db) + "-wal"), Path(str(test_db) + "-shm")):
            p.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
