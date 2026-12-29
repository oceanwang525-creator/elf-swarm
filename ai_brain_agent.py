"""
ai_brain_agent.py - Autonomous AI Brain Daemon for The Elf Calculator LAN Swarm.

Two modes:
  1. Adaptive UCB1 Bandit Brain (Default, Zero API Key, 24/7 offline-capable):
     Continuously reads cluster telemetry every `--interval` seconds, computes per-strategy
     UCB1 reward (wins * 100 + elite_discovery_rate), automatically rebalances strategy &
     group weights, rotates core_holdout k in {1, 2, 3, 4} when stalled, and injects
     immediate `register_rescue` bursts whenever any LAN node reports a peak=49 shorter DAG!

  2. LLM Brain Mode (--llm-url https://api.openai.com/v1/chat/completions --llm-key ... --llm-model ...):
     Periodically sends the live cluster state digest to any OpenAI-compatible LLM,
     receives structured JSON strategic actions (`policy_patch`, `inject_tasks`, `reasoning`),
     and applies them directly to the LAN cluster!
"""

import argparse
import json
import math
import time
import urllib.request

STRATEGIES = ("core_holdout", "mitm_lns", "sa_walk", "recombine", "register_rescue")


def api_call(base_url: str, path: str, payload=None):
    url = base_url.rstrip("/") + path
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf8")
        req = urllib.request.Request(url, data=raw, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf8"))


def llm_decide(llm_url: str, llm_key: str, llm_model: str, state: dict) -> dict | None:
    digest = {
        "score": state["current_score"],
        "session_saved": state["session_saved"],
        "online_workers": state["online_workers"],
        "total_threads": state["total_threads"],
        "done_tasks": state["done_tasks"],
        "elites_in_pool": state["elites_in_pool"],
        "strategy_stats": state["strategy_stats"],
        "group_stats": state["group_stats"],
        "near_peak_puzzles": state["near_peak_puzzles"][:8],
        "top_unimproved_main": state["top_unimproved_main"][:8],
        "recent_wins": state["recent_wins"][:5],
        "policy": state["policy"],
    }
    sys_prompt = (
        "You are the AI Brain orchestrating a LAN cluster solving Kaggle Santa 2026 'The Elf Calculator'. "
        "Available strategies: core_holdout, mitm_lns, sa_walk, recombine, register_rescue. "
        "Analyze the JSON telemetry and return ONLY valid JSON with keys: "
        "`reasoning` (concise Chinese explanation), `policy_patch` (optional dict with group_weights, strategy_weights, default_seconds, strategy_params), "
        "and `inject_tasks` (optional list of {puzzle_ids, strategy, count, seconds, params, note})."
    )
    body = {
        "model": llm_model,
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps(digest, ensure_ascii=False)},
        ],
    }
    req = urllib.request.Request(
        llm_url,
        data=json.dumps(body).encode("utf8"),
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {llm_key}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf8"))
    content = data["choices"][0]["message"]["content"]
    return json.loads(content)


def bandit_step(base_url: str, state: dict, cycle: int, last_score: int, stall_cycles: int):
    sstats = state.get("strategy_stats", {})
    total_tasks = max(1, sum(v.get("tasks", 0) for v in sstats.values()))

    # UCB1 reward = 50 * win_rate + 0.8 * elite_discovery_rate + exploration bonus
    scores = {}
    for s in STRATEGIES:
        st = sstats.get(s, {})
        n = max(1, int(st.get("tasks", 0)))
        wins = int(st.get("wins", 0))
        elites = int(st.get("elites", 0))
        reward = (50.0 * wins + 0.8 * elites) / n
        ucb = reward + 0.35 * math.sqrt(math.log(total_tasks + 2.0) / n)
        # Keep healthy baseline weight for core_holdout (historically top performer)
        if s == "core_holdout":
            ucb += 0.15
        scores[s] = max(0.06, ucb)

    ssum = sum(scores.values())
    new_sw = {s: round(scores[s] / ssum, 3) for s in STRATEGIES}

    # Rotate holdout_k across {1, 2, 3, 4} when stalled to escape local optima!
    holdout_k = [2, 3, 4, 1][(stall_cycles // 2) % 4]
    sa_temp = [0.65, 0.95, 0.45][(stall_cycles // 2) % 3]

    note = (
        f"[UCB1第{cycle}轮] score={state['current_score']} stall={stall_cycles} "
        f"-> holdout_k={holdout_k}, sa_temp={sa_temp}, weights={new_sw}"
    )
    api_call(base_url, "/api/brain/policy", {
        "actor": "adaptive_brain",
        "strategy_weights": new_sw,
        "strategy_params": {
            "core_holdout": {"holdout_k": holdout_k, "p_deep": 0.34, "slack": 2},
            "sa_walk": {"sa_temp": sa_temp, "p_deep": 0.24, "slack": 3},
        },
        "note": note,
    })
    print(note, flush=True)

    # Automatically dispatch register_rescue bursts if any puzzle has peak <= 49!
    near49 = [x["puzzle_id"] for x in state.get("near_peak_puzzles", []) if x.get("best_near_peak", 999) <= 49]
    if near49 and state.get("injected_pending", 0) < 10:
        res = api_call(base_url, "/api/brain/inject_task", {
            "actor": "adaptive_brain",
            "puzzle_ids": near49[:5],
            "strategy": "register_rescue",
            "count": 4,
            "seconds": 30.0,
            "note": f"发现 peak=49 近峰值短图 {near49[:5]}，自动派发 49->48 寄存器救援",
        })
        print(f"  -> Auto-injected register_rescue for {near49[:5]}: {res}", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Autonomous AI Brain Daemon for Elf Swarm")
    ap.add_argument("--host", default="http://127.0.0.1:18765")
    ap.add_argument("--interval", type=int, default=180, help="Decision interval in seconds (default 180s)")
    ap.add_argument("--once", action="store_true", help="Run one decision cycle and exit")
    ap.add_argument("--llm-url", default="", help="Optional OpenAI-compatible chat completions URL")
    ap.add_argument("--llm-key", default="", help="API key for LLM Brain mode")
    ap.add_argument("--llm-model", default="gpt-4o-mini")
    args = ap.parse_args()

    mode = "LLM-Brain" if (args.llm_url and args.llm_key) else "Adaptive-UCB1-Brain"
    print(f"🧠 AI Brain Daemon started ({mode}) targeting {args.host}, interval={args.interval}s", flush=True)

    cycle = 0
    last_score = None
    stall_cycles = 0
    while True:
        cycle += 1
        try:
            st = api_call(args.host, "/api/brain/state")
            cur_score = int(st["current_score"])
            if last_score is None or cur_score < last_score:
                stall_cycles = 0
            else:
                stall_cycles += 1
            last_score = cur_score

            if args.llm_url and args.llm_key:
                try:
                    decision = llm_decide(args.llm_url, args.llm_key, args.llm_model, st)
                    reason = decision.get("reasoning", "LLM policy update")
                    if decision.get("policy_patch"):
                        patch = dict(decision["policy_patch"])
                        patch["actor"] = f"llm:{args.llm_model}"
                        patch["note"] = reason
                        api_call(args.host, "/api/brain/policy", patch)
                    for inj in decision.get("inject_tasks") or []:
                        inj = dict(inj)
                        inj["actor"] = f"llm:{args.llm_model}"
                        api_call(args.host, "/api/brain/inject_task", inj)
                    print(f"[LLM第{cycle}轮] {reason}", flush=True)
                except Exception as exc:
                    print(f"[LLM fallback to UCB1] {exc}", flush=True)
                    bandit_step(args.host, st, cycle, last_score, stall_cycles)
            else:
                bandit_step(args.host, st, cycle, last_score, stall_cycles)
        except Exception as exc:
            print(f"[Brain cycle {cycle} error] {exc}", flush=True)

        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
