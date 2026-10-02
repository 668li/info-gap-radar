# Feature Specification: 簇雪球熔断 + 榜面口径同源

**Feature Branch**: `main`（本项目不强制开分支；commit 待用户终端）
**Created**: 2026-10-01
**Status**: Draft → Plan 完成
**Input**: 用户指令「继续。先规划好」+ 目标：ADR 0014（簇雪球通用解）、总榜 WARN 三连（可执行率 20%/核验率 8%/错站率 36%）、`fetch_http` 2MB 截断（Cloudflare/Vercel changelog 0 条，Mimosa 阻塞）

## 背景（量化证据，非感觉）

2026-10-01 凌晨 ADR 0013 落地后，剩余缺口全部经实测定量：

1. **簇雪球（cluster snowball）已发生**：话题 #2137「ChatGPT Pro 200 补偿的 62500 Credits」建簇时 9 个成员干净（16:34Z），第二轮 relink（00:35Z）一次性挂进 23 个无关成员（旧 NodeSeek 抽奖帖积压 + 新抓 NodeSeek 帖）。机理：`t_topic.summary` 吸收簇成员 `raw_content[:400]` → 话题签名（`build_topic_index` = title+summary）被污染 → 后续条目靠正文回声挂上 → summary 再吸收 → 放大。已外科修复（audit `topic_cluster_repair`），通用解未做。
2. **summary 污染面**：475 个话题有 summary，中位 77 字符、p90 220、max 500（截断上限）——不是个例而是机制。
3. **可执行/错站口径分裂**：`_howto_is_real`（主榜准入口）只读 `welfare_howto`，而渲染 `_display_howto` 已让 `judge.how` 优先——「量的不是显示的」。实测口径同源后可执行率 **38%→55%**（零召回代价）。
4. **错站率 36% 的真实错因**（抽样 17/107=16% 可比条目）：富化抽取噪声——① 页面内无关链接（#208 抽到 Kimi 聊天页、#230 抽到 QQ 红包接口）；② 新闻正文当 howto（#232 PANews 报道）；③ 引流广告残渣（#664 快跑 AI 中转）；④ 非羊毛回复帖（#681 佬友开源项目 1.3 万 star）。
5. **核验率 8%**：ADR 0005 配额 12 条/日，榜面 200 量级下 1-2 周才稳态过 10%——是欠账不是故障，但 ADR 0013 合并/纠偏后存量重判需求上升（23 判/轮）。
6. **`fetch_http` 2MB 上限**：Cloudflare changelog（7.8MB）/Vercel News（3.6MB）试抓 0 条，`resp.read(2_000_000)` 截断 XML。**Mimosa 静态门禁判 fetcher.py 网络汇聚区编辑为 SSRF 高危，不可绕过**（ADR 0012 记录）——本 feature 把它标为外部阻塞，正路=交回用户终端。

## User Scenarios & Testing

### User Story 1 - 早看日报不再看到「同一羊毛三行 + 一堆抽奖帖」 (Priority: P1)

你早上打开 `reports/羊毛日报_<日期>.md`：每个话题只对应**一个**真实羊毛（同优惠已合并互证），话题内不混入论坛抽奖/引流帖（#2137 类污染不再复发）。

**Why this priority**: 昨晚已发生（22 成员污染，23 个是 NodeSeek 抽奖帖）——用户可见质量的最直接损伤。
**Independent Test**: 造 1 个含「干净成员 + 正文回声无关条目」的簇数据集，跑 `entity.run_link`，断言无关条目不挂 rel；存量跑一次 `summary` 回填，断言 #2137 式污染不再复现。

**Acceptance Scenarios**:
1. **Given** 簇内 3 条标题级同族条目 + 2 条正文共享通用词但标题无关的条目，**When** run_link，**Then** 5 条全部成话题、**且** 2 条无关条目不挂 rel（标题级身份复核拒之）
2. **Given** T000 实录的 23 条污染成员，**When** 用修正后代码重放，**Then** 挂 rel 数 = 0（URL 尾巴 10 条 + 厂商套话 13 条全堵），**且** 正主金额键关联（0.95）不受损
3. **Given** 某话题成员 token 80% 来自单一成员，**When** 成簇/回填完成，**Then** t_audit_log 记 `cluster_snowball_warn`，doctor 显示 WARN（可观测，不静默）

### User Story 2 - 可执行率指标与榜面一致 (Priority: P1)

`digest --board` 榜头「可执行率」= 用户在榜上真能照着领的比例。当前 38% 虚低（judge 产出的 how 不算）——修正后应 ≥50%，且**渲染与准入同源**（量的就是显示的）。

**Why this priority**: WARN 三连之首；修正零召回代价、纯口径修复。
**Independent Test**: 同一 live 库跑修正前后 `ledger_metrics`，断言可执行率上升且 `alive` 集合不变（只准入判定变，不影响存活）。

**Acceptance Scenarios**:
1. **Given** 条目 `welfare_howto` 空但 `judge.how` 有实质路径，**When** 生成总榜，**Then** 计入可执行（与日报表「领取/说明」列显示同源）
2. **Given** 修正后，**When** 重跑总榜，**Then** 榜头可执行率 ≥50%、WARN 消失或降级

### User Story 3 - 错站条目看得见错在哪 (Priority: P2)

榜头「错站率 36%」里抽样看到的是富化噪声（无关链接/新闻正文/引流广告），不是真「跨站转载」。

**Why this priority**: 错站率是反向指标（WARN 上限 30%），但当前数字不可行动——先让噪声在 howto 层被识别/清洗。
**Independent Test**: 对 6 个已知噪声样本（#208/#230/#232/#663/#664/#681）跑清洗函数，断言 ≥5 个被标记为「信息不足」或替换为 origin_domain 兜底。

**Acceptance Scenarios**:
1. **Given** howto 首行是新闻导语（PANews/财联社式），**When** 富化质量闸，**Then** 判非 howto（不计入可执行）
2. **Given** howto 含引流关键词（中转/低价/开票），**When** 富化质量闸，**Then** 判风险残渣，剥离或不计入

### User Story 4 - 大 feed 不再被 2MB 截断（外部阻塞项） (Priority: P3)

Cloudflare changelog / Vercel News 每 3 小时试抓 0 条，浪费两个源位与抓取预算。

**Why this priority**: P3——两源已 PAUSED 不占预算；修复需改 `fetcher.py` 网络汇聚区（Mimosa 高危区），本会话不可绕过。
**Independent Test**: 需用户终端执行后，`scan --source-id <id> --dry-run` 试抓 ≥1 条即验。

**Acceptance Scenarios**:
1. **Given** 用户终端放行 16MB 上限 + 条件 GET，**When** F1 试抓两源，**Then** 各 ≥1 条，revive 后 7 天产出 >0
2. **Given** 门禁持续拦截，**When** 本 feature 收工，**Then** 留痕文档（本文 §外部阻塞）已写，**且** 无人绕过闸

### Edge Cases

- rel 层误断走反馈通道拉回（`radar.py feedback`）；写操作仅 audit + 簇建路径，与心跳并行冲突面极小
- 成员标题串联 >500 字符截断 → 保留前 8 条成员（按 rel id 序），丢的记 audit
- `judge.how` 有但内容是模板句（`领取链接:` 裸域名）→ `_howto_is_real` 残渣规则同样适用，不得因换源而放水
- fetch_http 门禁：任何绕过尝试（--no-verify/改 hook/改判定逻辑）= 宪法第五条 ERROR

## Requirements

### Functional Requirements

- **FR-001**: `t_topic.summary` 簇建路径只吸收**成员标题**（现状已是，`entity.py:480` T000 核实）+ 补成员数上限 `SNOWBALL_MEMBER_TITLE_MAX=8`；**harvest/manual 话题的 summary（领取路径文本）永不被 entity 层改写**；~~全量回填命令~~已随 T000 证伪取消
- **FR-002**: 成簇建话题时，对每个簇成员跑标题级身份复核（复用 `entity.title_discipline_ok`），不合格者不挂 `t_topic_source_rel`（保留 processed=0 待下轮）
- **FR-003**: 成簇后计算「单成员 token 占比」（`snowball_share`），>60% 记 `cluster_snowball_warn` 到 `t_audit_log`，doctor 汇总显示
- **FR-004**: `_howto_is_real` 改读 `_display_howto`（judge.how 优先），保证准入口径=渲染口径
- **FR-005**: 富化 howto 质量闸新增两类噪声识别：新闻导语行（`X月X日消息/据报道` 开首行）、引流广告关键词（中转/低价/开票/稳定不封），判非 howto 不计入可执行
- **FR-006**: `fetch_http` 2MB→16MB + 条件 GET（ETag/If-None-Match）——**实现被 Mimosa 门禁阻塞，正路=留痕+用户终端执行**；本 feature 只需写清改法与验收命令
- **FR-007**: 全部变更收工底线 = `python -m unittest discover -s tests` 全绿（基线 643），新增回归覆盖 FR-001~005

### Key Entities

- **t_topic.summary**：话题摘要（展示+匹配签名源）——语义从「成员正文堆叠」改为「成员标题串联」
- **t_topic_source_rel**：证据关联——身份纪律的执行载体
- **t_audit_log.action='cluster_snowball_warn'**：雪球可观测留痕
- **judge 四要素**（t_wool_judge.how）：语义层领取路径——FR-004 使其进入准入口径

## Success Criteria

### Measurable Outcomes

- **SC-001**: 簇雪球复发率 = 0（T000 实录 23 条重放挂 rel 数 = 0；合成污染数据集同验证）
- **SC-002**: summary 回填断链率 ≤5%（实测模拟 3.2%），`alive` 集合条数不变（仅 rel 变化）
- **SC-003**: 总榜可执行率 ≥50%（当前口径 38%→同源后 55%），榜头 WARN 减少 ≥1 条
- **SC-004**: 错站抽样 6 已知噪声样本，≥5 被正确识别
- **SC-005**: 测试全绿（643 + 新增 ≥12 项回归）
- **SC-006**: `fetch_http` 改动零绕过尝试（audit 留痕可查）

## Assumptions

- 摘要重写不影响下游：判定器输入含 `summary[:400]`，成员标题串联保真可读（判定器仍能看到「这簇是什么」）
- 3.2% 断链中多数是 ADR 0013 标题纪律本就该断的弱关联，可接受
- 心跳（3h）与用户会话并行写库——所有回填命令默认 dry-run 且幂等（README 多写者纪律）
- 核验率 8% 为配额欠账，本 feature 不动核验配额（ADR 0005 决策），只做口径与噪声修复
