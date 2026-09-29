# CLAUDE.md — Agent 会话入口

> 本文件是下次会话恢复上下文的入口，不是第二份 README。**产品唯一权威定义 = [README.md](README.md)（§〇 宪法五条最高优先级）**；领域术语唯一权威 = [CONTEXT.md](CONTEXT.md)。

## 一句话定位

AI 羊毛雷达：每天自动把全网的 AI 羊毛（免费 token/额度/限时福利）挖成一份全量榜，只回答「今天有什么值得花 5 分钟去薅」。

## 怎么跑

```bash
python -m unittest discover -s tests        # 全绿是任何变更的收工底线（无 pip 依赖，当前 434 项）
python scripts/radar.py pipeline            # 采集→实体化→评分→核验→act收件箱→间隔自适应→心跳
python scripts/radar.py doctor              # 体检，CRIT 立即上报
python scripts/radar.py digest --search     # 🐑 每日全量榜（reports/ 下）
python scripts/radar.py did N               # ✍️ act 记账：主榜第 N 行真实薅到了（唯一硬指标）
python scripts/radar.py act-inbox           # ✍️ 解析动作收件箱（data/inbox/act_*.txt 行首 ✅/❌/💾，心跳已自动跑）
python scripts/radar.py gate-eval           # ⚖️ 闸门校准台：金标注离线重放评测（ADR 0007；--export 先导出、--import 并入标注）
python scripts/radar.py scan --source-id N --dry-run  # 🔍 试抓单源：真抓→回滚零写入，扩源转正前必做（ADR 0008）
python scripts/radar.py tune-intervals      # ⏱ 间隔自适应：按 7 天产出调抓取间隔（每日一次；--dry-run 预览）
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

## 当前状态（2026-09-29）

- 提交史：9523c9b 初始 → 8e67b20 act 破零 → 893ed78 gitignore → 496e39e 文档同步 → 0326c62 ADR 0007 采纳入册 → f0d488a 金标注校准台落地；f0d488a 之后两轮改动见 git log（词表修复轮 R100/P50 + 信源接入内化 ADR 0008）。本机 Mimosa 钩子对已核实误报（存量文件 SSRF/注入类）硬闸拦 agent 提交，管道提交通道（write-tree→commit-tree）可用但每次需向用户说明
- **act 破零装置已上线**（2026-09-29）：`did N` 短命令 + 动作收件箱双通道；act≥10 条/30 天前 frontier/MAB/explore 冻结（ADR 0006，解冻权在用户）
- **闸门校准台已上线**（2026-09-29，ADR 0007）：金标注 data/gold.jsonl（162 条）× 离线重放；第一轮基线报告 reports/gate_eval_2026-09-29.md（漏收 3 条=词表缺口，词表修复等用户抽查拍板后数据驱动下一轮）
- 源面：ACTIVE 123（2026-09-29 扩容 +21：国际厂商第一方页直连可达、竞赛、OpenAI/Google AI 官方博客）；rsshub.app 公共实例 403、盯梢层 JS 页 0 抽取两瓶颈待解
- 影子筛选层观察期至 **2026-10-03** 前后拍板转正（判据口径=当日新增，材料 reports/shadow_*.md + promotion-eval；2026-09-29 起 ④ 段已知样本改读金标注 data/gold.jsonl，ADR 0007）
- 自动化双保险：ZCode cron（不追火，已如实记录）+ Windows 计划任务 `InfoGapRadarHeartbeat` 兜底（S4U+电池可跑，09-29 注册）
- 待批清单：金融拉新口径 / deny 词表收窄项 / 富化提额（不提）——最新版见 reports/long-run/ 各 final.md
