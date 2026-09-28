# CLAUDE.md — Agent 会话入口

> 本文件是下次会话恢复上下文的入口，不是第二份 README。**产品唯一权威定义 = [README.md](README.md)（§〇 宪法五条最高优先级）**；领域术语唯一权威 = [CONTEXT.md](CONTEXT.md)。

## 一句话定位

AI 羊毛雷达：每天自动把全网的 AI 羊毛（免费 token/额度/限时福利）挖成一份全量榜，只回答「今天有什么值得花 5 分钟去薅」。

## 怎么跑

```bash
python -m unittest discover -s tests        # 全绿是任何变更的收工底线（无 pip 依赖）
python scripts/radar.py pipeline            # 采集→实体化→评分→闸门→心跳
python scripts/radar.py doctor              # 体检，CRIT 立即上报
python scripts/radar.py digest --search     # 🐑 每日全量榜（reports/ 下）
```

前置：Clash 开启 + `RADAR_PROXY=http://127.0.0.1:7897`（被墙源唯一通道）。真库 `data/radar_live.db`（radar.db 是 8 月只读归档）——**一切库连接走 `db.get_connection()`，禁止裸 sqlite3.connect**。

## 技术栈与约定

- Python ≥3.10 **stdlib-only** + SQLite；Node/Playwright 仅浏览器通道（可选进阶）
- 真库连接一律 `db.get_connection()`；测试用 tempfile 库，绝不碰真库
- 词表/阈值改 `scripts/guards.py` 等常量 + 配套测试样本，禁止硬编码进逻辑
- 架构决策写 [docs/adr/](docs/adr/)；每轮迭代复盘写 reports/long-run/`<日期>`/（八模块模板见 docs/retrospective/）
- **commit/push 待用户指令**（README §五 P3：push 前硬闸五件套）；frozen 归档不删不改

## 目录

`scripts/` 活模块 + browser_probe.js（浏览器通道）· `tests/` · `references/`（sources/watchlist/ontology/value_anchor 配置）· `docs/`（adr/examples/retrospective）· `reports/`（个人数据，不入库）· `.github/`（CI + issue 模板）

## 当前状态（2026-09-28）

- push-ready：全部 staged 待首次 commit（本机 Mimosa 钩子对已核实误报硬闸，commit 由用户终端执行）
- 影子筛选层观察期至 **2026-10-03** 前后拍板转正（判据口径=当日新增，材料 reports/shadow_*.md + promotion-eval）
- 自动化双保险：ZCode cron（不追火，已如实记录）+ Windows 计划任务 `InfoGapRadarHeartbeat` 兜底
- 待批清单：金融拉新口径 / deny 词表收窄项 / 富化提额（不提）/ feedback dead 枚举（已消解）——最新版见 reports/long-run/ 各 final.md
