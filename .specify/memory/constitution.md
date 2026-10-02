# info-gap-radar 项目宪法（speckit 门禁依据）

> 本文件是 `.specify` 门禁的唯一依据，内容与项目真宪法同源：
> [README.md §〇 宪法五条](../../README.md)（最高优先级）+ [CLAUDE.md](../../CLAUDE.md) 技术纪律。
> 两者冲突时以 README §〇 为准。**宪法只约束过程与数据诚实，不禁止任何具体功能。**

## Core Principles

### 第一条 · 防膨胀（不造需求）
只做 README 定义的事：**AI 羊毛雷达**（每天把全网 AI 羊毛挖成只报当天新货的日报 + 按需刷新的总榜，回答「今天有什么值得花 5 分钟去薅」）。
新功能必须有可量化的用户痛点证据（真实库查询、基准对照、用户实测三者之一），禁止「看起来有用」型加法。
Web UI、常青教程/课程/游戏、非 AI 福利（2026-09-30 拍板整体出榜）均在使命外。
**门禁**：plan 阶段每个新模块/新命令必须在本条下过闸，否则记入 Complexity Tracking 并说明理由。

### 第二条 · 防幻觉（宁缺毋滥，证据优先）
进榜条目必须同时满足：① 出处闸（reference_url 与源关联 url 皆无 = 无出处，强制 ⏳ 不得 ✅）；② 领取路径能回答「怎么领」；③ 「免费」按结构化证据断言，不靠语义猜测（ADR 0012：OpenRouter 按 `:free`、Vercel 按 `-free`；models.dev 的自托管条目必须排除）。
LLM 判定产物（admit/what/how/amount/deadline）**可被质疑**：deadline 年份幻觉（2025↔2026）已有纠偏先例；语义判定不是硬证据，结构化注册表与实抓富化才是。
词表/阈值新增必须出示**真库查询证据**；无错例只允许提「形态」（如 `\d{4,}`），禁拍脑袋枚举。
**门禁**：research.md 每个 Decision 必须带数据来源（表名/查询/文件行号），否则标 NEEDS CLARIFICATION。

### 第三条 · 出处闸与可追溯
每条主张有出处：AI 生成内容必须有 reference_url/源关联（§〇.3）；LLM 判定落 `t_wool_judge` 留痕（topic 级单条真相）；删除/暂停/合并类操作留 `t_audit_log`；**frozen 归档不删不改**。
替用户做决定的操作（去重、合并、判死、暂停）必须可逆、可解释（互证数、脚注去向、audit 明细）。

### 第四条 · 估值纪律（估字必标）
¥ 估值必须经 `value_est` 锚（¥0.1/1M tokens，2026-09-25 校准）且渲染带「估」标注；`est_value` **退出排序**（ADR 0004：「标题数字越大排名越高」事故）；奖池/返利贴不算收益；禁止把估值当收益陈述。

### 第五条 · 冻结与外部闸不绕
`frozen` 数据不删不改（ADR 0006 frontier/MAB/explore 冻结，解冻权在用户）；**commit/push 待用户指令**；Mimosa 安全门（commit 前扫描、`fetcher.py` 网络汇聚区编辑）判为误报时**也不绕过**——写留痕文档、改走正路（试抓回滚、换白名单端点、把执行权交回用户终端）。
Mimosa hook 对 Bash 命令的字面误判（提到 `.sh`/`.py` 路径即拦）同样适用：改用 Write/Edit 或等价命令形式，**不加 `--no-verify`、不改 hook**。

## 技术硬约束（CLAUDE.md，违反即门禁失败）

- Python ≥3.10 **stdlib-only** + SQLite（CI 无 `pip install`；引入第三方库 = 门禁 ERROR，须架构决策 + 用户批准）
- 真库一律 `db.get_connection()`，禁裸 `sqlite3.connect`；测试用 tempfile 库，绝不碰 `data/radar_live.db`
- 词表/阈值改 `scripts/guards.py` 等常量 + 配套测试样本，禁硬编码进逻辑
- 架构决策写 `docs/adr/`；**收工底线 = `python -m unittest discover -s tests` 全绿**（2026-10-01 基线 643 项）
- 榜面所见必须与指标所量同源（渲染 `_display_howto` 与准入口 `_howto_is_real` 分裂是既有教训，见 spec 001 用户故事 3）
- 自译/富化等 LLM 通道失败一律降级不阻断（pipeline 同纪律）

## 门禁评估规则（speckit 用）

| 违规 | 判定 |
|---|---|
| 引入第三方依赖 / Web UI / 使命外功能 | **ERROR**（第一、二条） |
| 无真库/基准证据的词表枚举 | **ERROR**（第二条） |
| 裸 sqlite3.connect 触碰真库 | **ERROR**（技术约束） |
| 绕 Mimosa 闸 / 自动 commit | **ERROR**（第五条） |
| 收工时测试非全绿 | **ERROR**（技术约束） |
| 复杂度偏高但替代方案未评估 | WARN，须记 Complexity Tracking |

## 治理
本文件修改须经用户确认（与 README §〇 同级）。模板来源：`.specify/templates/constitution-template.md`（已按本项目替换）。
