# 🎄 Elf Swarm (v2.0) — 局域网零重复分布式计算集群 + 原生 C++20 求解器 + AI 大脑

[![Release v2.0](https://img.shields.io/badge/Release-v2.0-brightgreen)](https://github.com/oceanwang525-creator/elf-swarm/releases/tag/v2.0)
[![Windows x64](https://img.shields.io/badge/Windows-x64%20Zero--Dep-blue)](https://github.com/oceanwang525-creator/elf-swarm/releases/download/v2.0/ElfSwarmWorker.exe)
[![macOS Universal](https://img.shields.io/badge/macOS-Apple%20Silicon%20%2B%20Intel-black)](https://github.com/oceanwang525-creator/elf-swarm/releases/download/v2.0/ElfSwarmWorker-mac.zip)

**零依赖、免安装**的原生 C++20 局域网分布式计算客户端（支持 **Windows x64** 与 **macOS Apple Silicon M1–M4 / Intel**），配合 SQLite WAL 严格防重复 Host 主机与 AI 大脑控制面，让局域网内多台电脑无缝协同计算、绝不重复跑同一种子。

---

## ⬇️ 一键下载计算节点（在其他电脑上打开即用）

| 操作系统 | 下载链接（直接点击下载） | 体积 | 依赖要求 |
| :--- | :--- | :---: | :--- |
| **Windows (64位)** | 👉 [**ElfSwarmWorker.exe**](https://github.com/oceanwang525-creator/elf-swarm/releases/download/v2.0/ElfSwarmWorker.exe) | ~750 KB | **零依赖**，双击即运行（无需 Python / DLL） |
| **macOS (M1–M4 & Intel)** | 👉 [**ElfSwarmWorker-mac.zip**](https://github.com/oceanwang525-creator/elf-swarm/releases/download/v2.0/ElfSwarmWorker-mac.zip) | ~1.6 MB | **零依赖**，解压双击 `启动Elf计算节点.command` |

> 也可以在 [Releases v2.0 页面](https://github.com/oceanwang525-creator/elf-swarm/releases/tag/v2.0) 或仓库 `dist/` 目录下载；若已在同一局域网，也可直接在浏览器打开主机地址 `http://<主机IP>:18765/` 一键下载。

---

## 🚀 三步快速接入局域网计算

### 1. Windows 客户端使用
1. 下载 [`ElfSwarmWorker.exe`](https://github.com/oceanwang525-creator/elf-swarm/releases/download/v2.0/ElfSwarmWorker.exe) 并双击运行；
2. 程序会自动通过 **UDP 局域网广播（端口 `18766`）** 发现主机 IP：
   - 若自动发现成功，直接按 **回车** 即可连接；
   - 或手动输入主机局域网 IP（例如 `192.168.1.186`，自动记忆到 `elf_worker.ini`）；
3. 确认并发线程数（默认自动推荐 `CPU核数 - 2`），立即全核无重复开算！

支持命令行无人值守启动：
```bat
ElfSwarmWorker.exe --host 192.168.1.186 --port 18765 --threads 16 --name Node-Win
```

### 2. macOS 客户端使用（Apple Silicon M1–M4 / Intel 原生支持）
1. 下载 [`ElfSwarmWorker-mac.zip`](https://github.com/oceanwang525-creator/elf-swarm/releases/download/v2.0/ElfSwarmWorker-mac.zip) 并解压；
2. 双击 **`启动Elf计算节点.command`**（会自动识别 `arm64` / `x86_64` 并启动对应的原生 Mach-O 二进制）；
   - 若 macOS 首次提示「无法验证开发者」，请**右键点击** `启动Elf计算节点.command` → 选择 **「打开」** → 点击 **「打开」**；
   - 或在「终端」中进入解压目录执行：
     ```bash
     xattr -dr com.apple.quarantine . && ./启动Elf计算节点.command
     ```
3. 自动发现或输入主机 IP，选择线程数即可全速计算！

支持终端无人值守启动：
```bash
./ElfSwarmWorker-mac-arm64 --host 192.168.1.186 --port 18765 --threads 10 --name Node-Mac
```

### 3. 主机（Host）与 AI 大脑启动
在部署了主工程的 Host 电脑上：
- 双击 `0_一键启动全套集群.cmd`（或分别启动 `1_启动局域网主机.cmd` + `3_启动AI大脑自动调优.cmd`）；
- 打开浏览器访问 `http://<主机IP>:18765/` 查看实时监控大屏（总步数、在线节点、吞吐速率、策略 ROI、AI 大脑日志）；
- 如局域网内其他电脑无法连接，请在 Host 主机上**右键以管理员身份运行**一次 `4_放行局域网防火墙.cmd`（放行 TCP `18765` 与 UDP `18766`）。

---

## 🧠 核心架构与 v2.0 求解引擎特性

1. **全局零重复任务分配（SQLite WAL）**
   - Host 维护 `(puzzle_id, program_hash, strategy)` 单调递增种子游标 `seed_cursors` 与全局唯一 `work_key` 约束；
   - 支持节点心跳租约与掉线自动回收；任一节点发现更短解并经双验通过后，全集群立即切换至新程序哈希继续探索。
2. **原生 C++20 v2.0 五策略高速引擎 (`cpp/elf_engine.hpp`)**
   - `core_holdout`：锥体加权留出 $k \in \{1..4\}$ 目标 + 共享辅助中间态多目标联合重建；
   - `mitm_lns`：低出度根截断 + 精确 1/2/3/4 步 Meet-in-the-Middle（含 `lvl2`/`lvl3a`/`lvl3b`/`lvl4`）；
   - `sa_walk`：高速模拟退火 + 自动升温重启 + 原地配方多样化扰动；
   - `recombine`：精确单切口锥闭包 + 代数超图跨节点精英重组；
   - `register_rescue`：寄存器压力导向替换 + 双向支配剪枝 49→48 有界分支定界（BnB）精确窗口重排；
   - O(1) 代际戳 `FlatMap` + 零堆分配 `PruneScratch`，多核线性扩展，实测单机并发吞吐超 5 万–20 万+ moves/s。
3. **AI 大脑控制面 (`brain_cli.py` / `ai_brain_agent.py` / `AI_BRAIN_PROMPT.md`)**
   - 内置免 Key 的 **UCB1 多臂老虎机自适应大脑**，实时监控各策略降分与精英产出率，动态调整策略权重、轮换 `holdout_k` 并自动向近峰值题目派发 `register_rescue`；
   - 同时支持接入外部 AI Agent 或 OpenAI 兼容大模型作为集群大脑，通过 `/api/brain/*` REST API 下发战略调度指令。

---

## 🛠️ 从源码自行编译（可选）

使用 `zig c++` (0.13+) 或任意支持 C++20 的编译器即可跨平台静态编译：

```bash
# Windows x64 (静态链接，零 DLL 依赖)
zig c++ -target x86_64-windows-gnu -std=c++20 -O3 -flto -DNDEBUG -s \
  cpp/elf_worker.cpp -o dist/ElfSwarmWorker.exe -lws2_32 -liphlpapi

# macOS Apple Silicon (M1/M2/M3/M4)
zig c++ -target aarch64-macos -std=c++20 -O3 -DNDEBUG \
  cpp/elf_worker.cpp -o dist/ElfSwarmWorker-mac-arm64

# macOS Intel (x86_64)
zig c++ -target x86_64-macos -std=c++20 -O3 -DNDEBUG \
  cpp/elf_worker.cpp -o dist/ElfSwarmWorker-mac-x64

# 打包 macOS 双击压缩包
python package_mac.py
```

---

> **声明**：本仓库仅包含通用局域网分布式计算客户端、调度服务端源码及预编译二进制文件，**不包含**任何私有比赛数据集或求解答案文件。
