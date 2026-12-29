"""
connect_agent.py - connects the AI agents of this computer with the swarm: Claude Code, Codex, Gemini CLI.

It registers elf_mcp.py as an MCP server named "elf-swarm" with the agent's own command. The web page of the host does the same
with a click; here it asks before each change.
    python -X utf8 connect_agent.py [--yes] [--remove]
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from elf_mcp import answers, search  # noqa: E402
from swarm_core import QUIET  # noqa: E402


def newest(*patterns):
    found = [f for p in patterns for f in glob.glob(os.path.expandvars(os.path.expanduser(p)))]
    return max(found, key=os.path.getmtime) if found else None


def programs() -> dict:
    """Agents on this computer: name -> program. The desktop apps bring their own, which uses the same settings."""
    return {k: v for k, v in {
        "Claude Code": shutil.which("claude") or newest("~/.local/bin/claude.exe", "~/.local/bin/claude", r"%LOCALAPPDATA%\Claude-Data\*\claude-code\*\*\claude.exe", r"%LOCALAPPDATA%\Claude-Data\*\claude-code\*\claude.exe",
                                                        r"%APPDATA%\Claude\claude-code\*\claude.exe", r"%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\claude-code\*\claude.exe",
                                                        "~/Library/Application Support/Claude/claude-code/*/claude.app/Contents/MacOS/claude", "~/Library/Application Support/Claude/claude-code/*/claude"),
        "Codex": shutil.which("codex") or newest(r"%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe", "/Applications/Codex.app/Contents/Resources/codex"),
        "Gemini CLI": shutil.which("gemini"),
    }.items() if v}


def commands(name, program, bridge) -> list:
    """(command that takes an older entry away, command that enters the new one)"""
    return {
        "Claude Code": ([program, "mcp", "remove", "--scope", "user", "elf-swarm"], [program, "mcp", "add", "--transport", "stdio", "--scope", "user", "elf-swarm", "--", *bridge]),
        "Codex": ([program, "mcp", "remove", "elf-swarm"], [program, "mcp", "add", "elf-swarm", "--", *bridge]),
        "Gemini CLI": ([program, "mcp", "remove", "--scope", "user", "elf-swarm"], [program, "mcp", "add", "--scope", "user", "elf-swarm", *bridge]),
    }[name]


def run(command):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    try:
        r = subprocess.run(command, capture_output=True, text=True, encoding="utf8", errors="replace", timeout=90, env=env, cwd=Path.home(), stdin=subprocess.DEVNULL, shell=command[0].lower().endswith((".cmd", ".bat")), **QUIET)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def registered(name) -> bool:
    """Is the swarm entered in the user settings of this agent?"""
    home = lambda variable, folder: Path(os.environ.get(variable) or Path.home() / folder)
    try:
        if name == "Codex":
            return bool(re.search(r'^\s*\[mcp_servers\."?elf-swarm"?\]', (home("CODEX_HOME", ".codex") / "config.toml").read_text(encoding="utf8"), re.M))
        file = home("CLAUDE_CONFIG_DIR", ".") / ".claude.json" if name == "Claude Code" else Path.home() / ".gemini" / "settings.json"
        return "elf-swarm" in (json.loads(file.read_text(encoding="utf8")).get("mcpServers") or {})
    except (OSError, ValueError, AttributeError):
        return False


def python() -> str:
    """This Python; pythonw.exe has no stdin and stdout for the agent."""
    p = Path(sys.executable)
    return str(p.with_name("python.exe") if p.name.lower() == "pythonw.exe" and p.with_name("python.exe").is_file() else p)


BRIDGE = [python(), "-X", "utf8", str(HERE / "elf_mcp.py")]


def connect(name, bridge=None, remove=False) -> tuple:
    """Enters the swarm in the user settings of an agent, or takes it out: (worked, text)."""
    program = programs().get(name)
    if not program:
        return False, f"没有在这台电脑上找到 {name}"
    old, new = commands(name, program, bridge or BRIDGE)
    good, text = run(old)
    return (good, text) if remove else run(new)


def main(start_host=None):
    yes, remove = "--yes" in sys.argv, "--remove" in sys.argv
    ask = lambda q: yes or input(q + " [回车=是，n=不]：").strip().lower() not in ("n", "no", "不", "否")
    bridge = list(BRIDGE)
    if not remove:
        where = "127.0.0.1:18765" if answers("127.0.0.1:18765") else ""
        if not where:
            found = search()
            if found and ask(f"在局域网里找到了主机 {found}，要接入它吗？"):
                where = found
            elif start_host and ask("这台电脑上的主机还没有启动，现在启动吗？") and start_host():
                where = "127.0.0.1:18765"
            elif not yes:
                where = input("请输入主机的地址，例如 192.168.1.10（直接回车退出）：").strip()
                if not where:
                    return 1
        if where and not where.startswith("127."):
            print("主机在另一台电脑上，要它的密钥（主机上 elf-swarm 文件夹里的 state/key.txt）。")
            key = os.environ.get("ELF_SWARM_KEY", "") if yes else input("请粘贴密钥：").strip()
            bridge += ["--host", where, "--key", key]

    found, done = programs(), []
    for name, program in found.items():
        if remove:
            if ask(f"从 {name} 里去掉 elf-swarm 吗？"):
                print("  " + ("已去掉。" if connect(name, remove=True)[0] else "没有找到，或者没有去掉。"))
            continue
        print(f"\n找到 {name}：{program}")
        if not ask(f"把蜂群接入 {name} 吗？（会在它的用户设置里添加一个叫 elf-swarm 的 MCP 服务）"):
            continue
        good, text = connect(name, bridge)
        print("  已接好。" if good else f"  没有成功：{text[-600:]}")
        if good:
            done.append(name)
    if remove:
        return 0

    entry = {"mcpServers": {"elf-swarm": {"command": bridge[0], "args": bridge[1:]}}}
    if not found:
        print("\n没有在这台电脑上找到 Claude Code、Codex 或 Gemini CLI。")
    print("\n其他支持 MCP 的软件（Cursor、Cline、Windsurf 等），在它的 MCP 设置里加上：\n" + json.dumps(entry, ensure_ascii=False, indent=2))
    if done:
        print(f"""
接好了：{'、'.join(done)}。接下来：
  1. 重新打开这个软件，或者新开一个会话（旧会话看不到刚加的工具）。
  2. 对它说：  加入 elf-swarm，当蜂王，把总步数降下去
  3. 有第二个 AI 时，对它说：  加入 elf-swarm，当参谋，和蜂王一起商量
它第一次使用时软件会问你是否允许，选允许（可以选总是允许）。讨论和命令都显示在网页 http://127.0.0.1:18765/ 上，你也可以在那里说话。""")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit(1)
