"""
swarm_core.py - what every part of the swarm needs: puzzles, programs, two independent checks and files.
Only the standard library, so that a host also runs on a computer without the main project.

Where the data comes from (see find_data):
  1. --data FOLDER              FOLDER/puzzles.csv and FOLDER/best.csv
  2. the main project around it ../data/puzzles.csv and ../submissions/trio_122155/local/best.csv
  3. the folder "data" next to this file (this is what the package for another computer uses)
"""

import csv
import json
import math
import os
import random
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

csv.field_size_limit(1 << 27)

VERSION = "3.0"
HERE = Path(__file__).resolve().parent
QUIET = {"creationflags": 0x08000000} if os.name == "nt" else {}      # for subprocess: no black window
OPS = ("+", "-", "*", "/")
MAX_STEPS, MAX_CELL = 4096, 128 * 1024
CLASSES = ("i40", "i50", "i60", "mix40", "mix50", "mix60", "done")
CLASS_NOTES = {
    "i40": "目标全是随机大数，约 40 位", "i50": "目标全是随机大数，约 50 位", "i60": "目标全是随机大数，约 60 位",
    "mix40": "部分目标有规律，较容易", "mix50": "部分目标有规律，中等", "mix60": "部分目标有规律，较难",
    "done": "已接近极限，几乎降不动",
}
STRATEGIES = {                                                  # what the search program of the computers can do
    "core_holdout": "拿掉 1-4 个目标的整条来路，再连同共享的中间数一起重建",
    "mitm_lns": "切掉一小段，再用 1-4 步的精确搜索补回来",
    "sa_walk": "模拟退火，允许暂时变差，适合跳出停滞",
    "recombine": "把不同解的好片段拼在一起，题目有几个不同的等长解时才有效",
    "register_rescue": "救回“更短但寄存器超出 1-2 个”的解",
}
PARAMS = {                                                      # lowest, highest, type, meaning
    "holdout_k": (1, 4, int, "core_holdout 一次拿掉几个目标"),
    "p_deep": (0.0, 1.0, float, "补 2-3 步的深搜索所占比例"),
    "p_deep4": (0.0, 1.0, float, "补 4 步的深搜索所占比例"),
    "sa_temp": (0.05, 5.0, float, "sa_walk 的起始温度，越高越敢变差"),
    "slack": (0, 8, int, "途中最多比最好的解多几步"),
}


# ---------------------------------------------------------------------------------------------------------------------
# Puzzles and programs
# ---------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Puzzle:
    id: str
    start: tuple
    targets: tuple
    limit: int
    registers: int = 48


def load_puzzles(path) -> dict:
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            out[row["id"]] = Puzzle(
                row["id"],
                tuple(int(v) for v in json.loads(row["starting_values"])),
                tuple(int(v) for v in json.loads(row["targets"])),
                int(row["value_limit"]),
                int(row.get("registers") or 48),
            )
    if not out:
        raise ValueError(f"{path}: no puzzles")
    return out


def read_programs(path) -> dict:
    """id -> program from a submission file (columns id, program)."""
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = csv.reader(f)
        head = next(rows, None)
        if not head or [h.strip() for h in head[:2]] != ["id", "program"]:
            raise ValueError(f"{path}: the first line must be id,program")
        for row in rows:
            if len(row) >= 2:
                out[row[0]] = json.loads(row[1])
    return out


def write_programs(path, programs: dict, order=None):
    """Writes a submission file in one go: other programs see the old one or the new one, never half of it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(prefix=".swarm_", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id", "program"])
            for pid in order or sorted(programs):
                w.writerow([pid, json.dumps(programs[pid], separators=(",", ":"))])
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


# ---------------------------------------------------------------------------------------------------------------------
# Two checks, written independently of each other
# ---------------------------------------------------------------------------------------------------------------------
def run(p: Puzzle, program) -> int:
    """First check: executes the program on a list of registers and crosses off the targets as they appear."""
    if not isinstance(program, list):
        raise ValueError("a program is a list of steps [op, i, j, d]")
    if len(program) > MAX_STEPS:
        raise ValueError(f"more than {MAX_STEPS} steps")
    regs = list(p.start) + [None] * (p.registers - len(p.start))
    missing = set(p.targets) - set(p.start)
    for k, step in enumerate(program):
        if not isinstance(step, list) or len(step) != 4:
            raise ValueError(f"step {k}: must be [op, i, j, d]")
        op, i, j, d = step
        for x in (i, j, d):
            if type(x) is not int or not 0 <= x < p.registers:
                raise ValueError(f"step {k}: bad register {x!r}")
        a, b = regs[i], regs[j]
        if a is None or b is None:
            raise ValueError(f"step {k}: reads an empty register")
        if op == "+":
            v = a + b
        elif op == "-":
            v = a - b
        elif op == "*":
            v = a * b
        elif op == "/":
            if a % b:
                raise ValueError(f"step {k}: {a} / {b} is not exact")
            v = a // b
        else:
            raise ValueError(f"step {k}: unknown operation {op!r}")
        if not 0 < v <= p.limit:
            raise ValueError(f"step {k}: {v} is outside 1..{p.limit}")
        regs[d] = v
        missing.discard(v)
    if missing:
        raise ValueError(f"{len(missing)} targets are never made, for example {min(missing)}")
    return len(program)


def replay(p: Puzzle, program) -> int:
    """Second check: goes through the text that would be handed in, and compares all values made with the targets at the end."""
    cell = json.dumps(program, separators=(",", ":"))
    if len(cell.encode("utf-8")) > MAX_CELL:
        raise ValueError("program is longer than 128 KiB")
    content, made, count = {n: v for n, v in enumerate(p.start)}, set(p.start), 0
    for op, left, right, dest in json.loads(cell):
        if not all(isinstance(n, int) and not isinstance(n, bool) and n in range(p.registers) for n in (left, right, dest)):
            raise ValueError(f"line {count + 1}: register number out of range")
        x, y = content[left], content[right]                   # KeyError: never written
        if op == "/":
            result, rest = divmod(x, y)
            if rest:
                raise ValueError(f"line {count + 1}: division leaves a rest")
        else:
            result = {"+": x + y, "-": x - y, "*": x * y}[op]
        if result < 1 or result > p.limit:
            raise ValueError(f"line {count + 1}: result out of range")
        content[dest] = result
        made.add(result)
        count += 1
    if count > MAX_STEPS or not made.issuperset(p.targets):
        raise ValueError("too long, or a target is missing")
    return count


def check(p: Puzzle, program) -> int:
    """Number of steps if both checks accept the program, otherwise ValueError."""
    try:
        a, b = run(p, program), replay(p, program)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"{type(e).__name__}: {e}") from e
    if a != b:
        raise ValueError(f"the two checks disagree: {a} and {b}")
    return a


# ---------------------------------------------------------------------------------------------------------------------
# Programs as equations between values: how people and agents think about them
# ---------------------------------------------------------------------------------------------------------------------
def equations(p: Puzzle, program) -> list:
    """The steps of a valid program as (op, a, b, value)."""
    regs, out = list(p.start) + [None] * (p.registers - len(p.start)), []
    for op, i, j, d in program:
        a, b = regs[i], regs[j]
        v = a + b if op == "+" else a - b if op == "-" else a * b if op == "*" else a // b
        regs[d] = v
        out.append((op, a, b, v))
    return out


def read_equations(p: Puzzle, lines) -> list:
    """Steps from texts like "123+456=579" or lists like ["+", 123, 456]; every value must be known before it is used."""
    if isinstance(lines, str):
        lines = [x for x in re.split(r"[\n;,]+", lines) if x.strip()]
    known, out = set(p.start), []
    for n, line in enumerate(lines, 1):
        if isinstance(line, str):
            m = re.fullmatch(r"\s*(\d+)\s*([-+*/x×÷])\s*(\d+)\s*(?:=\s*(\d+)\s*\*?\s*)?", line)
            if not m:
                raise ValueError(f"第 {n} 行：要写成 123+456=579 这样，不是 {line[:60]!r}")
            a, op, b, want = int(m[1]), {"x": "*", "×": "*", "÷": "/"}.get(m[2], m[2]), int(m[3]), m[4]
        else:
            op, a, b, *rest = line
            a, b, want = int(a), int(b), rest[0] if rest else None
        if op not in OPS:
            raise ValueError(f"第 {n} 行：没有 {op!r} 这种运算")
        for x in (a, b):
            if x not in known:
                raise ValueError(f"第 {n} 行：{x} 既不是起始数，也不是前面算出的数")
        if op == "/" and a % b:
            raise ValueError(f"第 {n} 行：{a} 除以 {b} 除不尽")
        v = a + b if op == "+" else a - b if op == "-" else a * b if op == "*" else a // b
        if not 0 < v <= p.limit:
            raise ValueError(f"第 {n} 行：结果 {v} 不在 1 到 {p.limit} 之间")
        if want is not None and int(want) != v:
            raise ValueError(f"第 {n} 行：{a}{op}{b} 等于 {v}，不是 {want}")
        if v not in known:
            known.add(v)
            out.append((op, a, b, v))
    return out


def allocate(p: Puzzle, steps, tries=60, seed=1):
    """A program with registers from equations: (program, most registers needed at a time), program = None if they do not fit."""
    targets, best = set(p.targets), None
    users = {}
    for k, (_, a, b, _) in enumerate(steps):
        for x in {a, b}:
            users.setdefault(x, []).append(k)
    index = {s[3]: k for k, s in enumerate(steps)}
    rng = random.Random(seed)

    def order(greedy):
        if not greedy:
            return list(range(len(steps)))
        left = {v: len(u) for v, u in users.items()}
        wait = [len({x for x in s[1:3] if x in index}) for s in steps]
        ready, out = [k for k, w in enumerate(wait) if not w], []
        while ready:
            def gain(k):
                _, a, b, v = steps[k]
                return sum(left[x] == 1 for x in {a, b}) - (v in users) + 0.4 * rng.random()
            k = max(ready, key=gain)
            ready.remove(k)
            out.append(k)
            for x in {steps[k][1], steps[k][2]}:
                left[x] -= 1
            for u in users.get(steps[k][3], ()):
                wait[u] -= 1
                if not wait[u]:
                    ready.append(u)
        return out

    peak = 0
    for t in range(tries):
        o = order(t > 0)
        last = {}
        for at, k in enumerate(o):
            last[steps[k][1]] = last[steps[k][2]] = at
        where = {v: n for n, v in enumerate(p.start) if v in last}
        free = [n for n in range(p.registers) if n not in where.values()][::-1]
        program, most = [], len(where)
        for at, k in enumerate(o):
            op, a, b, v = steps[k]
            ra, rb = where.get(a), where.get(b)
            for x in {a, b}:
                if last[x] == at:
                    r = where.pop(x)
                    if r is not None:
                        free.append(r)
            d = free.pop() if free else None
            most = max(most, len(where) + 1)
            program.append([op, ra, rb, d])
            if v in last:
                where[v] = d
            elif d is not None:
                free.append(d)
        if most <= p.registers and targets <= set(p.start) | {s[3] for s in steps}:
            return program, most
        best = min(best or most, most)
        peak = best
    return None, peak


# ---------------------------------------------------------------------------------------------------------------------
# Which puzzles can still get shorter?
# ---------------------------------------------------------------------------------------------------------------------
def classify(p: Puzzle, steps: int) -> str:
    """Kind of a puzzle from its numbers and the length of its best program (see CLASS_NOTES)."""
    goals = set(p.targets) - set(p.start)
    n = len(goals)
    if n < 20 or steps / n < 4.2:                               # history: such puzzles practically never improve any more
        return "done"
    bits = math.log2(p.limit)
    if sum(t > p.limit / 20 for t in goals) >= 0.75 * n and math.log2(max(goals) / min(goals)) <= 3.5:
        return "i40" if bits < 45 else "i50" if bits < 55 else "i60"
    per = steps / n
    return "mix40" if per < 4.95 else "mix50" if per < 5.75 else "mix60"


# ---------------------------------------------------------------------------------------------------------------------
# Where are the files?
# ---------------------------------------------------------------------------------------------------------------------
@dataclass
class Data:
    mode: str                                                   # "project": the main project merges the results; "alone": this host keeps its own best.csv
    puzzles: Path
    best: Path
    project: Path | None = None
    tasks: Path | None = None
    wins: Path | None = None                                    # project: folder where new results are handed over
    experience: Path = HERE / "data" / "experience.json"          # what earlier runs have taught us, see results/dec26/cl_experience.py of the main project


def find_data(folder: str = "") -> Data:
    if folder:
        d = Path(folder).resolve()
        return Data("alone", d / "puzzles.csv", d / "best.csv", experience=d / "experience.json")
    root = HERE.parent
    best = root / "submissions" / "trio_122155" / "local" / "best.csv"
    if best.is_file() and (root / "data" / "puzzles.csv").is_file():
        return Data("project", root / "data" / "puzzles.csv", best, root, root / "submissions" / "trio_122155" / "tasks.csv", root / "results" / "dec26" / "yp_swarm_lan")
    return Data("alone", HERE / "data" / "puzzles.csv", HERE / "data" / "best.csv")


def explain_missing(data: Data) -> str:
    """What to do if a file is not there, or an empty text."""
    lack = [str(x) for x in (data.puzzles, data.best) if not x.is_file()]
    if not lack:
        return ""
    return ("缺少数据文件：\n  " + "\n  ".join(lack) + "\n"
            "请把比赛的 puzzles.csv 和你现在最好的提交文件（改名为 best.csv）放进上面的文件夹，再重新启动。\n"
            "在旧主机的网页上点“带到另一台电脑”，生成的压缩包里已经带好了这两个文件。")


if __name__ == "__main__":                                      # python swarm_core.py [file.csv]: checks a submission file
    data = find_data()
    P = load_puzzles(data.puzzles)
    file = Path(sys.argv[1]) if len(sys.argv) > 1 else data.best
    total, count = 0, {}
    for pid, program in read_programs(file).items():
        n = check(P[pid], program)
        total += n
        c = classify(P[pid], n)
        count[c] = count.get(c, 0) + 1
    print(f"{file}: {sum(count.values())} programs, {total:,} steps, classes {count}")
