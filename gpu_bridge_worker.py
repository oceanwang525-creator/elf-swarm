"""
gpu_bridge_worker.py - Optional NVIDIA CUDA GPU Worker Bridge for Elf Swarm LAN.
Attaches a CUDA GPU (using the project's precompiled elf/regrow.ptx) directly to
the LAN Host Server so GPU and CPU .exe workers share global deduplication and elites!

Usage:
    python -X utf8 elf_swarm/gpu_bridge_worker.py --host 127.0.0.1 --port 18765
"""

import argparse
import json
import random
import socket
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from elf.io import load_puzzles
from elf.gpu import improve as gpu_improve


def api_call(base_url: str, path: str, payload=None):
    url = base_url.rstrip("/") + path
    raw = json.dumps(payload or {}, ensure_ascii=False).encode("utf8")
    req = urllib.request.Request(url, data=raw, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--name", default=f"{socket.gethostname()}-GPU")
    args = ap.parse_args()

    base_url = f"http://{args.host}:{args.port}"
    puzzles = {p.id: p for p in load_puzzles(REPO / "data" / "puzzles.csv")}

    reg = api_call(base_url, "/api/register", {
        "name": args.name,
        "cpu_cores": 1,
        "threads": 1,
        "gpu_name": "NVIDIA CUDA (regrow.ptx)",
        "gpu_vram_mb": 0,
        "version": "gpu-bridge-v1.0",
    })
    wid = reg["worker_id"]
    print(f"GPU Bridge Worker connected: {wid} -> {base_url}", flush=True)

    try:
        while True:
            task = api_call(base_url, "/api/lease", {"worker_id": wid, "slot": 0})
            if not task.get("ok"):
                time.sleep(2)
                continue
            pid = task["puzzle_id"]
            prog = task["program"]
            seed = int(task["seed_start"])
            t0 = time.monotonic()
            improved = False
            best_prog = prog
            try:
                cand = gpu_improve(puzzles[pid], prog, rng=random.Random(seed))
                if cand and len(cand) < len(prog):
                    best_prog = cand
                    improved = True
            except Exception as exc:
                print(f"[GPU {pid}] {exc}", flush=True)
            dt = time.monotonic() - t0
            sub = {
                "worker_id": wid,
                "lease_id": task["lease_id"],
                "puzzle_id": pid,
                "improved": improved,
                "best_len": len(best_prog),
                "moves": 10000,
                "elapsed_sec": round(dt, 2),
                "elites": [],
            }
            if improved:
                sub["program"] = best_prog
            api_call(base_url, "/api/submit", sub)
            print(f"[GPU] {pid} seed={seed} len={len(prog)}->{len(best_prog)} sec={dt:.1f}", flush=True)
    except KeyboardInterrupt:
        api_call(base_url, "/api/deregister", {"worker_id": wid})
        print("GPU Bridge Worker disconnected cleanly.")


if __name__ == "__main__":
    main()
