"""
test_swarm.py - tests the whole swarm on made-up puzzles, in a temporary folder, away from the real data and the real host.

    python -X utf8 test_swarm.py [--worker PATH] [part ...]          parts: core sharing protocol council rights page package worker outage share
"""

import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import swarm_core as core  # noqa: E402

DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
NEW, META = "2026-07-28", "io.modelcontextprotocol/"
count = 0


def ok(condition, what, more=""):
    global count
    count += 1
    if not condition:
        raise AssertionError(f"{what} {more}")
    print(f"  ok  {what}")


def free_port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_data(folder: Path, puzzles=24, seed=1, waste=1.0):
    """Puzzles with programs that are longer than necessary: every target is made with a detour."""
    rng, P, B = random.Random(seed), [], {}
    for n in range(1, puzzles + 1):
        limit = 10 ** rng.choice((12, 15, 18))
        start = sorted(rng.sample(range(3, 60), 4))
        prog, regs, at, goals = [], start + [None] * 44, 4, []
        while len(goals) < 24:
            i, j = rng.sample([k for k in range(48) if regs[k] is not None], 2)
            k = rng.choice([k for k in range(4) if regs[k]])
            a, b, c = regs[i], regs[j], regs[k]
            t = a * b if rng.random() < 0.4 and a * b < limit // 100 else a + b
            if t + c > limit or t in goals or t in regs:
                continue
            d, e, f = at, 4 + (at - 3) % 44, 4 + (at - 2) % 44
            if {i, j, k} & {d, e, f}:
                at = 4 + (at - 3) % 44
                continue
            if t == a + b and rng.random() < waste:              # (a + c) + b - c instead of a + b
                prog += [["+", i, k, d], ["+", d, j, e], ["-", e, k, f]]
                regs[d], regs[e], regs[f] = a + c, a + c + b, t
                at = 4 + (at - 1) % 44
            else:
                prog.append(["*" if t == a * b else "+", i, j, d])
                regs[d], at = t, 4 + (at - 3) % 44
            goals.append(t)
        p = core.Puzzle(f"scored_{n:04d}", tuple(start), tuple(rng.sample(goals, len(goals))), limit)
        core.check(p, prog)
        P.append(p)
        B[p.id] = prog
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "puzzles.csv").open("w", newline="", encoding="utf8") as f:
        w = core.csv.writer(f)
        w.writerow(["id", "starting_values", "targets", "value_limit", "registers"])
        for p in P:
            w.writerow([p.id, json.dumps(p.start), json.dumps(p.targets), p.limit, p.registers])
    core.write_programs(folder / "best.csv", B)
    return P, B


class Host:
    def __init__(self, base: Path, *more, data=True, env=None):
        self.base, self.port, self.udp, self.more, self.env = base, free_port(), free_port(socket.SOCK_DGRAM), more, env or {}
        if data:
            make_data(base / "data")
        self.start()

    def start(self):
        self.log = (self.base / "host.log").open("ab")
        self.p = subprocess.Popen([sys.executable, "-X", "utf8", str(HERE / "host_server.py"), "--port", str(self.port), "--udp-port", str(self.udp), "--data", str(self.base / "data"), "--state", str(self.base / "state"), *self.more],
                                  stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=self.base, env={"ELF_SWARM_BIND": "127.0.0.1", **os.environ, "ELF_SWARM_TICK": "0.3", **self.env})
        for _ in range(100):
            try:
                self.get("/api/status")
                return self
            except OSError:
                if self.p.poll() is not None:
                    raise RuntimeError((self.base / "host.log").read_text(encoding="utf8", errors="replace")) from None
                time.sleep(0.1)
        raise RuntimeError("host does not start")

    def stop(self):
        self.p.kill()
        self.p.wait()
        self.log.close()

    def key(self):
        return (self.base / "state" / "key.txt").read_text(encoding="ascii").strip()

    def request(self, path, body=None, headers=None, at="127.0.0.1", method=None, timeout=60):
        q = urllib.request.Request(f"http://{at}:{self.port}{path}", None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})}, method=method)
        try:
            with DIRECT.open(q, timeout=timeout) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def get(self, path, **k):
        code, raw, _ = self.request(path, **k)
        if code != 200:
            raise OSError(f"{path}: {code} {raw[:200]}")
        return json.loads(raw)

    def post(self, path, body, **k):
        code, raw, _ = self.request(path, body, **k)
        if code != 200:
            raise OSError(f"{path}: {code} {raw[:200]}")
        return json.loads(raw)


class Mcp:
    """An agent over HTTP, with sessions (old) or without (new)."""

    def __init__(self, host, version="2025-06-18", **headers):
        self.host, self.version, self.n, self.headers, self.info = host, version, 0, headers, {"name": "test-agent", "version": "1"}
        if version != NEW:
            code, r, h = self.send("initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": self.info})
            self.first, self.headers["Mcp-Session-Id"] = r, h["Mcp-Session-Id"]
            self.headers["MCP-Protocol-Version"] = r["result"]["protocolVersion"]
            assert host.request("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, self.headers)[0] == 202

    def send(self, method, params=None, **headers):
        self.n += 1
        params, h = dict(params or {}), {"Accept": "application/json, text/event-stream", **self.headers}
        if self.version == NEW:
            params["_meta"] = {META + "protocolVersion": NEW, META + "clientCapabilities": {}, META + "clientInfo": self.info}
            h |= {"MCP-Protocol-Version": NEW, "Mcp-Method": method, **({"Mcp-Name": params["name"]} if "name" in params else {})}
        code, raw, head = self.host.request("/mcp", {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}, h | headers)
        return code, json.loads(raw), head

    def __call__(self, tool, fails=False, **args):
        code, r, _ = self.send("tools/call", {"name": tool, "arguments": args})
        if code != 200 or "result" not in r or r["result"]["isError"] != fails:
            raise AssertionError(f"{tool}: {code} {r}")
        return r["result"]["content"][0]["text"]


class Stdio:
    """An agent over the program elf_mcp.py."""

    def __init__(self, *args, version="2025-11-25"):
        self.p = subprocess.Popen([sys.executable, "-X", "utf8", str(HERE / "elf_mcp.py"), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.n, self.got, self.bell = 0, {}, threading.Condition()
        threading.Thread(target=self.read, daemon=True).start()
        self.first = self.send("initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "stdio-agent", "version": "2"}})
        self.write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def read(self):
        for raw in self.p.stdout:
            with self.bell:
                d = json.loads(raw)
                self.got[d["id"]] = d
                self.bell.notify_all()

    def write(self, d):
        self.p.stdin.write(json.dumps(d).encode() + b"\n")
        self.p.stdin.flush()

    def send(self, method, params=None):
        self.n += 1
        n = self.n
        self.write({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}})
        with self.bell:
            if not self.bell.wait_for(lambda: n in self.got, 70):
                raise AssertionError(f"no answer to {method}")
            return self.got.pop(n)

    def __call__(self, tool, fails=False, **args):
        r = self.send("tools/call", {"name": tool, "arguments": args})
        if "result" not in r or r["result"]["isError"] != fails:
            raise AssertionError(f"{tool}: {r}")
        return r["result"]["content"][0]["text"]

    def close(self):
        self.p.stdin.close()
        self.p.wait(10)


def agent_id(text):
    return core.re.search(r"ag_[0-9a-f]{8}", text)[0]


# ---------------------------------------------------------------------------------------------------------------------
def test_core(base):
    P, B = make_data(base / "data")
    Q, C = core.load_puzzles(base / "data" / "puzzles.csv"), core.read_programs(base / "data" / "best.csv")
    ok(len(Q) == len(P) and C == B, "puzzles and programs survive writing and reading")
    p, prog = P[0], B[P[0].id]
    ok(core.check(p, prog) == len(prog), "a good program passes both checks")
    bad = {"an empty register": [["+", 0, 47, 5]], "a register that does not exist": [["+", 0, 48, 5]], "zero": [["-", 0, 0, 5]], "missing targets": prog[:3], "a wrong operation": [["%", 0, 1, 5]], "a truth value as register": [["+", True, 1, 5]],
           "a step that is too short": [["+", 0, 1]], "a division with a rest": [["+", 0, 0, 5], ["+", 5, 1, 6], ["/", 6, 5, 7]]}
    for what, program in bad.items():
        for test in (core.run, core.replay):
            try:
                test(p, program)
                raise AssertionError(f"{test.__name__} accepts {what}")
            except (ValueError, KeyError, TypeError):
                pass
    ok(True, f"both checks refuse {len(bad)} kinds of wrong programs")
    text = "\n".join(f"{a}{op}{b}={v}" for op, a, b, v in core.equations(p, prog))
    again, peak = core.allocate(p, core.read_equations(p, text))
    ok(core.check(p, again) <= len(prog) and peak <= 48, "a program survives the way through equations")


def test_sharing(base):
    """Do the computers get work that fits their speed? With invented results of three computers."""
    import host_server
    make_data(base / "data", 30)
    c = host_server.SwarmCoordinator(base / "state", core.Data("alone", base / "data" / "puzzles.csv", base / "data" / "best.csv"), quiet=True)
    for k, r in enumerate(c.rows("SELECT puzzle_id FROM puzzles")):                              # the made-up puzzles are all easy: say that they are not
        c.conn.execute("UPDATE puzzles SET class=? WHERE puzzle_id=?", (core.CLASSES[k % 6], r["puzzle_id"]))
    real, rng, now = {"快": 2.0, "中": 1.0, "慢": 0.5}, random.Random(3), time.time()
    ids = {n: c.register_worker({"name": n, "threads": 8, "cpu_cores": 8}, "127.0.0.1")["worker_id"] for n in real}
    lease = c.lease_work(ids["快"])
    ok(lease["ok"] and lease["seconds"] <= 6, "a new computer begins with short tasks")
    work = {"快": ("i60", "i50"), "中": ("i50", "mix40"), "慢": ("mix40", "done")}               # no kind of work is done by all three
    for n, v in real.items():
        for k in range(200):
            s, cl = rng.choice(list(core.STRATEGIES)), rng.choice(work[n])
            usual = {"i60": 1000, "i50": 2000, "mix40": 5000, "done": 9000}[cl] * (3 if s == "sa_walk" else 1)
            c.conn.execute("INSERT INTO work_units(lease_id, work_key, puzzle_id, strategy, class, worker_id, status, leased_at, completed_at, moves, elapsed) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (f"{n}{k}", f"{n}{k}", "scored_0001", s, cl, ids[n], "done", now - 60, now, int(20 * v * usual * rng.uniform(0.8, 1.25)), 20.0))
    c.conn.commit()
    c.measure()
    ok(all(abs(c.speed[n] / v - 1) < 0.1 for n, v in real.items()), "the speed is measured right although the computers do different work", c.speed)
    share = {}
    for n in real:
        got = [c.lease_work(ids[n]) for _ in range(400)]
        kinds = [c.rows("SELECT class FROM puzzles WHERE puzzle_id=?", (g["puzzle_id"],))[0]["class"] for g in got]
        share[n] = sum(k in ("i60", "mix60") for k in kinds) / 400
        if n == "慢":
            ok(36 <= got[-1]["seconds"] <= 40, "a slow computer gets more time for a task")
    ok(share["快"] > share["中"] > share["慢"], "fast computers get more of the hard puzzles", share)
    print("      share of 60-bit puzzles:", share)
    t0 = time.time()
    for _ in range(200):
        c.lease_work(ids["中"])
    each = (time.time() - t0) / 200
    ok(each < 0.05, f"giving out a task takes {each * 1000:.1f} ms")
    c.close()


def test_protocol(base):
    host = Host(base)
    try:
        for version in ("2025-11-25", "2025-06-18", "2025-03-26"):
            a = Mcp(host, version)
            ok(a.first["result"]["protocolVersion"] == version and a.first["result"]["instructions"], f"initialize {version}")
        ok(Mcp(host, "2030-01-01").first["result"]["protocolVersion"] == "2025-11-25", "initialize with an unknown version offers our newest one")
        tools = a.send("tools/list")[1]["result"]["tools"]
        ok(len(tools) == 19 and all(len(json.dumps(t, ensure_ascii=False).encode()) < 5000 for t in tools), "tools/list, every description below 5000 bytes")
        ok("resultType" not in a.send("tools/list")[1]["result"], "the old protocol gets no new fields")
        ok({p["name"] for p in a.send("prompts/list")[1]["result"]["prompts"]} == {"queen", "advisor"}, "prompts/list")
        ok("早上前降 10 步" in a.send("prompts/get", {"name": "queen", "arguments": {"goal": "早上前降 10 步"}})[1]["result"]["messages"][0]["content"]["text"], "prompts/get with a wish of the owner")
        ok(a.send("ping")[1]["result"] == {}, "ping")
        ok(a.send("nonsense")[1]["error"]["code"] == -32601, "unknown method")
        ok(host.request("/mcp")[0] == 405, "GET /mcp is refused with 405")
        ok(host.request("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"MCP-Protocol-Version": "1999-01-01"})[0] == 400, "a bad version in the header is refused")
        ok(host.request("/mcp", b"{not json")[0] == 400, "broken JSON is refused")
        ok(host.request("/mcp", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}])[0] == 400, "several messages at once are refused")

        n = Mcp(host, NEW)
        d = n.send("server/discover")[1]["result"]
        ok(NEW in d["supportedVersions"] and d["resultType"] == "complete" and d["_meta"][META + "serverInfo"]["name"] == "elf-swarm", "server/discover")
        t = n.send("tools/list")[1]["result"]
        ok(t["resultType"] == "complete" and t["ttlMs"] > 0 and t["cacheScope"], "tools/list of the new protocol")
        code, r, _ = n.send("tools/list", **{"Mcp-Method": "tools/call"})
        ok(code == 400 and r["error"]["code"] == -32020, "a header that contradicts the body is refused")
        code, raw, _ = host.request("/mcp", {"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {"_meta": {META + "protocolVersion": "2099-01-01", META + "clientCapabilities": {}}}}, {"MCP-Protocol-Version": "2099-01-01"})
        ok(code == 400 and json.loads(raw)["error"]["code"] == -32022 and NEW in json.loads(raw)["error"]["data"]["supported"], "an unknown new version is refused with the list of ours")
        code, r, _ = n.send("nonsense")
        ok(code == 404 and r["error"]["code"] == -32601, "unknown method of the new protocol")
        ok(n.send("tools/call", {"name": "nonsense", "arguments": {}})[1]["error"]["code"] == -32602, "unknown tool")
        ok("总分" in n("overview") and "报到" in n("overview"), "looking around works without a name")
        ok("join" in n("say", fails=True, text="hallo"), "talking needs a name")
        me = agent_id(n("join", name="新客", want="queen"))
        ok("已发出" in n("say", text="hallo", agent_id=me), "without sessions the agent is known by its agent_id")
        ok("不认识" in n("say", fails=True, text="hallo", agent_id="ag_00000000"), "an invented agent_id is refused")

        s = Stdio("--host", f"127.0.0.1:{host.port}")
        ok(s.first["result"]["serverInfo"]["name"] == "elf-swarm" and len(s.send("tools/list")["result"]["tools"]) == 19, "the bridge over stdin and stdout")
        ok("总分" in s("overview"), "the bridge reaches the host")
        s.close()
        s = Stdio("--host", f"127.0.0.1:{free_port()}")
        ok("主机" in s("overview", fails=True), "the bridge explains what to do without a host")
        s.close()
    finally:
        host.stop()


def test_council(base):
    host = Host(base)
    try:
        q, a = Mcp(host), Stdio("--host", f"127.0.0.1:{host.port}")
        t = q("join", name="小克", model="Claude", want="queen", about="会写搜索")
        ok("蜂王，可以下命令" in t, "the first one becomes queen")
        t = a("join", name="小科", model="Codex", want="queen")
        ok("参谋。蜂王是 小克" in t and "接任" in t, "the second one becomes advisor")
        for tool, args in (("assign", {"puzzles": [1]}), ("set_policy", {"seconds": 5}), ("cancel", {"all": True}), ("set_worker", {"worker": "x"}), ("decide", {"proposal": 1, "approve": True})):
            assert "只有蜂王" in a(tool, fails=True, **args), tool
        ok(True, "an advisor cannot give orders")
        ok("小科" in q("news") and "没看" not in q("overview"), "the queen reads the news")
        a("say", text="我建议先算 i60", to="小克")
        ok("【有 1 条消息没看" in q("overview"), "every answer mentions unread messages")
        q("news")

        heard = {}
        th = threading.Thread(target=lambda: heard.update(text=q("news", wait=20), at=time.time()))
        th.start()
        time.sleep(0.7)
        a("say", text="醒醒")
        said = time.time()
        th.join()
        ok("醒醒" in heard["text"] and heard["at"] - said < 1.5, "a waiting agent wakes up when somebody speaks", heard)
        t0 = time.time()
        q("news", wait=1)
        ok(0.8 < time.time() - t0 < 4, "waiting ends in time")

        ok("没有策略" in a("propose", fails=True, title="x", orders=[{"do": "assign", "puzzles": [1], "strategy": "magic"}]), "a proposal with a wrong order is refused at once")
        t = a("propose", title="集中攻关", reason="它们最有空间", orders=[{"do": "assign", "puzzles": [1, 2, 3], "strategy": ["sa_walk"], "times": 4, "tag": "攻关"}, {"do": "set_policy", "seconds": 7, "priority": [{"puzzle": 5, "factor": 3}], "strategy_params": [{"strategy": "sa_walk", "sa_temp": 1.5}]}])
        n = int(core.re.search(r"提案 (\d+)", t)[1])
        ok(f"提案 {n}" in q("news") and "1 赞成" in q("vote", proposal=n, choice="yes", comment="同意"), "proposal and vote")
        ok(host.get("/api/brain/state")["injected_pending"] == 0, "nothing is carried out before the decision")
        ok("已执行" in q("decide", proposal=n, approve=True, answer="就这么办"), "the queen decides")
        s = host.get("/api/brain/state")
        ok(s["injected_pending"] == 12 and s["policy"]["default_seconds"] == 7 and s["policy"]["priority_puzzles"] == {"scored_0005": 3} and s["policy"]["strategy_params"]["sa_walk"]["sa_temp"] == 1.5, "the orders of the proposal are carried out", s["policy"])
        ok("已经有结果" in q("decide", fails=True, proposal=n, approve=False), "a proposal is decided only once")
        ok("撤掉还没派出的 12 批" in q("cancel", tag="攻关") and host.get("/api/brain/state")["injected_pending"] == 0, "cancel by tag")

        ok("24 批" in q("assign", puzzles="1, 2,scored_0003", strategy="core_holdout", times="8", params={"holdout_k": 3}), "numbers and lists as text are understood")
        for args, word in (({"puzzles": [5000]}, "没有题目"), ({"puzzles": [1], "params": {"x": 1}}, "没有参数"), ({"puzzles": [1], "times": 0}, "times"), ({"puzzles": [1], "bogus": 1}, "没有参数"), ({"puzzles": [1], "worker": "nobody"}, "没有叫"), ({}, "没有选到")):
            assert word in q("assign", fails=True, **args), (args, word)
        for args, word in (({}, "没有要改"), ({"class_weights": {"i70": 1}}, "只能是"), ({"seconds": 0}, "seconds"), ({"strategy_weights": {"sa_walk": 0, "core_holdout": 0, "mitm_lns": 0, "recombine": 0, "register_rescue": 0}}, "不能全是 0")):
            assert word in q("set_policy", fails=True, **args), (args, word)
        ok(True, "wrong orders are explained")
        W = lambda: host.get("/api/brain/state")["policy"]["class_weights"]
        q("set_policy", class_weights={"i60": 50, "i50": 20})
        ok(W()["i60"] == 0.5 and W()["i50"] == 0.2 and abs(sum(W().values()) - 1) < 0.01 and W()["mix60"] > W()["mix50"] > 0, "a part of the weights in per cent: the others divide up the remainder", W())
        q("set_policy", class_weights={"i60": 0.8})
        ok(W()["i60"] == 0.8 and abs(sum(W().values()) - 1) < 0.01, "or as a fraction of one", W())
        q("set_policy", strategy_weights={"core_holdout": 3, "mitm_lns": 1, "sa_walk": 1, "recombine": 0, "register_rescue": 0})
        ok(abs(host.get("/api/brain/state")["policy"]["strategy_weights"]["core_holdout"] - 0.6) < 0.001, "or all of them in any scale")
        ok(not host.post("/api/brain/policy", {"actor": "adaptive_brain", "strategy_weights": {"sa_walk": 1}})["ok"], "the automatic tuning stands down while there is a queen")

        P, B = core.load_puzzles(host.base / "data" / "puzzles.csv"), core.read_programs(host.base / "data" / "best.csv")
        pid = next(p for p in P if len(B[p]) > 30)
        t = a("puzzle", puzzle=int(pid[-4:]), program=True)
        ok("目标：" in t and len([x for x in t.splitlines() if "=" in x and x[0].isdigit()]) == len(B[pid]), "a puzzle with its program as equations")
        E = core.equations(P[pid], B[pid])
        made = {e[3]: e for e in E}
        better = []
        for op, x, y, v in E:                                    # x + y instead of ((x + c) + y) - c
            if op == "-" and x in made and made[x][0] == "+" and made[x][1] in made:
                inner = made[made[x][1]]
                if inner[0] == "+" and inner[2] == y:
                    better.append(("+", inner[1], made[x][2], v))
                    continue
            better.append((op, x, y, v))
        need, short = set(P[pid].targets), []
        for e in reversed(better):
            if e[3] in need:
                short.append(e)
                need |= {e[1], e[2]}
        lines = [f"{x}{op}{y}={v}" for op, x, y, v in reversed(short)]
        ok("没有算出来" in a("submit_program", fails=True, puzzle=pid, equations="\n".join(lines[:5])), "an unfinished program is refused")
        ok("起始数" in a("submit_program", fails=True, puzzle=pid, equations="999999+1=1000000"), "an equation with an unknown number is refused")
        lines = list(dict.fromkeys(lines))
        t = a("submit_program", puzzle=pid, equations="\n".join(lines))
        ok("已采用" in t and f"少 {len(B[pid]) - len(lines)} 步" in t, "a shorter program of an agent is taken over", t)
        time.sleep(1.5)
        ok(len(core.read_programs(host.base / "data" / "best.csv")[pid]) == len(lines), "best.csv is up to date")

        ok("交给 小科" in q("crown", action="give", to="小科", reason="轮班") and "只有蜂王" in q("assign", fails=True, puzzles=[1]), "the crown can be handed over")
        ok("已执行" in a("set_policy", paused=True) and host.get("/api/brain/state")["policy"]["paused"], "the new queen commands")
        ok("小科" in host.get("/api/hive/state")["queen"], "the web page knows the queen")
        host.post("/api/hive/crown", {"agent": agent_id(q("join", name="小克"))})
        ok(host.get("/api/hive/state")["queen"] == "小克", "the owner can appoint a queen; a second join is the same agent")
        host.post("/api/hive/say", {"text": "今晚专心算 i60"})
        ok("[主人] 主人：今晚专心算 i60" in a("news", wait=3), "agents hear the owner")
        n = int(core.re.search(r"提案 (\d+)", a("propose", title="继续算", orders=[{"do": "set_policy", "paused": False}]))[1])
        ok(host.post("/api/hive/decide", {"proposal": n, "approve": True})["ok"] and not host.get("/api/brain/state")["policy"]["paused"], "the owner can approve a proposal on the web page")
        a.close()
        time.sleep(0.5)
        ok(not [x for x in host.get("/api/hive/state")["agents"] if x["name"] == "小科"], "an agent that closes its program has left")
        host.request("/mcp", headers=q.headers, method="DELETE")
        ok("参谋" in Mcp(host)("join", name="小吉", want="queen"), "the crown is not free at once when the queen goes away")
        host.stop()
        host.start()
        ok("今晚专心算 i60" in Mcp(host)("news"), "the discussion survives a restart")
    finally:
        host.stop()


def test_keepers(base):
    host = Host(base)
    try:
        say = lambda tool, me="", place="", **a: json.loads(host.request("/api/hive/call", {"tool": tool, "args": {**({"agent_id": me} if me else {}), **a}})[1])
        order = lambda name: next(w for w in host.get("/api/status")["workers"] if w["name"] == name)
        q = agent_id(say("join", name="小克", want="queen")["text"])
        t = say("join", name="小科")["text"]
        a = agent_id(t)
        ok("参谋。蜂王是 小克" in t and "归你管" in t and "只有蜂王" in say("set_worker", a, worker="甲", max_threads=1)["text"], "without a computer an agent is an advisor")
        host.post("/api/register", {"name": "甲", "threads": 8})
        t = say("join", a, name="小科")["text"]
        ok("你的身份：甲 的蜂皇" in t and "蜂王是 小克" in t, "as soon as its computer works it looks after it", t)
        host.post("/api/register", {"name": "乙", "threads": 8})             # here all have the same address, so they say where they are
        say("join", a, name="小科", computer="甲")
        b, c = (agent_id(say("join", name=n, computer=w)["text"]) for n, w in (("小吉", "乙"), ("小迟", "甲")))
        ok(say("set_worker", a, max_threads=5)["ok"] and order("甲")["active_threads"] == 5 and order("乙")["active_threads"] == 8, "it sets the threads of its own computer")
        ok("只能管它" in say("set_worker", a, worker="乙", max_threads=1)["text"] and "只有蜂王" in say("set_policy", a, seconds=9)["text"] and "只有蜂王" in say("set_worker", c, worker="甲", max_threads=1)["text"], "but not another one, nor the policy; the second agent there is an advisor")
        ok(say("assign", a, puzzles=[1, 2], times=3, tag="试")["ok"] and say("assign", b, puzzles=[1], times=2, tag="试")["ok"] and "只给 甲" in say("overview", a)["text"], "it gives tasks to its own computer")
        ok("撤掉还没派出的 2 批" in say("cancel", b, all=True)["text"] and host.get("/api/status")["injected_pending"] == 6, "and takes back only these")
        ok(say("set_worker", q, worker="甲", max_threads=3)["ok"] and "蜂王 小克定的" in say("set_worker", a, max_threads=8)["text"], "what the queen has set stays")
        ok(say("set_worker", q, worker="甲", reset=True)["ok"] and say("set_worker", a, max_threads=6)["ok"], "until she takes it back")
        s = {x["name"]: x for x in host.get("/api/hive/state")["agents"]}
        ok(s["小科"]["keeps"] == ["甲"] and s["小吉"]["keeps"] == ["乙"] and s["小迟"]["keeps"] == [] and "小科（甲）" in say("overview", q)["text"], "everybody sees who looks after what", s)
        time.sleep(0.8)
        ok("现在是 乙 的蜂皇" in say("news", q)["text"], "the council hears of it")

        ok("烧 token" not in say("workers", a)["text"] and host.post("/api/hive/live", {"on": True})["live"] and "不要结束这一轮" in say("workers", a)["text"], "the owner lets the agents talk without a pause")
        ok("烧 token" in say("news", a)["text"] and "烧 token 模式：我要你" in host.get("/api/invite")["text"] and "{" not in host.get("/api/invite")["text"].replace('{"', ""), "they hear it, and the text for the next one says so")
        say("news", b)
        heard = {}
        th = threading.Thread(target=lambda: heard.update(text=say("news", b)["text"], at=time.time()))
        th.start()
        time.sleep(1)
        say("say", a, text="试试从大数往小数拆")
        spoken = time.time()
        th.join()
        ok("从大数往小数拆" in heard["text"] and heard["at"] - spoken < 1, "news waits by itself and hears an answer at once", heard)
        ok(host.request("/download/puzzles.csv")[1].startswith(b"id,") or b"scored_0001" in host.request("/download/puzzles.csv")[1][:3000], "an agent can fetch the puzzles for a search of its own")
        ok(not host.post("/api/hive/live", {"on": False})["live"] and "不要结束这一轮" not in say("workers", a)["text"], "and it ends when the owner says so")
        ok(f"继续用原来的 agent_id：{a}" in say("join", name="小科")["text"], "an agent that reports twice hears its number")
    finally:
        host.stop()


def test_rights(base):
    host, lan = Host(base, env={"ELF_SWARM_BIND": "0.0.0.0"}), ""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            lan = s.getsockname()[0]
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "overview", "arguments": {}}}
        ok(host.request("/mcp", call)[0] == 200, "this computer needs no key")
        ok(host.request("/mcp", call, {"Host": f"evil.example:{host.port}"})[0] == 403, "a foreign name for this computer is refused")
        ok(host.request("/mcp", call, {"Origin": "https://evil.example"})[0] == 403, "a foreign web page is refused")
        ok(host.request("/mcp", call, {"Origin": f"http://127.0.0.1:{host.port}"})[0] == 200, "our own page is not")
        ok(host.request("/mcp", call, {"X-Forwarded-For": "1.2.3.4"})[0] == 403, "a request through a tunnel needs the key")
        ok(host.request("/mcp", call, {"X-Forwarded-For": "1.2.3.4", "Authorization": f"Bearer {host.key()}"})[0] == 200, "and works with it")
        if lan and not lan.startswith("127."):
            ok(host.request("/api/status", at=lan)[0] == 200 and host.request("/", at=lan)[0] == 200, f"another computer ({lan}) may look")
            ok(host.key().encode() not in host.request("/", at=lan)[1] and host.key().encode() in host.request("/")[1], "the page shows the key only on this computer")
            for path, body in (("/mcp", call), ("/api/brain/policy", {"default_seconds": 1}), ("/api/hive/say", {"text": "x"}), ("/api/hive/crown", {"agent": ""}), ("/api/hive/merge", b"id,program\n"), ("/api/hive/call", {"tool": "overview"}), ("/api/brain/sync", {})):
                assert host.request(path, body, at=lan)[0] == 401, path
            assert host.request("/download/best.csv", at=lan)[0] == host.request("/api/hive/state", at=lan)[0] == 401
            ok(True, "but gives no orders without the key")
            ok(host.request("/mcp", call, {"X-Elf-Key": host.key()}, at=lan)[0] == 200 and host.request("/mcp", call, {"X-Elf-Key": "0" * 32}, at=lan)[0] == 401, "the right key opens, a wrong one does not")
            ok(host.post("/api/register", {"name": "LAN-PC", "threads": 2}, at=lan)["ok"], "and may compute without a key")
            open_, full = host.get("/api/invite", at=lan), host.get("/api/invite")
            ok(not open_["key"] and host.key() not in open_["text"] and full["key"] and f"Bearer {host.key()}" in full["text"] and str(host.port) in full["text"] and "{" not in full["text"].replace('{"', ""), "the text for an agent there holds the key only if it is copied here")
            tools = {t["name"]: t for t in host.get("/api/hive/tools", at=lan)["tools"]}
            head = {"Authorization": f"Bearer {host.key()}"}
            say = lambda tool, **a: json.loads(host.request("/api/hive/call", {"tool": tool, "args": a}, head, at=lan)[1])
            r = say("join", name="小参@另一台", want="advisor")
            me = agent_id(r["text"])
            ok(len(tools) == 19 and "want" in tools["join"]["args"]["properties"] and r["ok"] and say("say", agent_id=me, text="你好")["ok"] and say("overview", agent_id=me)["ok"] and not say("say", text="谁?")["ok"], "an agent there takes part with plain HTTP requests")
        code, raw, _ = host.request("/download/best.csv")
        ok(code == 200 and raw.startswith(b"id,program"), "best.csv can be downloaded here")
        host.post("/api/register", {"name": "<img src=x onerror=alert(1)>", "threads": 1})
        ok(b"innerHTML" not in host.request("/")[1], "the page writes names only as text")
    finally:
        host.stop()


def test_page(base):
    make_data(base / "data")
    P, B = core.load_puzzles(base / "data" / "puzzles.csv"), core.read_programs(base / "data" / "best.csv")
    score, first = sum(map(len, B.values())), next(iter(B))
    x = {"version": 1, "made": 5, "score": score, "start": score + 50, "goals": {"note": "x", "list": [["目标", score - 40]]}, "history": [[time.time() - 9000, score + 50], [time.time() - 5000, score + 7]], "public": {k: len(v) + 2 for k, v in B.items()},
         "class": {"i60": {"puzzles": 1, "improved": 1, "steps": 90}}, "lessons": [{"key": "run1", "kind": "works", "title": "旧经验", "text": "从前"}], "programs": {first: [B[first], [["+", 0, 0, 0]]]}, "near": {}}
    (base / "data" / "experience.json").write_text(json.dumps(x), encoding="utf8")
    host = Host(base, data=False)
    try:
        h = host.get("/api/history")
        ok(h["start"] == score + 50 and h["score"] == score and [p[1] for p in h["points"]][:3] == [score + 50, score + 7, score] and h["goals"]["list"][0][0] == "目标", "the history begins with the earlier runs", h)
        m = host.get("/api/puzzles")
        ok(len(m["rows"]) == len(B) and all(r[3] == 2 for r in m["rows"]), "the map knows what every puzzle has saved")
        ok(host.get("/api/lessons")["lessons"][0]["title"] == "旧经验" and host.get("/api/status")["elites_in_pool"] == 1, "lessons and right programs of the file are taken over, wrong ones are not")
        ok(host.get("/api/status")["policy"]["class_weights"]["i60"] > 0.4, "its gains decide where the time goes")
        r = host.post("/api/hive/learn", {"kind": "fails", "title": "新的", "text": "试过"})
        ok(r["ok"] and not host.post("/api/hive/learn", {"kind": "x", "title": "a", "text": "b"})["ok"] and len(host.get("/api/lessons")["lessons"]) == 2, "the owner adds a lesson")
        q = Mcp(host)
        q("join", name="小克", want="queen")
        ok("旧经验" in q("experience") and "新的" in q("experience", kind="fails") and "旧经验" not in q("experience", kind="fails"), "an agent reads the lessons")
        q("learn", kind="works", title="第三条", text="80 批省 3 步")
        ok(len(host.get("/api/lessons")["lessons"]) == 3, "and adds one")
        w = host.post("/api/register", {"name": "甲", "threads": 2})["worker_id"]
        a = host.post("/api/lease", {"worker_id": w, "slot": 1})
        s = host.get("/api/status")
        ok(a["ok"] and a["class"] in core.CLASSES and s["running"][0]["slot"] == 1 and s["running"][0]["seconds"] > 0, "the page sees what every thread does")
        ok(host.post("/api/hive/order", {"do": "set_worker", "worker": "甲", "max_threads": 1})["ok"] and host.get("/api/status")["workers"][0]["active_threads"] == 1, "the owner limits a computer")
        ok(host.post("/api/heartbeat", {"worker_id": w})["score"] == score, "a computer hears the score")
        ok(host.get("/api/settings")["ok"] and host.post("/api/own/share", {"folder": str(base / "wolke")})["ok"] and (base / "wolke").is_dir() and not host.post("/api/own/share", {"folder": "x"})["ok"], "the shared folder can be set on the page")
        host.stop()
        host.start()
        ok(len(host.get("/api/lessons")["lessons"]) == 3, "lessons are not read twice")
    finally:
        host.stop()


def test_package(base):
    """The package that the page makes, unpacked in a folder with spaces and started with the Python inside it."""
    host, file = Host(base), None
    try:
        host.post("/api/hive/learn", {"kind": "works", "title": "带走的经验", "text": "x"})
        r = host.post("/api/own/package", {})
        file = Path(r["file"])
        code, raw, _ = host.request("/download/package?name=" + r["name"])
        ok(r["ok"] and code == 200 and len(raw) == r["size"], f"the page makes a package ({r['size'] / 1e6:.0f} MB)")
        ok(host.request("/download/package?name=../host_server.py")[0] == 404, "and gives nothing else away")
        with zipfile.ZipFile(file) as z:
            names = z.namelist()
            z.extractall(base / "另一台 电脑")
        ok(not [n for n in names if "/state/" in n or n.endswith((".cmd", ".sqlite", "key.txt", "elf_worker.ini"))] and "ElfSwarm/使用说明.txt" in names, "without the key and the database")
    finally:
        host.stop()
        if file:
            file.unlink(missing_ok=True)
    top = base / "另一台 电脑" / "ElfSwarm"
    if os.name == "nt":
        ok((top / "ElfSwarm.exe").is_file(), "the program lies on top")
    new = Host.__new__(Host)
    new.base, new.port, new.udp, new.env, new.more = top, free_port(), free_port(), {}, []
    log = (base / "new.log").open("wb")
    python = top / "app" / "python" / "python.exe"
    p = subprocess.Popen([str(python if python.is_file() else sys.executable), "-X", "utf8", str(top / "app" / "host_server.py"), "--port", str(new.port), "--udp-port", str(new.udp)], stdout=log, stderr=log, stdin=subprocess.DEVNULL, env={"ELF_SWARM_BIND": "127.0.0.1", "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PATH": ""})
    try:
        for _ in range(100):
            time.sleep(0.2)
            try:
                if new.get("/api/ping")["ok"]:
                    break
            except OSError:
                pass
        ok(new.get("/api/status")["current_score"] == r["score"], "it starts on the other computer without an installed Python")
        ok("带走的经验" in str(new.get("/api/lessons")), "with everything that has been learned")
        ok(new.post("/api/own/stop", {})["ok"] and p.wait(10) == 0, "and stops when the program asks for it")
    finally:
        p.kill()
        log.close()


def test_worker(base, exe):
    host, W = Host(base), []
    try:
        before = host.get("/api/status")["current_score"]
        for name, threads in (("快机", 4), ("慢机", 2)):
            (base / name).mkdir()
            W.append(subprocess.Popen([*exe, "--host", "127.0.0.1", "--port", str(host.port), "--threads", str(threads), "--name", name], cwd=base / name, stdout=(base / f"{name}.log").open("wb"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL))
        q = Mcp(host)
        q("join", name="小克", want="queen")
        q("set_policy", seconds=2)
        q("assign", pick={"class": list(core.CLASSES), "count": 12, "by": "random"}, strategy=["core_holdout", "mitm_lns"], seconds=1, tag="试验")
        for _ in range(60):
            time.sleep(0.5)
            s = host.get("/api/status")
            if s["done_tasks"] >= 45 and s["current_score"] < before:
                break
        ok(s["online_workers"] == 2 and s["total_threads"] == 6, "two computers are online")
        ok(s["current_score"] < before, f"they shorten programs: {before} -> {s['current_score']}")
        time.sleep(1.5)
        P, B = core.load_puzzles(base / "data" / "puzzles.csv"), core.read_programs(base / "data" / "best.csv")
        ok(sum(core.check(P[k], v) for k, v in B.items()) <= s["current_score"], "best.csv has the new programs, and all of them are right")
        t = q("results", by="tag")
        ok("试验 | 24" in t, "results by tag", t)
        ok("快机 | 在线 | 4/4" in q("workers"), "the list of computers", q("workers"))
        q("set_worker", worker="快机", max_threads=1)
        q("set_worker", worker="慢机", paused=True)
        time.sleep(4.5)
        s = host.get("/api/status")
        ok(s["active_leases"] <= 1 and s["active_threads"] == 1, "limits for single computers", s["active_leases"])
        q("set_worker", worker="慢机", reset=True, strategies=["sa_walk"])
        q("set_worker", worker="快机", reset=True)
        t0 = time.time()
        time.sleep(7)
        done = [r for r in host.get("/api/status")["workers"] if r["name"] == "慢机"][0]
        ok(done["active_threads"] == 2 and done["rule"]["strategies"] == ["sa_walk"], "limits can be changed again")
        t = q("results", by="strategy", worker="慢机", hours=round((time.time() - t0) / 3600 - 0.0009, 4))
        ok("sa_walk" in t and "core_holdout" not in t, "a computer does only what it is allowed to", t)
        q("set_policy", paused=True)
        time.sleep(4)
        ok(host.get("/api/status")["active_leases"] == 0, "pause for everybody")
    finally:
        for w in W:
            w.kill()
        host.stop()


def test_outage(base, exe):
    host, w = Host(base), None
    try:
        q = Mcp(host)
        q("join", name="小克", want="queen")
        q("set_policy", seconds=3, strategy_weights={"core_holdout": 1})
        (base / "pc").mkdir()
        w = subprocess.Popen([*exe, "--host", "127.0.0.1", "--port", str(host.port), "--threads", "3", "--name", "家里"], cwd=base / "pc", stdout=(base / "pc.log").open("wb"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        for _ in range(40):
            time.sleep(0.25)
            if host.get("/api/status")["active_leases"] == 3:
                break
        host.stop()                                              # in the middle of the work
        time.sleep(5)
        before = sum(map(len, core.read_programs(base / "data" / "best.csv").values()))
        host.start()
        for _ in range(60):
            time.sleep(0.25)
            s = host.get("/api/status")
            if s["current_score"] < before:
                break
        log = (base / "pc.log").read_text(encoding="utf8", errors="replace")
        ok("新解先留着" in log and s["current_score"] < before, "a result found while the host was away arrives later", log[-500:])
        host.stop()
        shutil.rmtree(base / "state")                            # a host that was set up anew
        host.start()
        for _ in range(60):
            time.sleep(0.25)
            s = host.get("/api/status")
            if s["done_tasks"] >= 2:
                break
        ok(s["online_workers"] == 1 and s["done_tasks"] >= 2, "the computer registers again with a new host")
    finally:
        if w:
            w.kill()
        host.stop()


def test_share(base):
    make_data(base / "a" / "data")
    shutil.copytree(base / "a" / "data", base / "b" / "data")
    A, B = Host(base / "a", "--share", str(base / "cloud"), data=False), Host(base / "b", "--share", str(base / "cloud"), data=False)
    try:
        P, prog = core.load_puzzles(base / "a" / "data" / "puzzles.csv"), core.read_programs(base / "a" / "data" / "best.csv")
        better = {}
        for pid in list(P)[:6]:                                  # leaves out what is not needed
            E, need, keep = core.equations(P[pid], prog[pid]), set(P[pid].targets), []
            made = {e[3]: e for e in E}
            E = [("+", made[made[x][1]][1], made[x][2], v) if op == "-" and x in made and made[x][0] == "+" and made[x][1] in made and made[made[x][1]][0] == "+" and made[made[x][1]][2] == y else (op, x, y, v) for op, x, y, v in E]
            for e in reversed(E):
                if e[3] in need:
                    keep.append(e)
                    need |= {e[1], e[2]}
            better[pid] = core.allocate(P[pid], keep[::-1])[0]
        file = base / "found.csv"
        core.write_programs(file, better)
        before = A.get("/api/status")["current_score"]
        r = A.post("/api/hive/merge", file.read_bytes())
        ok(r["ok"] and r["better"] == 6 and r["steps"] > 0, "a file with better programs is merged")
        r = A.post("/api/hive/merge", file.read_bytes())
        ok(r["better"] == 0, "the second time there is nothing new")
        core.write_programs(file, {pid: [["+", 0, 1, 5]] for pid in better})
        r = A.post("/api/hive/merge", file.read_bytes())
        ok(r["refused"] == 6 and r["better"] == 0, "wrong programs are thrown away")
        for _ in range(90):
            time.sleep(0.3)
            if B.get("/api/status")["current_score"] < before:
                break
        ok(A.get("/api/status")["current_score"] == B.get("/api/status")["current_score"] < before, "two hosts swap their programs through a shared folder")
        ok(A.get("/api/brain/puzzle/7")["ok"], "details of a puzzle")
        seeds = [h.post("/api/lease", {"worker_id": h.post("/api/register", {"name": "x", "threads": 1})["worker_id"], "slot": 0})["seed_start"] for h in (A, B)]
        ok(abs(seeds[0] - seeds[1]) >= 1 << 24, "two hosts use different seeds")
    finally:
        A.stop()
        B.stop()


def main():
    args, exe = sys.argv[1:], next((d / "ElfSwarm.exe" for d in (HERE, HERE.parent) if (d / "ElfSwarm.exe").is_file()), HERE / "ElfSwarm.exe")
    if "--worker" in args:
        k = args.index("--worker")
        exe = Path(args[k + 1]).resolve()
        del args[k:k + 2]
    run = [str(exe), *(["--console"] if os.name == "nt" else [])]
    parts = {"core": test_core, "sharing": test_sharing, "protocol": test_protocol, "council": test_council, "keepers": test_keepers, "rights": test_rights, "page": test_page, "package": test_package, "worker": lambda b: test_worker(b, run), "outage": lambda b: test_outage(b, run), "share": test_share}
    base, t0 = Path(tempfile.mkdtemp(prefix="elf_swarm_test_")), time.time()
    try:
        for name in args or parts:
            print(f"{name}:", flush=True)
            (base / name).mkdir()
            parts[name](base / name)
    except BaseException:
        for f in base.rglob("*.log"):
            text = f.read_text(encoding="utf8", errors="replace")
            print(f"--- {f.relative_to(base)}\n{text[-1500:]}", file=sys.stderr)
        raise
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print(f"all {count} checks passed in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
