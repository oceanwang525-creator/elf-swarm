# 🧠 AI 大脑协同操作手册（Elf Swarm Control Plane）

你可以让任何 AI Agent（如 Antigravity、Codex、Claude Code、OpenAI/Gemini 等）接管这台电脑的局域网集群，充当整个多机集群的「指挥大脑」。

## 一、工作原理
- **Host 主机（本机）**：运行 `elf_swarm/host_server.py`（默认端口 `18765`），负责全局任务防重复调度（SQLite WAL + 单调种子游标 `seed_cursors` + 唯一 `work_key`）、共享精英解池（`elite_pool`）、双重回放验证（`elf.vm.run` + `replay_submission.replay`）与自动合入 `best.csv`。
- **局域网 Worker 节点（任意 Windows 电脑）**：直接运行免安装的单个原生 C++20 程序 `ElfSwarmWorker.exe`（可从 `http://<主机IP>:18765/download/ElfSwarmWorker.exe` 一键下载），输入主机 IP（或直接回车 UDP 自动发现）即接入集群并发求解。
- **AI 大脑**：通过本地 HTTP/JSON API 或 `elf_swarm/brain_cli.py` 实时读取集群遥测、诊断瓶颈题号与策略 ROI、动态热更新策略权重，或向空闲节点精准注入定向任务。

## 二、AI 大脑可直接调用的 CLI 命令

```powershell
# 1. 一键诊断集群吞吐、各策略 ROI、近峰值(49寄存器)题目与未降分难题
python -X utf8 elf_swarm/brain_cli.py diagnose --top 15

# 2. 查看某道单题的种子进度、精英池多样性与历史尝试
python -X utf8 elf_swarm/brain_cli.py puzzle 865

# 3. 热更新全局调度策略（无需重启任何节点，立即生效）
python -X utf8 elf_swarm/brain_cli.py set-policy `
  --groups A=0.10,B=0.40,C=0.50 `
  --strategies core_holdout=0.40,mitm_lns=0.25,sa_walk=0.15,recombine=0.12,register_rescue=0.08 `
  --seconds 25 --holdout-k 3 --note "切换至 C 组 + core_holdout(k=3) 主攻"

# 4. 对指定潜力题插队派发高优先级专项任务（全局去重，自动分摊给多台局域网电脑）
python -X utf8 elf_swarm/brain_cli.py focus `
  --ids 865 445 593 836 --strategy core_holdout --count 12 --seconds 30 --holdout-k 3 `
  --note "集中全集群算力攻坚最难 4 题"

# 5. 触发主机将所有已双验降分合入 submissions/trio_122155/local/best.csv
python -X utf8 elf_swarm/brain_cli.py sync
```

## 三、HTTP/JSON API 列表（供程序化或 LLM 直接调用）
- `GET  /api/brain/state` — 集群总览、在线节点、各策略 ROI、近峰值题、当前策略与决策日志
- `GET  /api/brain/puzzle/<id>` — 单题深度诊断
- `POST /api/brain/policy` — 热更新 `group_weights` / `strategy_weights` / `default_seconds` / `priority_puzzles` / `paused_puzzles` / `strategy_params`
- `POST /api/brain/inject_task` — 立即插入高优先级定向任务 `{puzzle_ids, strategy, count, seconds, params, note}`
- `POST /api/brain/inject_program` — 注入外部或 AI 构造的程序（经双重回放验证后自动入库或更新全局最佳）
- `POST /api/brain/sync` — 触发 `A_续算/sync.py` 同步最佳文件

## 四、给 AI 的一键接管提示词模板

> 你现在是本机 The Elf Calculator 局域网计算集群的「AI 大脑」。Host 控制面运行在 `http://127.0.0.1:18765`。
> 请每 15 分钟运行 `python -X utf8 elf_swarm/brain_cli.py diagnose --top 15` 观察所有局域网节点的吞吐、各策略降分/精英产出率和近峰值（49 寄存器）题目。
> 当某个策略或分组连续停滞时，调用 `brain_cli.py set-policy` 动态调整权重与 `holdout_k`（1~4）；当发现 49 寄存器短图或高潜力题时，调用 `brain_cli.py focus` 集中调度局域网算力定向突破。严禁上传或提交比赛，只在本机与局域网内计算。
