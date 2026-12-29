"""
launch.py - the parts of the swarm from a terminal, and the package for another computer. On Windows ElfSwarm.exe does it all with a window.

    python -X utf8 launch.py all             host + this computer computes + web page
    python -X utf8 launch.py host            only the host, in this window
    python -X utf8 launch.py worker          this computer computes for a host (asks for its address)
    python -X utf8 launch.py connect         connects the AI agents of this computer (see connect_agent.py)
    python -X utf8 launch.py pack            package for another computer, with puzzles, best programs and experience
    python -X utf8 launch.py merge FILE...   takes over the better programs of another computer
    python -X utf8 launch.py share FOLDER    folder in which several hosts swap their programs ("" for none)
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import swarm_core as core  # noqa: E402

PORT, STATE, WINDOWS = 18765, HERE / "state", os.name == "nt"
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ON_TOP = ("ElfSwarm.exe", "使用说明.txt", "AGENTS.md", "CLAUDE.md", ".mcp.json", ".codex/config.toml", ".gemini/settings.json")       # in a package these lie above the folder "app" with everything else


def ask_host(path, body=None, timeout=5):
    """Answer of the host on this computer, or None if it is not running."""
    try:
        with DIRECT.open(urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", body), timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")
    except (OSError, ValueError):
        return None


def on_top(name) -> Path:
    """A file that lies in this folder, or above it if this is an unpacked package."""
    return next((d / name for d in (HERE, HERE.parent) if (d / name).is_file()), HERE / name)


# ---------------------------------------------------------------------------------------------------------------------
# Starting
# ---------------------------------------------------------------------------------------------------------------------
def start_host() -> bool:
    if ask_host("/api/ping"):
        return True
    lack = core.explain_missing(core.find_data())
    if lack:
        print(lack)
        return False
    STATE.mkdir(exist_ok=True)
    print("正在启动主机……", flush=True)
    with (STATE / "host.log").open("wb") as log:
        subprocess.Popen([sys.executable, "-X", "utf8", str(HERE / "host_server.py")], cwd=HERE, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True, **core.QUIET)
    for _ in range(180):
        time.sleep(0.5)
        if ask_host("/api/ping"):
            print(f"主机已启动，当前总分 {ask_host('/api/status', timeout=30)['current_score']:,} 步。它在后台运行，记录在 state/host.log。")
            return True
    print("主机没有启动成功：\n" + (STATE / "host.log").read_text(encoding="utf8", errors="replace")[-1500:])
    return False


def worker_program():
    if WINDOWS:
        return on_top("ElfSwarm.exe")
    if sys.platform == "darwin":
        name = "ElfSwarmWorker-mac-arm64" if os.uname().machine == "arm64" else "ElfSwarmWorker-mac-x64"
        file = HERE / "dist" / name
        if not file.is_file():
            with zipfile.ZipFile(HERE / "dist" / "ElfSwarmWorker-mac.zip") as z:
                file.write_bytes(z.read(f"ElfSwarmWorker-mac/{name}"))
        file.chmod(0o755)
        return file
    return None


def work(*more):
    """Computes in this terminal until Ctrl+C."""
    program = worker_program()
    if not program or not program.is_file():
        print("没有给这种系统编译好的计算程序。源代码在 cpp 文件夹里，用 build.py 编译。")
        return 1
    return subprocess.call([str(program), *(["--console"] if WINDOWS else []), *more], cwd=program.parent)


def start_all():
    if WINDOWS and on_top("ElfSwarm.exe").is_file():
        subprocess.Popen([str(on_top("ElfSwarm.exe")), "--serve"], cwd=on_top("ElfSwarm.exe").parent)
        return 0
    if not start_host():
        return 1
    if not os.environ.get("ELF_SWARM_QUIET"):                    # set by tests
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
    print("网页控制台：http://127.0.0.1:18765/    这台电脑现在开始计算，按 Ctrl+C 停止（主机会继续在后台运行）。")
    return work("--host", "127.0.0.1", "--port", str(PORT))


# ---------------------------------------------------------------------------------------------------------------------
# The package for another computer
# ---------------------------------------------------------------------------------------------------------------------
def make_package(data, programs, experience=None):
    """A private package: program, puzzles, best programs, what has been learned, and Python if this is Windows. Returns the file and the total score."""
    puzzles = core.load_puzzles(data.puzzles)
    score = sum(core.check(puzzles[k], v) for k, v in programs.items())
    if len(programs) != len(puzzles):
        raise ValueError(f"only {len(programs)} of {len(puzzles)} puzzles have a program")
    out = HERE / "out"
    out.mkdir(exist_ok=True)
    target, best = out / f"ElfSwarm_{score}.zip", out / f"best_{os.getpid()}.csv"
    core.write_programs(best, programs)
    inside = {}                                                  # name in the package: file
    for name in ON_TOP:
        if on_top(name).is_file():
            inside[name] = on_top(name)
    skip = {".git", "state", "data", "out", "__pycache__", "python", ".codex", ".gemini"}
    for f in sorted(HERE.rglob("*")):
        r = f.relative_to(HERE)
        if f.is_file() and not skip & set(r.parts[:-1]) and r.as_posix() not in ON_TOP and f.suffix not in (".pyc", ".pdb", ".lib", ".log", ".sqlite", ".tmp") and not f.name.startswith(("elf_worker.ini", "elf_worker_unsent", "ElfSwarm.new")):
            inside[f"app/{r.as_posix()}"] = f
    inside |= {"app/data/puzzles.csv": data.puzzles, "app/data/best.csv": best}
    if WINDOWS:
        inside |= {f"app/python/{name}": f for f, name in python_files()}
    if experience is None and data.experience.is_file():
        inside["app/data/experience.json"] = data.experience
    part = target.with_suffix(".tmp")
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
            for name, f in inside.items():
                z.write(f, f"ElfSwarm/{name}")
            if experience is not None:
                z.writestr("ElfSwarm/app/data/experience.json", json.dumps(experience, ensure_ascii=False, separators=(",", ":")))
        os.replace(part, target)
    finally:
        best.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
    return target, score


def python_files():
    """The parts of this Python that the host needs, so that the other computer needs no installation."""
    root = Path(sys.base_prefix)
    for f in root.iterdir():
        if f.is_file() and (f.name.lower() in ("python.exe", "license.txt") or f.suffix.lower() == ".dll"):
            yield f, f.name
    for f in (root / "DLLs").iterdir():
        if f.suffix.lower() in (".pyd", ".dll") and not f.name.lower().startswith(("_test", "_ctypes_test", "tcl", "tk", "_tkinter")):
            yield f, f"DLLs/{f.name}"
    skip = {"site-packages", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "pydoc_data", "__pycache__", "venv"}
    for f in (root / "Lib").rglob("*"):
        r = f.relative_to(root / "Lib")
        if f.is_file() and f.suffix != ".pyc" and not skip & set(r.parts[:-1]):
            yield f, f"Lib/{r.as_posix()}"


def pack():
    print("正在打包，大约 10 秒……", flush=True)
    r = ask_host("/api/own/package", b"{}", timeout=300)         # the host knows the newest programs
    if r and r.get("ok"):
        file, score = Path(r["file"]), r["score"]
    else:
        data = core.find_data()
        lack = core.explain_missing(data)
        if lack:
            print(lack)
            return 1
        file, score = make_package(data, core.read_programs(data.best))
    print(f"打包完成，总分 {score:,} 步：{file}（{file.stat().st_size / 1e6:.0f} MB）\n把它拷到另一台电脑，解压，双击 ElfSwarm.exe 就行，不用装别的东西。\n里面有你的比赛答案，只在自己的电脑之间传，不要公开。")
    return 0


# ---------------------------------------------------------------------------------------------------------------------
# Programs of other computers
# ---------------------------------------------------------------------------------------------------------------------
def merge(files):
    if not files:
        print("写上另一台电脑的解文件，例如：python launch.py merge best_123456.csv。也可以在网页的“部署”里合并。")
        return 1
    if not start_host():
        return 1
    bad = 0
    for name in files:
        try:
            r = ask_host("/api/hive/merge", Path(name).read_bytes(), timeout=300)
        except OSError as e:
            r = {"error": f"打不开（{e.strerror}）"}
        if r and r.get("ok"):
            print(f"{name}：{r['better']} 题更短，省 {r['steps']} 步" + (f"，{r['refused']} 个没有通过校验" if r["refused"] else "") + f"。总分 {r['score']:,}")
        else:
            bad = 1
            print(f"{name}：没有合并，{(r or {}).get('error', '主机没有回答')}")
    return bad


def share(folder):
    if folder is None:
        note = STATE / "share.txt"
        print("现在的共享文件夹：" + ((note.read_text(encoding="utf-8-sig").strip() if note.is_file() else "") or "没有") + "\n改动它：python launch.py share 文件夹    不用了：python launch.py share \"\"")
        return 0
    if not start_host():
        return 1
    r = ask_host("/api/own/share", json.dumps({"folder": folder}).encode("utf8")) or {}
    print((f"已设成 {r['share']}，半分钟内开始交换。" if r["share"] else "已关闭。") if r.get("ok") else r.get("error", "主机没有回答"))
    return 0 if r.get("ok") else 1


def main():
    what, more = (sys.argv[1] if len(sys.argv) > 1 else "all"), sys.argv[2:]
    if what == "all":
        return start_all()
    if what == "host":
        return subprocess.call([sys.executable, "-X", "utf8", str(HERE / "host_server.py"), *more], cwd=HERE)
    if what == "worker":
        return work(*more)
    if what == "connect":
        import connect_agent
        return connect_agent.main(start_host)
    if what == "pack":
        return pack()
    if what == "merge":
        return merge(more)
    if what == "share":
        return share(more[0] if more else None)
    print(re.sub(r"^\n|\n$", "", __doc__))
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(1)
