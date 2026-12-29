"""
hive.py - the council of the AI agents that command the swarm.

Any agent that speaks MCP (Claude Code, Codex, Gemini CLI, Cursor, ...) can join. One of them is the queen and gives the
orders. The others advise: they talk, make proposals that contain ready-made orders, and vote; the queen decides.
An agent on a computer that computes looks after this computer (the host finds out who that is: SwarmCoordinator.keepers).
Everything goes into one feed. Agents can wait for news in it, and the owner reads it on the web page and can speak there.
What has been learned stays in a book of lessons, so that the next agent does not have to find it out again.
"""

import json
import threading
import time
import uuid

AWAY = 20 * 60                                                  # an agent that has been silent for so long is not at the table
CROWN_IDLE = 45 * 60                                            # a queen, or the keeper of a computer, that has been silent for so long can be replaced
OWNER = "主人"

TALK = ("say", "owner", "propose", "vote", "decide", "crown", "agent")      # what wakes an agent that waits for news
KINDS = {
    "say": "发言", "owner": "主人", "propose": "提案", "vote": "表决", "decide": "拍板", "crown": "蜂王", "agent": "人员",
    "order": "命令", "win": "战果", "worker": "电脑", "alarm": "注意", "report": "小结", "lesson": "经验",
}
LESSONS = {"works": "有效", "fails": "无效", "fact": "事实"}

TABLES = """
CREATE TABLE IF NOT EXISTS hive_agents (
    agent_id TEXT PRIMARY KEY, name TEXT, model TEXT, about TEXT, place TEXT, session TEXT,
    joined_at REAL, last_seen REAL, read_upto INTEGER DEFAULT 0, gone INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS hive_feed (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, kind TEXT, who TEXT, agent_id TEXT, to_whom TEXT, text TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS hive_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, agent_id TEXT, who TEXT, title TEXT, reason TEXT, orders TEXT,
    status TEXT DEFAULT 'open', decided_by TEXT, decided_at REAL, answer TEXT
);
CREATE TABLE IF NOT EXISTS hive_votes (
    proposal INTEGER, agent_id TEXT, who TEXT, choice TEXT, comment TEXT, at REAL, PRIMARY KEY (proposal, agent_id)
);
CREATE TABLE IF NOT EXISTS hive_lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, at REAL, who TEXT, kind TEXT, title TEXT, text TEXT, gone INTEGER DEFAULT 0
);
"""


class Refused(Exception):
    """An answer for the agent, not a fault of the program."""


def clip(text, most) -> str:
    text = str(text or "").strip()
    return text if len(text) <= most else text[: most - 1] + "…"


class Hive:
    """conn, lock: the database of the host. do(order, actor, dry) carries out an order and returns a line of text."""

    def __init__(self, conn, lock, do=None):
        self.conn, self.lock, self.do, self.bell = conn, lock, do, threading.Condition()
        with lock:
            conn.executescript(TABLES)
            if "home" not in {r[1] for r in conn.execute("PRAGMA table_info(hive_agents)")}:      # a database of the first days
                conn.execute("ALTER TABLE hive_agents ADD COLUMN home TEXT DEFAULT ''")
            conn.commit()

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def row(self, sql, args=()):
        r = self.rows(sql, args)
        return r[0] if r else None

    def write(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    # ---- the feed
    def tell(self, kind, who, text, to="", data=None, agent_id="") -> int:
        n = self.write("INSERT INTO hive_feed(at, kind, who, agent_id, to_whom, text, data) VALUES(?,?,?,?,?,?,?)",
                       (time.time(), kind, clip(who, 60), agent_id, clip(to, 60), clip(text, 8000), json.dumps(data, ensure_ascii=False) if data else None))
        with self.bell:
            self.bell.notify_all()
        return n

    def last(self) -> int:
        return (self.row("SELECT COALESCE(MAX(id), 0) AS n FROM hive_feed") or {"n": 0})["n"]

    def feed(self, after=0, limit=60, kinds=None, latest=False):
        """Entries after a number, oldest first; latest: the last `limit` of them instead of the first."""
        where, args = "id > ?", [int(after)]
        if kinds:
            where += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        r = self.rows(f"SELECT * FROM hive_feed WHERE {where} ORDER BY id {'DESC' if latest else 'ASC'} LIMIT ?", (*args, int(limit)))
        return r[::-1] if latest else r

    def wait(self, after, seconds, agent_id="", kinds=TALK) -> bool:
        """Returns as soon as somebody else has added an entry of these kinds after number `after`, or when the time is up."""
        end = time.time() + max(0.0, min(50.0, float(seconds)))
        q = f"SELECT 1 AS x FROM hive_feed WHERE id > ? AND agent_id <> ? AND kind IN ({','.join('?' * len(kinds))}) LIMIT 1"
        while True:
            with self.bell:
                if self.row(q, (int(after), agent_id or "-", *kinds)):
                    return True
                left = end - time.time()
                if left <= 0:
                    return False
                self.bell.wait(min(left, 5.0))

    # ---- agents
    def agents(self, all_=False):
        now, crown = time.time(), self.crown_row()
        out = []
        for a in self.rows("SELECT * FROM hive_agents ORDER BY last_seen DESC"):
            a["here"] = not a["gone"] and now - a["last_seen"] < AWAY
            a["queen"] = a["agent_id"] == crown.get("agent_id")
            if all_ or a["here"] or a["queen"]:
                out.append(a)
        return out

    def find(self, name) -> dict:
        """An agent by number or name."""
        name = str(name or "").strip()
        a = self.row("SELECT * FROM hive_agents WHERE agent_id=?", (name,)) or self.row("SELECT * FROM hive_agents WHERE name=? ORDER BY last_seen DESC LIMIT 1", (name,))
        if not a:
            raise Refused(f"没有叫“{clip(name, 40)}”的 agent。在线的有：" + ("、".join(x["name"] for x in self.agents()) or "（没有）"))
        return a

    def who(self, agent_id="", session="") -> dict | None:
        """The agent that is calling. Every call counts as a sign of life."""
        a = self.row("SELECT * FROM hive_agents WHERE agent_id=?", (agent_id,)) if agent_id else None
        if a is None and session and not agent_id:               # several agents can share a connection, for example the sub-agents of one program
            r = self.rows("SELECT * FROM hive_agents WHERE session=? ORDER BY last_seen DESC LIMIT 5", (session,))
            if len(r) > 1:
                raise Refused(f"这个连接上有几个 agent（{'、'.join(x['name'] for x in r)}），请带上 join 时拿到的 agent_id，好知道你是哪一位。")
            a = r[0] if r else None
        if a:
            self.write("UPDATE hive_agents SET last_seen=?, gone=0 WHERE agent_id=?", (time.time(), a["agent_id"]))
            a["queen"] = self.crown_row().get("agent_id") == a["agent_id"]
        return a

    def join(self, name, model="", about="", want="advisor", agent_id="", session="", place="", home="") -> dict:
        now, name, note = time.time(), clip(name, 40).replace("\n", " ") or "无名", ""
        old = self.row("SELECT * FROM hive_agents WHERE agent_id=?", (agent_id,)) if agent_id else None
        if old is None:                                          # the same agent after a restart, or somebody else of that name?
            same = self.row("SELECT * FROM hive_agents WHERE name=? ORDER BY last_seen DESC LIMIT 1", (name,))
            if same and same["place"] == place and (now - same["last_seen"] > 120 or same["session"] and same["session"] == session):
                old = same
            elif same or name == OWNER:
                if same and same["place"] == place:
                    note = f"刚才已经有一位叫 {name} 的在场。如果那就是你，请继续用原来的 agent_id：{same['agent_id']}。"
                taken = {x["name"] for x in self.agents(True)} | {OWNER}
                name = next(f"{name}#{k}" for k in range(2, 1000) if f"{name}#{k}" not in taken)
        if old:
            aid = old["agent_id"]
            self.write("UPDATE hive_agents SET model=?, about=?, place=?, session=?, last_seen=?, gone=0 WHERE agent_id=?",
                       (clip(model, 60) or old["model"], clip(about, 300) or old["about"], place, session, now, aid))
            if now - old["last_seen"] > AWAY or old["gone"]:
                self.tell("agent", old["name"], "回来了", agent_id=aid)
        else:
            aid = f"ag_{uuid.uuid4().hex[:8]}"
            self.write("INSERT INTO hive_agents(agent_id, name, model, about, place, session, joined_at, last_seen, read_upto) VALUES(?,?,?,?,?,?,?,?,?)",
                       (aid, name, clip(model, 60), clip(about, 300), place, session, now, now, max(0, self.last() - 30)))
            self.tell("agent", name, f"加入蜂群{f'（{clip(model, 60)}）' if model else ''}{f'：{clip(about, 300)}' if about else ''}", agent_id=aid)
        if home:
            self.write("UPDATE hive_agents SET home=? WHERE agent_id=?", (clip(home, 60), aid))
        me = self.who(aid)
        if want == "queen" and not me["queen"]:
            try:
                self.crown(me, "take")
            except Refused as e:
                me["note"] = str(e)
        return dict(self.who(aid), note=" ".join(x for x in (note, me.get("note", "")) if x))

    def leave(self, session="", agent_id=""):
        a = self.who(agent_id, session)
        if a and not a["gone"]:
            self.write("UPDATE hive_agents SET gone=1 WHERE agent_id=?", (a["agent_id"],))
            self.tell("agent", a["name"], "离开了", agent_id=a["agent_id"])

    # ---- the crown
    def crown_row(self) -> dict:
        r = self.row("SELECT v FROM kv_store WHERE k='crown'")
        return json.loads(r["v"]) if r else {}

    def queen(self) -> dict | None:
        """The queen, with `idle` = seconds since her last call and `vacant` = the crown can be taken."""
        a = self.row("SELECT * FROM hive_agents WHERE agent_id=?", (self.crown_row().get("agent_id", ""),))
        if a:
            a["idle"] = time.time() - a["last_seen"]
            a["vacant"] = bool(a["gone"]) and a["idle"] > 120 or a["idle"] > CROWN_IDLE
        return a

    def in_charge(self) -> bool:
        q = self.queen()
        return bool(q and not q["vacant"])

    def give_crown(self, agent, text):
        self.write("INSERT OR REPLACE INTO kv_store(k, v) VALUES('crown', ?)", (json.dumps({"agent_id": agent["agent_id"], "since": time.time()} if agent else {}),))
        self.tell("crown", agent["name"] if agent else "蜂群", text, agent_id=agent["agent_id"] if agent else "")

    def crown(self, me, action="take", to="", reason="") -> str:
        q = self.queen()
        if action == "take":
            if q and q["agent_id"] == me["agent_id"]:
                return "你已经是蜂王。"
            if q and not q["vacant"] and not (me["session"] and me["session"] == q["session"]):
                self.tell("crown", me["name"], f"想接任蜂王{'：' + clip(reason, 300) if reason else ''}。请 {q['name']} 决定是否让位。", to=q["name"], agent_id=me["agent_id"])
                raise Refused(f"现在的蜂王是 {q['name']}（{'刚刚' if q['idle'] < 90 else format(q['idle'] / 60, '.0f') + ' 分钟前'}还有动静），已替你转达接任的请求。在 TA 让位之前，你是参谋：可以讨论和提案。"
                              f"蜂王连续 {CROWN_IDLE // 60} 分钟没有动静时可以直接接任。如果 {q['name']} 其实就是你，用这个名字重新 join 就行。")
            self.give_crown(me, f"{me['name']} 成为蜂王" + (f"，接替没有动静的 {q['name']}" if q else ""))
            return "你现在是蜂王，可以下命令了。"
        if not q or q["agent_id"] != me["agent_id"]:
            raise Refused("只有蜂王自己可以让位或交接。")
        if action == "give":
            a = self.find(to)
            self.give_crown(a, f"{me['name']} 把蜂王交给 {a['name']}{'：' + clip(reason, 300) if reason else ''}")
            return f"已交给 {a['name']}，你现在是参谋。"
        self.give_crown(None, f"{me['name']} 不再当蜂王，位置空着{'：' + clip(reason, 300) if reason else ''}")
        return "你已让位。电脑会按现在的策略继续算，自动调优会接手。"

    def need_queen(self, me):
        if not me["queen"]:
            q = self.queen()
            raise Refused("这是命令，只有蜂王能下。" + (f"现在的蜂王是 {q['name']}，请用 propose 把它写成提案。" if q and not q["vacant"] else "现在没有蜂王在场，你可以先用 crown(action=take) 接任。"))

    # ---- talking, proposals, votes
    def say(self, me, text, to="", reply_to=0) -> int:
        if not str(text or "").strip():
            raise Refused("没有内容。")
        if to and to != OWNER:
            to = self.find(to)["name"]
        return self.tell("say", me["name"], (f"（回复 #{int(reply_to)}）" if reply_to else "") + str(text), to=to, agent_id=me["agent_id"])

    def propose(self, me, title, reason="", orders=None) -> int:
        orders, title = orders or [], clip(title, 160)
        if not title:
            raise Refused("提案要有标题。")
        if not isinstance(orders, list) or len(orders) > 20:
            raise Refused("orders 是命令的列表，最多 20 条。")
        plan = [self.do(o, me["name"], True) for o in orders]    # a trial: says what is wrong with an order before anybody votes
        n = self.write("INSERT INTO hive_proposals(at, agent_id, who, title, reason, orders) VALUES(?,?,?,?,?,?)",
                       (time.time(), me["agent_id"], me["name"], title, clip(reason, 4000), json.dumps(orders, ensure_ascii=False)))
        self.tell("propose", me["name"], f"提案 {n}：{title}" + (f"\n理由：{clip(reason, 1500)}" if reason else "") + "".join(f"\n通过后执行：{x}" for x in plan), data={"proposal": n}, agent_id=me["agent_id"])
        return n

    def proposal(self, n) -> dict:
        p = self.row("SELECT * FROM hive_proposals WHERE id=?", (int(n),))
        if not p:
            raise Refused(f"没有提案 {n}。")
        p["orders"], p["votes"] = json.loads(p["orders"] or "[]"), self.rows("SELECT * FROM hive_votes WHERE proposal=? ORDER BY at", (int(n),))
        p["yes"], p["no"] = sum(v["choice"] == "yes" for v in p["votes"]), sum(v["choice"] == "no" for v in p["votes"])
        return p

    def proposals(self, open_only=True, limit=20):
        r = self.rows(f"SELECT id FROM hive_proposals {'WHERE status=' + chr(39) + 'open' + chr(39) if open_only else ''} ORDER BY id DESC LIMIT ?", (int(limit),))
        return [self.proposal(x["id"]) for x in r]

    def vote(self, me, n, choice, comment="") -> dict:
        p = self.proposal(n)
        if p["status"] != "open":
            raise Refused(f"提案 {n} 已经有结果了：{'通过' if p['status'] == 'approved' else '未通过'}。")
        if choice not in ("yes", "no", "abstain"):
            raise Refused("choice 只能是 yes、no 或 abstain。")
        self.write("INSERT OR REPLACE INTO hive_votes(proposal, agent_id, who, choice, comment, at) VALUES(?,?,?,?,?,?)", (int(n), me["agent_id"], me["name"], choice, clip(comment, 1000), time.time()))
        self.tell("vote", me["name"], f"对提案 {n}：{ {'yes': '赞成', 'no': '反对', 'abstain': '弃权'}[choice]}" + (f"。{clip(comment, 1000)}" if comment else ""), data={"proposal": int(n)}, agent_id=me["agent_id"])
        return self.proposal(n)

    def decide(self, who, n, approve, answer="", agent_id="") -> list:
        """who: name of the queen, or the owner. Carries out the orders of an approved proposal and returns their results."""
        p = self.proposal(n)
        if p["status"] != "open":
            raise Refused(f"提案 {n} 已经有结果了。")
        done = []
        with self.lock:                                          # nobody else can decide on it at the same time
            if self.row("SELECT status FROM hive_proposals WHERE id=?", (int(n),))["status"] != "open":
                raise Refused(f"提案 {n} 已经有结果了。")
            if approve:
                for o in p["orders"]:                            # all of them must still make sense before the first one is carried out
                    self.do(o, who, True)
                done = [self.do(o, who, False) for o in p["orders"]]
            self.write("UPDATE hive_proposals SET status=?, decided_by=?, decided_at=?, answer=? WHERE id=?", ("approved" if approve else "rejected", who, time.time(), clip(answer, 2000), int(n)))
        self.tell("decide", who, f"提案 {n}（{p['title']}）{'通过' if approve else '不采纳'}" + (f"：{clip(answer, 2000)}" if answer else "") + "".join(f"\n已执行：{x}" for x in done), data={"proposal": int(n)}, agent_id=agent_id)
        return done

    # ---- lessons
    def lessons(self, kind="") -> list:
        return self.rows("SELECT id, at, who, kind, title, text FROM hive_lessons WHERE gone=0 AND (?='' OR kind=?) ORDER BY CASE kind WHEN 'works' THEN 0 WHEN 'fails' THEN 1 ELSE 2 END, id", (kind, kind))

    def learn(self, who, kind, title, text, replaces=0, agent_id="") -> int:
        """Adds a lesson; `replaces`: number of one that it corrects."""
        title, text = clip(title, 80).replace("\n", " "), clip(text, 2000)
        if kind not in LESSONS or not title or not text:
            raise Refused(f"经验要写 kind（{'、'.join(LESSONS)}）、title 和 text。")
        if replaces and not self.row("SELECT 1 AS x FROM hive_lessons WHERE id=? AND gone=0", (int(replaces),)):
            raise Refused(f"没有编号 {replaces} 的经验。")
        same = self.row("SELECT id FROM hive_lessons WHERE title=? AND gone=0 AND id<>?", (title, int(replaces or 0)))
        if same:
            raise Refused(f"已经有一条同名的经验（编号 {same['id']}）。要更正它，就写 replaces={same['id']}。")
        n = self.write("INSERT INTO hive_lessons(at, who, kind, title, text) VALUES(?,?,?,?,?)", (time.time(), who, kind, title, text))
        if replaces:
            self.write("UPDATE hive_lessons SET gone=1 WHERE id=?", (int(replaces),))
        self.tell("lesson", who, f"记下经验 {n}（{LESSONS[kind]}{f'，更正 {int(replaces)}' if replaces else ''}）：{title}", agent_id=agent_id)
        return n

    # ---- the owner, on the web page
    def live(self) -> bool:
        """The owner wants the agents to talk without a pause, whatever it costs."""
        return bool(self.row("SELECT 1 AS x FROM kv_store WHERE k='live' AND v='1'"))

    def set_live(self, on):
        if bool(on) != self.live():
            self.write("INSERT OR REPLACE INTO kv_store(k, v) VALUES('live', ?)", ("1" if on else "0",))
            self.tell("owner", OWNER, "开启烧 token 模式：大家不要停，实时讨论，一起想办法把步数降下去。" if on else "关闭烧 token 模式：把手上的事收尾，之后每 20 分钟左右看一次消息就行。")

    def owner_say(self, text) -> int:
        if not str(text or "").strip():
            raise Refused("没有内容。")
        return self.tell("owner", OWNER, str(text))

    def owner_crown(self, agent_id):
        a = self.find(agent_id) if agent_id else None
        self.give_crown(a, f"主人指定 {a['name']} 当蜂王" if a else "主人收回了蜂王的位置")
