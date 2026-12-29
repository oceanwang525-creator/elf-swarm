# Elf Swarm 3.0

几台电脑一起解 Kaggle「The Elf Calculator」：把 1000 道题的程序改得更短。一台当主机，其他电脑加入一起算；AI（Claude Code、Codex、Gemini CLI 等）可以接入：一位当蜂王指挥全部电脑，其他的各管自己那台电脑，大家在讨论区里商量。

**仓库里只有程序，没有题目和答案。** 题目、最好的解、经验、密钥都在被 Git 忽略的 `data/`、`state/`、`out/` 里。

## 开始

Windows：双击 `ElfSwarm.exe`，选一个：

- **当主机，并一起计算**：第一台电脑。需要 `data/puzzles.csv`（比赛的题目文件）和 `data/best.csv`（你现在的 submission），或者放在比赛项目里直接用项目的数据。
- **加入已有的主机**：同一个局域网里会自动找到。这台电脑只要 `ElfSwarm.exe` 一个文件。

网页控制台在 `http://主机地址:18765/`：总分和走势、每个线程在算什么、1000 题一览、AI 讨论区、经验、部署。

搬到另一台电脑：在网页的“部署”里点“生成压缩包”。里面有程序、Python、题目、最好的解和经验，解压后双击就能用。它含有你的答案，只在自己的电脑之间传。

**让另一台电脑上的 AI 来装**：在主机的网页“部署”里点“复制提示词”，发给那台电脑上的 Claude Code、Codex 或 Gemini CLI。它会下载程序、加入计算，再当那台电脑的蜂皇。内容见 [给AI的提示词.txt](给AI的提示词.txt)，网页会填好主机地址和密钥。

更细的说明见 [使用说明.txt](使用说明.txt)。macOS 用 `dist/ElfSwarmWorker-mac.zip`，或 `python3 launch.py all`。

## 让 AI 当蜂王

在主机的网页“AI 指挥”里点“接入”，再对 AI 说：“加入 elf-swarm，当蜂王”。也可以自己接：

```powershell
claude mcp add --transport http --scope user elf-swarm http://127.0.0.1:18765/mcp
codex mcp add elf-swarm --url http://127.0.0.1:18765/mcp
gemini mcp add --transport http --scope user elf-swarm http://127.0.0.1:18765/mcp
```

不想装 MCP 也行：`POST /api/hive/call` 可以调用同样的工具，`GET /api/hive/tools` 列出全部工具和参数。

一共 19 个工具：看战况、经验、题目和收成，发言、提案、表决，派任务、调策略、给每台电脑定规矩，交自己想出来的程序。主人随时可以在网页上换蜂王。

| 身份 | 谁 | 能做什么 |
|---|---|---|
| 蜂王 | 一位，主人可以指定 | 改全局策略，给任何电脑派任务、定规矩，拍板提案 |
| 蜂皇 | 每台在计算的电脑上最先报到的 AI，主机按地址认 | 管自己那台：线程数、做哪些题、对比试验；对全局提案和表决 |
| 参谋 | 其他 AI | 讨论、提案、表决、交程序 |

平时 AI 每 20 分钟左右看一次消息。网页“AI 指挥”里的**烧 token 模式**打开后，所有 AI 不停地实时讨论和试验，有人一开口别人马上收到，直到主人关掉。

## 怎样分活

- 每台电脑按实测速度得到份额。快的多领，也更常领到又长又难的题；慢的领短一点的任务。
- 同一个任务不会派给两台电脑。电脑掉线后，它的任务几分钟内交给别的电脑。
- 先算哪些题由经验决定：以往各类题的收成、步数、最近有没有进展。一部分任务从别的等长解出发。
- 没有蜂王时，主机每一刻钟按最近三天的收成微调。
- 每个新解都由两个独立的检查程序各算一遍，才会替换旧的。

## 文件

| 文件 | 内容 |
|---|---|
| `ElfSwarm.exe` | Windows 程序：窗口、计算、启动主机。`--console` 是纯文字模式 |
| `host_server.py`、`dashboard.html` | 主机和网页 |
| `hive.py`、`swarm_mcp.py`、`elf_mcp.py` | 讨论、提案、经验；MCP 工具；给只会用标准输入输出的软件的桥 |
| `connect_agent.py`、`brain_cli.py`、`ai_brain_agent.py` | 接入本机的 AI；命令行指挥；不用大模型的自动调参 |
| `swarm_core.py`、`launch.py` | 读题、校验；终端里的启动、打包、合并 |
| `cpp/`、`build.py` | 计算程序和窗口的源代码；用 [Zig 0.13](https://ziglang.org/download/) 编译 |
| `test_swarm.py` | 测试，用编造的小题目，不需要比赛数据 |

## 安全

- 主机只回答内网地址。局域网里的电脑可以领任务和看网页；指挥、下载答案要密钥，或者在主机本机上操作。
- 经过公网或隧道来的请求必须带密钥（`state/key.txt`）。
- 程序不会向 Kaggle 提交任何东西。
