# Implementation Plan: 簇雪球熔断 + 榜面口径同源

**Branch**: `main`（commit 待用户终端）| **Date**: 2026-10-01 | **Spec**: [spec.md](./spec.md)
**Input**: Feature specification from `specs/001-cluster-snowball-guard/spec.md`

## Summary

治 ADR 0013 遗留的最后一个结构性缺口（簇雪球）+ 总榜 WARN 三连中的前两连。核心决策：**summary 语义从「成员正文堆叠」改为「成员标题串联」**（断污染源，签名面保宽，实测断链 3.2%、两个「全面收紧」方案各断 11.5%/14.5% 已被数据否决），加成簇成员标题级身份复核与雪球可观测告警；榜面侧把准入口径与渲染口径同源（可执行率实测 38%→55%）；`fetch_http` 2MB 截断因 Mimosa 门禁标外部阻塞，留痕交用户终端。

## Technical Context

**Language/Version**: Python ≥3.10（**stdlib-only**，CI 无 pip install）
**Primary Dependencies**: 标准库（json/re/sqlite3/unittest/urllib/ThreadPoolExecutor）；LLM 通道 = DeepSeek API（判定器/自译，失败降级不阻断）
**Storage**: SQLite `data/radar_live.db`（经 `db.get_connection()`，禁裸 connect）
**Testing**: `python -m unittest discover -s tests`（基线 643 绿，skipped=1；tempfile 库，绝不碰真库）
**Target Platform**: Windows 11 + Git Bash；代理 `RADAR_PROXY=http://127.0.0.1:7897`；心跳 3h + Windows 兜底任务
**Project Type**: CLI 工具链（`scripts/radar.py` 子命令族）+ 报告渲染器
**Performance Goals**: `entity.run_link` 单轮 ≤60s（实测 15-19s）；`digest` 生成 ≤2min（含判定前移实测 1-2min）
**Constraints**: stdlib-only；真库连接纪律；测试密闭（禁真 API——摘 `DEEPSEEK_API_KEY`，test_ledger_admission/test_daily_digest 已有先例）；Mimosa 闸不绕
**Scale/Scope**: 23k+ raw_item · 2k+ t_topic · 115 ACTIVE 源 · 294 PAUSED · rels 7,976 · 645 目标测试数

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| 门 | 评估 | 结果 |
|---|---|---|
| 第一条 防膨胀 | 本 feature 全部四项均有真库/基准/实测证据（#2137 污染时间线、可执行率 38→55% 实测、错站 6 例抽样）；无 Web UI/教程/游戏；零新命令（T000 证伪后取消 summary-rebuild，见 research.md R1 修订） | **PASS** |
| 第二条 防幻觉 | 无词表枚举新增；质量闸新增两类**形态**识别（新闻导语行/引流词），不扩召回面；howto 不因换源放水 | **PASS** |
| 第三条 可追溯 | 雪球告警入 `t_audit_log`；合并互证已在 ADR 0013 落 | **PASS** |
| 第四条 估值 | 本 feature 不触碰估值路径 | **PASS** |
| 第五条 冻结/闸 | fetch_http 明确标外部阻塞、留痕交用户终端、无绕过；不碰 frozen | **PASS** |
| stdlib-only | 零新依赖 | **PASS** |
| 真库纪律 | 回填走 `db.get_connection()`；测试 tempfile + 摘 API key | **PASS** |
| 测试全绿底线 | 目标 645+（新增 ≥12） | 收工时验证 |

**Complexity Tracking**: 无违反。（未采纳的复杂度方案已记 research.md R2/R5：全量收紧匹配面——数据否决；fetch_http 大改——外部闸阻塞。）

*Post-design re-check*: Phase 1 产物（data-model/contracts/quickstart）未引入新依赖、新命令仅存量修复入口、契约均为既有 CLI 形态扩展 → 复核 **PASS**。

## Project Structure

### Documentation (this feature)

```text
specs/001-cluster-snowball-guard/
├── spec.md              # 功能规格（用户故事 P1-P4 + FR + SC）
├── plan.md              # 本文件
├── research.md          # Phase 0：7 项决策全部实测量化（含两方案否决数据）
├── data-model.md        # Phase 1：字段语义变更与不变量
├── contracts/
│   └── cli.md           # Phase 1：doctor 告警位 + 外部阻塞改法（summary-rebuild 契约已随 T000 证伪作废）
└── quickstart.md        # Phase 1：可跑验证剧本
```

### Source Code (repository root)

```text
scripts/
├── entity.py            # D1 summary 成员标题串联 + FR-002 成簇身份复核 + FR-003 雪球告警
├── digest.py            # FR-004 _howto_is_real 同源 + FR-005 howto 噪声闸
├── welfare_enrich.py    # FR-005 富化侧噪声识别（质量闸前置）
├── doctor.py            # cluster_snowball_warn 汇总显示
├── radar.py             # （无新子命令；既有 entity/feedback 通道复用）
└── fetcher.py           # FR-006 外部阻塞（不改；改法见 contracts/cli.md）
tests/
├── test_entity_match.py     # D1/FR-002/FR-003 回归
├── test_digest_rules.py     # FR-004 口径同源 + FR-005 噪声闸
└── （无新建测试文件；三修回归并入 test_entity_match.py）
docs/adr/0014-cluster-snowball-guard.md   # 落地后成文（决策已在本 research.md 固化）
```

**Structure Decision**: 沿用现有「扁平 scripts/ + tests/」布局（CLAUDE.md 目录约定），不引入包结构——本 feature 只改既有模块的局部语义 + 一个存量修复 CLI，不构成新架构单元。

## 实施顺序（tasks 阶段细化）

1. T000 取证重放 → 机理修正（已完成：真实进路=URL 尾巴+厂商套话，D1 证伪，见 research.md R1 修订）
2. FR-002 成簇复核 → 3. FR-003 雪球告警 + doctor 位（1-3 可同一测试轮验证）
4. FR-004 口径同源（独立、零风险、先做也行——但放后面让指标在同一版一起验证）
5. FR-005 噪声闸（富化侧 + 准入口侧各一处）
6. 端到端：relink 两轮（防御性验证）→ board 重生成 → 四指标前后对照
7. ADR 0014 成文 + 记忆更新 + 收工全量测试
8. FR-006：写 contracts/cli.md 改法与验收命令，**不实现**

## 外部钩子处置记录（Mimosa L2，2026-10-01）

本轮结束时 Mimosa L2 在本轮新增行中报 3 条 🔴 命令注入：`check-prerequisites.sh:107`、`setup-plan.sh:32`、`setup-tasks.sh:27`。**判定：误报（对本仓库威胁模型），依据三条**：

1. **来源**：三文件与用户 master 脚手架 `C:\Users\李勇谚\speckit-base\.specify\scripts\bash\` **逐字节一致**（`diff -q` 三项 IDENTICAL）——是用户自有工具链的未修改副本，非本会话撰写；`.specify/` 至今 untracked，未进 git 历史。
2. **输入面**：`eval "$_paths_output"` 的内容来自 `get_feature_paths`——只读 `SPECIFY_FEATURE_DIRECTORY` 环境变量、`.specify/feature.json`（jq/python/grep 三级解析器，值不经 shell）与分支名约定，全为**本机/仓库内**值，无网络或远端用户输入。能控制这些输入的人本就已有代码执行权。
3. **建议不适用**：Mimosa 给的修法（`subprocess.run([...], shell=False)`）是 Python 专用，被标代码是 bash。bash 侧等价加固是用 `declare -x`/`read -r` 替代 `eval`——但那要在本仓库 fork 用户 master 脚手架的三个共享脚本（后续 speckit 刷新会漂移），代价大于理论收益；且这些脚本仅在开发者显式调用 speckit 技能时本地执行。

处置：**保持 master 逐字节一致 + 本条留痕**（宪法第五条正路：误报写留痕、不绕闸不改判定）。若用户要加固，正确落点是上游 `speckit-base`（用户自己的 master 副本），或选择将 `.specify/` 整体不入库（工具链非产品代码）——两者均待用户决定，本 feature 不擅动。

## 验收对照（SC → 验证命令）

- SC-001/002：`python -m unittest tests.test_entity_match`（含 T000 实录 23 条重放回归）+ quickstart 剧本
- SC-003：`python -c "...generate_ledger..."` 输出榜头四指标与修正前快照对照
- SC-004：6 例噪声样本单测（tests/test_digest_rules.py）
- SC-005：`python -m unittest discover -s tests` 全绿
- SC-006：`git log` 无本 feature 期间的自动 commit；Mimosa 零绕过（hook 未改、无 --no-verify）
