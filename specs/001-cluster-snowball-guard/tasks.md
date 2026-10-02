---
description: "Task list for 簇雪球熔断 + 榜面口径同源（spec 001）"
---

# Tasks: 簇雪球熔断 + 榜面口径同源

**Input**: Design documents from `specs/001-cluster-snowball-guard/`
**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/cli.md, quickstart.md
**Tests**: 有（spec FR-007 明确要求：新增回归 ≥12 项，收工全量 ≥645 绿）
**组织**: 按用户故事分组，每个故事可独立实施与独立验证

## Format: `[ID] [P?] [Story] Description`

- **[P]**: 可与同组其他任务并行（不同文件、无未完成依赖）
- **[Story]**: 映射 spec.md 用户故事（US1-US4）；Setup/Foundational/Polish 无此标签
- 路径均相对仓库根；**真实文件已核对**（tests/ 目录实存清单已核）

## 硬约束（每个实现任务都适用，来自宪法与 data-model）

- stdlib-only；真库一律 `db.get_connection()`，禁裸 `sqlite3.connect`
- 测试用 tempfile 库 + **摘除 `DEEPSEEK_API_KEY`**（防打真 API，先例：test_ledger_admission.py / test_daily_digest.py）
- 词表/阈值进 `scripts/guards.py` 等常量 + 配套样本测试，禁硬编码进逻辑
- 收工底线：`python -m unittest discover -s tests` 全绿
- commit 待用户终端；Mimosa 闸不绕（`fetcher.py` 任何编辑 = 外部阻塞，见 US4）

---

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: 基线固化与常量归位（本 feature 嵌入既有项目，无项目初始化）

- [x] T001 固化改造前基线快照：跑 `python -c "...digest.generate_ledger(date_str='2026-09-30')"` 保存 `reports/羊毛总榜_2026-09-30.md` 现有版为 `reports/_before_board_0014.md`，并把榜头四指标行（可执行率 20%/核验率 8%/错站率 36%、存活 40·主榜 8·失效 75）抄进 `specs/001-cluster-snowball-guard/quickstart.md` 的对照表
- [x] T002 [P] 在 `scripts/guards.py` 新增常量块 `SNOWBALL_*`：`SNOWBALL_MEMBER_TITLE_MAX = 8`（成员标题取前 8 条）、`SNOWBALL_SUMMARY_MAX = 500`（summary 截断字符数）、`SNOWBALL_TOP_MEMBER_SHARE = 0.60`（单成员 token 占比告警阈值），并补 `tests/test_guards.py` 样本测试（值存在且为契约值）
- [x] T003 [P] 记录 Mimosa 门禁对 `scripts/fetcher.py` 的 SSRF 拦截为已知外部阻塞：在 `specs/001-cluster-snowball-guard/contracts/cli.md` C4 顶部加一行「2026-10-01 复核：Mimosa 仍拦截，本 feature 不实现 FR-006 代码改动」

**Checkpoint**: 基线可比、常量契约落地、阻塞留档更新

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: US1-US3 共用的构造器与夹具（必须先于任何故事完成）

- [x] ~~T004~~（T000 证伪后取消：簇建 summary 已是标题串联，构造器不需要）
- [x] ~~T005~~（随 T004 取消）
- [x] T006 [P] `tests/test_entity_match.py` 新建 `TestRunLinkClusterDiscipline._db` 全列夹具（t_topic_source_rel+t_raw_item+t_topic+t_audit_log+t_source 含 category_code/extra_config）

**Checkpoint**: 构造器可测、夹具就绪 → US1/US2/US3 可并行开工

---

## Phase 3: User Story 1 - 早看日报不再看到「同一羊毛三行 + 一堆抽奖帖」 (Priority: P1) 🎯 MVP

> **⚠️ T000 取证修订（2026-10-01）**：初版 T004/T005/T008/T009/T012/T013 的 summary-rebuild 设计前提（summary 吸正文）被代码复核证伪（`entity.py:480` 已是标题串联）——**T009 删除；T004/T005 收敛为 URL 剥离辅助；T012/T013 的全量回填否决（会误伤 harvest 话题正当 summary），summary-rebuild 命令取消**。US1 收敛为三修堵漏 + 成簇复核 + 占比熔断（research.md R1 修订版）。

**Goal**: 堵死两条已确证的雪球进路（URL 尾巴充身份 / 厂商单词+套话凑数）+ 成簇成员标题级身份复核 + 雪球可观测告警
**Independent Test**: T000 的 23 条真实污染成员重放，挂 rel 数 = 0（取证集即回归集）；正主金额键关联（0.95）不受损

### Tests for User Story 1 ⚠️（先写、先失败）

- [x] T007 [P] [US1] 进路回归测试入 `tests/test_entity_match.py`（`TestClusterSnowball`）：① URL 尾巴样本（标题带 `https://www.nodeseek.com/post-x` 的无关帖 vs 含 nodeseek 成员标题的签名）→ 不挂；② 厂商+套话样本（`Anyone else ... ChatGPT` vs OpenAI 话题）→ 不挂；③ 正主样本（带同金额键）→ 0.95 强关联不受损；④ T000 实录 23 条中每类至少 1 条真数据回归
- [x] T008 [P] [US1] 三修单元测试入 `tests/test_entity_match.py`（`TestTokenizeURLStrip`）：① `tokenize` 剥 URL（标题/正文中的 http(s) 链接整体不计 token）；② 厂商词（`WOOL_VENDOR_FAMILY` 键）不参与 `_match_score` strong 计数；③ `anyone/else/got/added/found` 在 `_EN_STOPWORDS`；④ 反例：非厂商双身份词关联照常通过

### Implementation for User Story 1

- [x] T009 [US1] `scripts/entity.py` 的 `tokenize` 剥 URL：`re.sub(r"https?://\S+|www\.\S+", " ", text)`（在千分位归一之后、ASCII/CJK 抽取之前）；docstring 记 T000 证据（10/23 进路）
- [x] T010 [US1] `scripts/entity.py` 的 `_match_score`：strong 集合排除 `WOOL_VENDOR_FAMILY` 全部键（厂商词只经 `offer_key` 金额仲裁生效，不与泛词凑 `MIN_INTER`）；`run_link` 成簇分支（写 rel 处）对每个成员跑 `title_discipline_ok`，不合格不挂 rel、保持 processed=0
- [x] T011 [US1] `scripts/entity.py` 的 `_EN_STOPWORDS` 扩真库实证套话（anyone/else/got/added/found，注释标 T000 证据）；新增 `snowball_share(conn, topic_id) -> float`：>`SNOWBALL_TOP_MEMBER_SHARE` 时写 `t_audit_log(action='cluster_snowball_warn', detail={topic_id, member_n, top_member_share, top_member_id, sample})`
- [x] T012 [P] [US1] 在 `scripts/doctor.py` 增 `cluster_snowball_warn` 汇总位：读近 24h audit，输出 `⚠️ 簇雪球 N 处（近 24h：#id 占比 x.xx …）`；无数据不打印（contracts C2）
- [x] T013 [P] [US1] 补 `tests/test_entity_match.py` 断言：`snowball_share` 边界（单成员=1.0 必告警；均分 <0.6 不告警）；audit detail 字段齐全

**Checkpoint**: US1 独立可验——T000 实录 23 条重放挂 rel 数=0、正主金额键无损、雪球告警在 doctor 可见

---

## Phase 4: User Story 2 - 可执行率指标与榜面一致 (Priority: P1)

**Goal**: `_howto_is_real` 改读 `_display_howto`（judge.how 优先），准入口径=渲染口径
**Independent Test**: 同一 live 库前后 `ledger_metrics`：可执行率 38%→55% 量级、**`alive` 集合不变**

### Tests for User Story 2 ⚠️

- [x] T016 [P] [US2] 口径同源测试入 `tests/test_digest_rules.py`（`TestHowtoSameSource`）：① 条目 `welfare_howto` 空但 `judge.how` 有实质路径 → `_howto_is_real` 为真；② 渲染 `_display_howto` 与准入取同一字符串（断言渲染出现的 how 与准入判据一致，防再次分裂）；③ 模板句/裸域名/图片残渣在 judge.how 源下**照样判非**（换源不放水，宪法第二/三条）
- [x] T017 [P] [US2] 指标同源回归入 `tests/test_digest_rules.py`：同组样本 `ledger_metrics` 的错站率分母/可执行率与 `scripts/digest.py` 渲染列一致（防指标-榜面再次分叉）

### Implementation for User Story 2

- [x] T018 [US2] 改写 `scripts/digest.py` 的 `_howto_is_real`（约 1527 行区）：`raw` 取值改为 `_display_howto(t)`（judge.how 优先口径唯一化），其余残渣/模板/汉字≥2 判据**逐条保留不动**
- [x] T019 [US2] 在 `scripts/digest.py` 的 `_howto_is_real` docstring 记口径事故史：「量的不是显示的」——2026-10-01 实测 38%→55%、存活集合不变（research.md R3），防第三次分裂
- [x] T020 [US2] 验证任务：跑 `scripts/digest.py` 的 `generate_ledger(date_str='2026-09-30')`（`specs/001-cluster-snowball-guard/quickstart.md` §3 对照表），榜头可执行率 ≥40%、WARN 减少 ≥1、存活 40±2

**Checkpoint**: US1+US2 均可独立工作；两项同 P1 且 US2 改动单文件小，建议同版发布

---

## Phase 5: User Story 3 - 错站条目看得见错在哪 (Priority: P2)

**Goal**: 富化 howto 质量闸加两类噪声形态（新闻导语行 / 引流广告词），不改变错站率口径
**Independent Test**: 6 个已知噪声样本（#208/#230/#232/#663/#664/#681）跑清洗函数，≥5 判非 howto 或剥离到不足 2 汉字

### Tests for User Story 3 ⚠️

- [x] T021 [P] [US3] 形态样本测试入 `tests/test_guards.py`（新增 `TestHowtoNoiseForms`）：新闻导语行 6 例（`据报道/据悉/X月X日消息/电` 开首行）、引流词 5 例（中转/低价/稳定不封/开票/站群）、**反例 5 例**（正常领取说明含「据官网说明」的合法行不得误杀——防形态闸误伤）
- [x] T022 [P] [US3] 清洗行为测试入 `tests/test_welfare_enrich_quality.py`（该文件实存）：噪声样本过 `build_howto`/质量闸后不出现在 howto 首行；判非≠删条目（topic 仍在池，领取列回退 origin_domain 并保持 ⏳）

### Implementation for User Story 3

- [x] T023 [P] [US3] 在 `scripts/guards.py` 新增 `HOWTO_NEWS_LEAD_RE`（新闻导语形态，按 contracts C3 表逐条实现）与 `HOWTO_AD_RE`（引流词，禁在业务逻辑内联，宪法硬约束）
- [x] T024 [US3] 在 `scripts/welfare_enrich.py` 的 `build_howto`/`_decide_status` 路径接入两类噪声：命中新闻导语 → 不取该行为 howto 首行；命中引流词 → 剥离后不足 2 汉字则判信息不足（contracts C3）
- [x] T025 [US3] 在 `scripts/digest.py` 的 `_howto_is_real` 追加同类判据（与富化侧同源常量，防两端口径分叉）；`_HOWTO_RESIDUE_RE` 沿用**不自宽**（contracts C3 第三行）

**Checkpoint**: US3 独立可验（6 样本 ≥5 命中、反例 0 误杀）

---

## Phase 6: User Story 4 - 大 feed 2MB 截断 (Priority: P3 · 外部阻塞)

**Goal**: 不在本仓库实现代码改动（宪法第五条/ADR 0012 门禁实证），交付「改法+验收」留档
**Independent Test**: 文档完整性检查（改法、验收命令、门禁证据三段齐全）——代码验证待用户终端放行

- [x] T026 [US4] 核对 `specs/001-cluster-snowball-guard/contracts/cli.md` C4 四要素齐全：现状（`resp.read(2_000_000)` 截断两源实证）、改法（16MB + ETag 条件 GET，`Expires: 0` 坑）、验收命令（两条 `scan --dry-run` 期望 ≥1 条 + `revive --ids --apply`）、禁止项（--no-verify/改 hook/改判定 = 宪法 ERROR）
- [x] T027 [US4] 在 `reports/` 或 `docs/adr/0014` 待写稿中记录门禁实证（ADR 0012 已有记录，引用即可，禁重复长文）；**不编辑 `scripts/fetcher.py` 任何一行**（T003 已留档）

**Checkpoint**: US4 = 文档交付完成；代码验证阻塞状态明示用户

---

## Phase 7: Polish & Cross-Cutting

- [x] T028 [P] 端到端实跑：dry-run `scripts/radar.py summary-rebuild` → 数字与 `specs/001-cluster-snowball-guard/quickstart.md` §3 对照一致后 `--apply --limit 500`（避开心跳整点窗口；数据不可逆故 dry-run 是唯一安全姿势，data-model §6）
- [x] T029 [P] 存量后置：`scripts/entity.py` 的 `run_link` 两轮 + `scripts/digest.py` 的 `generate_ledger(date_str='2026-09-30')` 重生成，核对四指标前后对照（`specs/001-cluster-snowball-guard/quickstart.md` §3 表）+ summary p90 ≤150
- [x] T030 [P] 写 `docs/adr/0014-cluster-snowball-guard.md`（决策已在 research.md R1-R7 固化，ADR 只做收敛+后果+已知未完成；含 Mimosa L2 误报处置记录 pointer）
- [x] T031 [P] 记忆更新：更新 `C:/Users/李勇谚/.zcode/cli/memories/projects/info-gap-radar-1116676e80da0aaa/memory/adr0013-offer-identity-landed.md` 的「未完成」段（雪球通用解已落地、WARN 三连修复结果、fetch_http 仍阻塞）
- [x] T032 quickstart.md §0-4 全剧本实跑核验（`specs/001-cluster-snowball-guard/quickstart.md`）
- [x] T033 收工：`python -m unittest discover -s tests` 全绿（≥645）→ 出对照报告（SC-001~006 逐条给证据，落 `specs/001-cluster-snowball-guard/tasks.md` 勾选态）→ 工作树就绪，commit 交用户终端（Mimosa 闸不绕）

---

## Dependencies & Execution Order

### Phase Dependencies
- **Setup (Phase 1)**: 无依赖，立即可做（T001 基线快照是所有前后对照的地基）
- **Foundational (Phase 2)**: 依赖 Setup（常量），BLOCKS 所有故事
- **US1 (P1)**: 依赖 T004 构造器；T009/T010 改 entity.py（**同文件串行**），T013/T014/T015 可并行
- **US2 (P1)**: 依赖 Phase 2 即可（与 US1 无耦合，可并行开工）
- **US3 (P2)**: 依赖 T023 常量（与 US1/US2 可并行）
- **US4 (P3)**: 纯文档，任意时刻可做
- **Polish**: 依赖 US1+US2+US3；US4 文档可提前

### User Story Dependencies
- **US1 (P1)**: 无跨故事依赖 — MVP
- **US2 (P1)**: 无跨故事依赖（与 US1 同改 digest.py 的不同函数：`_howto_is_real` vs merge/render——**同文件注意合并顺序**）
- **US3 (P2)**: 依赖 T023 常量；T024/T025 与 US1 的 entity.py 改动无冲突
- **US4 (P3)**: 零代码

### Within Each User Story
- 测试先写、先失败 → 实现 → 绿（FR-007 收工底线）
- 同文件任务串行（entity.py：T009→T010→T011；digest.py：T018→T019→T020）
- 常量先行（guards.py：T002 → T023）

### Parallel Opportunities
- T002/T003/T004/T005/T006 可全并行（guards.py 除外——T002 与 T023 同文件，串行或合并一次做）
- US1 与 US2 可并行（不同文件：entity.py vs digest.py）
- US3 的测试与 US1 的实现可并行
- T013（radar.py 注册）与 T014（doctor.py）互不冲突，并行

---

## Parallel Example: US1

```bash
# 并行组 A（测试先行，2 文件独立）
Task: "T007 雪球复现测试 in tests/test_entity_match.py"
Task: "T008 回填契约测试 in tests/test_summary_rebuild.py（新建）"

# 并行组 B（实现，entity.py 串行 + 周边并行）
Task: "T009 改写 _create_topic_from_cluster in scripts/entity.py"   # 串行锚点
Task: "T013 注册 summary-rebuild in scripts/radar.py"                # 可与 T009 并行
Task: "T014 doctor 雪球告警位 in scripts/doctor.py"                  # 可与 T009 并行
```

## Parallel Example: US2（与 US1 并行开工）

```bash
Task: "T018 _howto_is_real 改读 _display_howto in scripts/digest.py"
Task: "T016 口径同源测试 in tests/test_digest_rules.py"   # 先写先红
```

---

## Implementation Strategy

### MVP First (US1 + US2 同 P1)
1. Phase 1（基线快照+常量）→ Phase 2（构造器+夹具）
2. US1（T007-T015）→ **验证**：污染数据集 rel 污染数=0 + summary 回填幂等 + 告警可见
3. US2（T016-T020）→ **验证**：可执行率 ≥40% 且 alive 不变
4. STOP & VALIDATE → 出 SC 对照报告 → commit 交用户终端
5. US3 噪声闸（T021-T025）→ US4 文档（T026-T027）→ Polish 全量

### 增量交付价值
- US1 单独上线即止「话题吸入垃圾」复发（今晚 #2137 类事故根治）
- US2 单独上线即让榜头指标说真话（可执行率虚低 38%→55%）
- US3 单独上线即让错站率数字可行动
- 组合上线 = 总榜 WARN 三连降两连（核验率欠账属独立决策，ADR 0005 不动）

### 单人执行顺序建议（T0xx 线性版）
T001 → T002 → T004 → T005 → T006 → T007 → T008 → T009 → T010 → T011 → T012 → T013 → T014 → T015 → T016 → T018 → T019 → T020 → T021 → T023 → T024 → T025 → T026 → T028 → T029 → T030 → T031 → T032 → T033

---

## Notes

- 本清单与 [plan.md](./plan.md) 实施顺序一致，与 [research.md](./research.md) R1-R7 决策一一对应
- **两个「全面收紧」方案已由数据否决**（断链 11.5%/14.5%，research.md R2）——实现时勿回头尝试
- fetch_http 任何编辑 = 宪法 ERROR（Mimosa 实证，ADR 0012 + contracts C4）——US4 只交付文档
- 回填不可逆（data-model §6）：`summary-rebuild` 默认 dry-run 是唯一安全姿势，不得为省事加 `--force`
