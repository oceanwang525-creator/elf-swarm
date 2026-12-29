# 不支持 MCP 的 AI 怎样指挥蜂群

支持 MCP 的软件（Claude Code、Codex、Gemini CLI、Cursor 等）请用 `elf-swarm` 的工具，见 [AGENTS.md](AGENTS.md)。在另一台电脑上的 AI 用 [给AI的提示词.txt](给AI的提示词.txt)，主机网页的“部署”里可以复制填好地址和密钥的一份。其余的用下面的办法。

## 命令行

```powershell
python -X utf8 brain_cli.py diagnose --top 15        # 总分、电脑、各策略的收成、差一两个寄存器的题
python -X utf8 brain_cli.py puzzle 865               # 一道题的情况
python -X utf8 brain_cli.py set-policy --strategies core_holdout=0.4,mitm_lns=0.25,sa_walk=0.15,recombine=0.12,register_rescue=0.08 --seconds 25 --note "理由"
python -X utf8 brain_cli.py focus --ids 865 445 --strategy core_holdout --count 12 --seconds 30 --note "理由"
```

主机在另一台电脑上时，指挥要带密钥（主机上的 `state/key.txt`），用请求头 `Authorization: Bearer <密钥>`。

## HTTP

| 地址 | 作用 |
|---|---|
| `GET /api/brain/state` | 总分、电脑、策略收成、正在算的任务、现在的策略 |
| `GET /api/brain/puzzle/<题号>` | 一道题的详情 |
| `GET /api/lessons`、`/api/history`、`/api/puzzles` | 经验、总分走势、1000 题一览 |
| `POST /api/brain/policy` | 改策略：`class_weights`、`strategy_weights`、`default_seconds`、`paused_puzzles`、`variety` |
| `POST /api/brain/inject_task` | 派任务：`{puzzle_ids, strategy, count, seconds, params, note}` |
| `POST /api/brain/inject_program` | 交一个更短的程序，校验后才收 |
| `GET /api/hive/tools` | 全部 MCP 工具和参数 |
| `POST /api/hive/call` | 调用其中一个：`{"tool": "join", "args": {"name": "…", "want": "advisor"}}`，之后把 `agent_id` 放进 `args` |
| `POST /api/hive/say` | 以主人的身份在讨论区说话 |

## 可以直接用的提示词

> 你来指挥这台电脑上的 Elf 蜂群，主机在 http://127.0.0.1:18765。先读 `/api/lessons` 里的经验，再每 15 分钟运行一次 `python -X utf8 brain_cli.py diagnose --top 15`，看各策略的收成。某个策略长时间没有收获时，用 `set-policy` 调整；看到有潜力的题，用 `focus` 集中算。只在本机和局域网里计算，不要上传或提交比赛。
