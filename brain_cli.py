"""
brain_cli.py - Command-line Control Interface for an AI Agent (Antigravity, Codex,
Claude, Gemini, or human operator) acting as the Brain of the LAN Elf Swarm.

Examples:
  python -X utf8 elf_swarm/brain_cli.py status
  python -X utf8 elf_swarm/brain_cli.py diagnose --top 15
  python -X utf8 elf_swarm/brain_cli.py puzzle 865
  python -X utf8 elf_swarm/brain_cli.py set-policy --groups A=0.1,B=0.4,C=0.5 --strategies core_holdout=0.45,mitm_lns=0.25,sa_walk=0.15,recombine=0.1,register_rescue=0.05 --seconds 25 --note "shift to C+core_holdout"
  python -X utf8 elf_swarm/brain_cli.py focus --ids 865 445 593 --strategy core_holdout --count 10 --seconds 30 --holdout-k 3
  python -X utf8 elf_swarm/brain_cli.py sync
"""

import argparse
import json
import sys
import urllib.request


def api_call(base_url: str, path: str, payload=None):
    url = base_url.rstrip("/") + path
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf8")
        req = urllib.request.Request(url, data=raw, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf8"))


def parse_kv_floats(text: str) -> dict:
    out = {}
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        k, v = item.split("=", 1)
        out[k.strip()] = float(v.strip())
    return out


def main():
    ap = argparse.ArgumentParser(description="AI Brain CLI for Elf Swarm LAN Cluster")
    ap.add_argument("--host", default="http://127.0.0.1:18765", help="Host server URL")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show full cluster status JSON")
    sub.add_parser("sync", help="Trigger A_续算/sync.py and refresh best.csv on Host")

    p_diag = sub.add_parser("diagnose", help="Compact AI-friendly diagnosis of cluster ROI & bottlenecks")
    p_diag.add_argument("--top", type=int, default=12)

    p_pz = sub.add_parser("puzzle", help="Inspect one puzzle's history, seed cursors, and elites")
    p_pz.add_argument("id")

    p_pol = sub.add_parser("set-policy", help="Hot-swap cluster scheduling policy")
    p_pol.add_argument("--groups", help="e.g. A=0.1,B=0.4,C=0.5")
    p_pol.add_argument("--strategies", help="e.g. core_holdout=0.4,mitm_lns=0.25,sa_walk=0.2,recombine=0.1,register_rescue=0.05")
    p_pol.add_argument("--seconds", type=float)
    p_pol.add_argument("--holdout-k", type=int)
    p_pol.add_argument("--priority", help="e.g. scored_0865=5.0,scored_0445=4.0")
    p_pol.add_argument("--pause", nargs="*", help="Puzzle IDs to pause")
    p_pol.add_argument("--note", default="AI Brain policy update")

    p_foc = sub.add_parser("focus", help="Immediately inject high-priority targeted tasks to LAN workers")
    p_foc.add_argument("--ids", nargs="+", required=True)
    p_foc.add_argument("--strategy", default="core_holdout")
    p_foc.add_argument("--count", type=int, default=8)
    p_foc.add_argument("--seconds", type=float, default=25.0)
    p_foc.add_argument("--holdout-k", type=int, default=2)
    p_foc.add_argument("--note", default="AI Brain focus injection")

    args = ap.parse_args()

    if args.cmd == "status":
        print(json.dumps(api_call(args.host, "/api/brain/state"), ensure_ascii=False, indent=2))
    elif args.cmd == "sync":
        print(json.dumps(api_call(args.host, "/api/brain/sync", {}), ensure_ascii=False, indent=2))
    elif args.cmd == "puzzle":
        print(json.dumps(api_call(args.host, f"/api/brain/puzzle/{args.id}"), ensure_ascii=False, indent=2))
    elif args.cmd == "diagnose":
        st = api_call(args.host, "/api/brain/state")
        summary = {
            "score": st["current_score"],
            "session_saved": st["session_saved"],
            "online_workers": st["online_workers"],
            "total_threads": st["total_threads"],
            "avg_moves_per_sec": st["avg_moves_per_sec"],
            "done_tasks": st["done_tasks"],
            "elites_in_pool": st["elites_in_pool"],
            "strategy_roi": {
                k: {
                    "tasks": v["tasks"],
                    "wins": v["wins"],
                    "elites": v["elites"],
                    "moves_per_sec": round(v["moves"] / max(1.0, v["wall_sec"]), 1),
                    "elites_per_task": round(v["elites"] / max(1, v["tasks"]), 2),
                }
                for k, v in st["strategy_stats"].items()
            },
            "group_stats": st["group_stats"],
            "near_peak_puzzles": st["near_peak_puzzles"][: args.top],
            "top_unimproved_main": st["top_unimproved_main"][: args.top],
            "recent_wins": st["recent_wins"][:5],
            "current_policy": st["policy"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif args.cmd == "set-policy":
        patch = {"note": args.note, "actor": "ai_brain_cli"}
        if args.groups:
            patch["group_weights"] = parse_kv_floats(args.groups)
        if args.strategies:
            patch["strategy_weights"] = parse_kv_floats(args.strategies)
        if args.seconds is not None:
            patch["default_seconds"] = args.seconds
        if args.holdout_k is not None:
            patch["strategy_params"] = {"core_holdout": {"holdout_k": args.holdout_k, "p_deep": 0.32, "slack": 2}}
        if args.priority:
            patch["priority_puzzles"] = parse_kv_floats(args.priority)
        if args.pause is not None:
            patch["paused_puzzles"] = [f"scored_{int(x):04d}" if x.isdigit() else x for x in args.pause]
        print(json.dumps(api_call(args.host, "/api/brain/policy", patch), ensure_ascii=False, indent=2))
    elif args.cmd == "focus":
        payload = {
            "puzzle_ids": args.ids,
            "strategy": args.strategy,
            "count": args.count,
            "seconds": args.seconds,
            "params": {"holdout_k": args.holdout_k},
            "note": args.note,
            "actor": "ai_brain_cli",
        }
        print(json.dumps(api_call(args.host, "/api/brain/inject_task", payload), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
