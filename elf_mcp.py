"""
elf_mcp.py - connects an AI agent with the swarm over stdin and stdout, for agents that start their MCP servers as programs.
(Agents that can open an address do not need it: http://<HOST>:18765/mcp is the same.)

    python -X utf8 elf_mcp.py [--host 192.168.1.10[:18765]] [--key KEY]

Without --host: the variable ELF_SWARM_HOST, then a host on this computer, then a search in the local network.
The key (state/key.txt of the host) is only needed for a host on another computer: --key or the variable ELF_SWARM_KEY.
"""

import argparse
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
import uuid

from swarm_mcp import Protocol

DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))                         # the host is near: never through a proxy


def answers(host) -> bool:
    try:
        with DIRECT.open(f"http://{host}/api/status", timeout=3) as r:
            return "current_score" in json.load(r)
    except urllib.error.HTTPError as e:
        return e.code in (401, 403)                              # it is there and wants the key
    except (OSError, ValueError):
        return False


def search(port=18766) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(1.5)
        try:
            for to in ("255.255.255.255", "127.0.0.1"):
                s.sendto(b"ELF_SWARM_DISCOVER", (to, port))
            d = json.loads(s.recvfrom(1024)[0])
            return f"{d['host']}:{int(d['port'])}"
        except (OSError, ValueError, KeyError):
            return ""


class Bridge:
    def __init__(self, host="", key=""):
        self.given, self.key, self.host, self.session = host, key, "", f"b_{uuid.uuid4().hex}"

    def find(self) -> str:
        if not self.host:
            if self.given:
                self.host = self.given if ":" in self.given else f"{self.given}:18765"
            else:
                self.host = "127.0.0.1:18765" if answers("127.0.0.1:18765") else search()
        return self.host

    def post(self, path, body, timeout):
        q = urllib.request.Request(f"http://{self.host}{path}", json.dumps(body).encode(), {"Content-Type": "application/json", **({"X-Elf-Key": self.key} if self.key else {})})
        with DIRECT.open(q, timeout=timeout) as r:
            return json.load(r)

    def call(self, name, args, ctx):
        if not self.find():
            return "找不到蜂群的主机。请让主人先打开 ElfSwarm.exe，选“当主机”；主机在别的电脑上时，给 elf_mcp.py 加上 --host 地址 和 --key 密钥。启动后直接再试一次就行。", True
        try:
            r = self.post("/api/hive/call", {"tool": name, "args": args, "session": self.session, "client": ctx.get("client", "")}, 90)
            return r.get("text") or r.get("error") or "", not r.get("ok")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return f"主机 {self.host} 要密钥：在主机的 state/key.txt 里，用 --key 或环境变量 ELF_SWARM_KEY 传给 elf_mcp.py。", True
            return f"主机 {self.host} 回答了错误 {e.code}。", True
        except (OSError, ValueError) as e:
            host, self.host = self.host, ""                      # look again next time
            return f"连不上主机 {host}（{e}）。请让主人检查主机是不是在运行，然后再试一次。", True

    def leave(self):
        try:
            if self.host:
                self.post("/api/hive/leave", {"session": self.session}, 3)
        except (OSError, ValueError):
            pass


def main():
    ap = argparse.ArgumentParser(description="Elf Swarm for AI agents, over stdin and stdout")
    ap.add_argument("--host", default=os.environ.get("ELF_SWARM_HOST", ""))
    ap.add_argument("--key", default=os.environ.get("ELF_SWARM_KEY", ""))
    a = ap.parse_args()
    bridge, out, busy = Bridge(a.host, a.key), threading.Lock(), []
    protocol = Protocol(bridge.call)

    def write(answer):
        with out:
            sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode("utf8") + b"\n")
            sys.stdout.buffer.flush()

    def work(msg):
        try:
            _, answer, _ = protocol.handle(msg, {"session": bridge.session})
        except Exception as e:
            print(f"elf_mcp: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            answer = {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}
        if answer is not None:
            write(answer)

    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            msg = json.loads(raw.decode("utf-8-sig"))
        except ValueError as e:
            write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"bad json: {e}"}})
            continue
        if isinstance(msg, dict) and msg.get("method") == "tools/call":                       # may wait for news: the others go on meanwhile
            t = threading.Thread(target=work, args=(msg,), daemon=True)
            busy = [x for x in busy if x.is_alive()] + [t]
            t.start()
        else:
            work(msg)
    for t in busy:                                               # the agent has closed the connection: hand over what is nearly ready
        t.join(1)
    bridge.leave()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        pass
