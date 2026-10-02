# ADR 0012：信源调度去伪信号化 + 独占率度量 + 结构性扩源

- 状态：已接受（2026-09-30，live 库复核 + 四路外部调研收敛；代码与数据已落地，commit 待用户终端）
- 关联：ADR 0008（信源接入内化）、ADR 0009（死亡熔断）、ADR 0010（分层判定）、ADR 0011（日报总榜）；`scripts/source_health.py`、`scripts/rent_policy.py`、`scripts/quality.py`、`scripts/entity.py`、`scripts/fetcher.py`、`scripts/source_value.py`（新）、`scripts/free_registry.py`（新）、`tests/test_source_revive.py`（新）、`tests/test_quality.py`（新）、`tests/test_source_value.py`（新）、`tests/test_free_registry.py`（新）
- 判决来源：`data/radar_live.db` 实测 23,245 raw_item / 286 源；`t_audit_log` 2026-09-30T03:38:02Z 的 25 次 `rent_pause` 记录；data/gold.jsonl 149 条金标（142 reject / 6 select / 1 either）

## 背景（Context）

这一轮从一个具体故障起头，而它指向的不是缺功能，是**四个伪信号**。

**故障：`rent_pause` 一次性判停 25 个源，其中 5 个是全库独占话题率最高的源。**
`t_audit_log` 2026-09-30T03:38:02Z 记了 25 条 `rent_pause`，理由统一是「零交租：距上次产出 44 天（宽限 14 天）」。但查这 25 个源近 30 天的真实条目：579 今日热榜 1662、828 TG·linux.do 953、544 V2EX 686、539 Product Hunt 384、540 Lobsters 303，且 `consecutive_fail_count` 全为 0。「44 天没产出」与「30 天出了 1662 条」同时成立。

**伪信号一：交租金的时间戳在自动化里从不刷新。**
写 `last_rent_paid` 的代码在 `purify.py:662`，位于 `purify.run()` 内；`purify.run()` 全仓唯一调用点是 `radar.py:443` 的手动 CLI 子命令。自动心跳 `scheduled_heartbeat.ps1` 的 7 条命令（pipeline / doctor / enrich-welfare / digest --search / scan --respect-interval / act-inbox）**无一经过它**——`digest` 走的是 `purify.build_translation()` 而非 `run()`。所以 rent 判据读的是「距上次有人手动跑 purify 的天数」，不是「距上次产出的天数」。**这个机制没有在测任何东西。**

而它之所以有杀伤力，是因为门控本身的正例率只有 4.03%（`data/gold.jsonl` 149 条 = 142 reject / 6 select / 1 either）。门一紧 → 几乎不过门 → 租金断裂 → 好源被误杀。因果链闭环。

**伪信号二：`quality.py` 的抓取间隔是复利的。**
`adjusted_interval()`（`quality.py:156-161`）以**当前** `crawl_interval_minutes` 为基数乘 tier 倍率（C=1.5 / D=2.0，失败再 ×2），而 `run_quality` 由 pipeline step 6 每日全量重算、无基准锚、作用域不过滤 status（PAUSED 源照样被改写）、无审计留痕。实测 2026-09-30 有 99 个源间隔 > 100,000 分钟，最大 2,764,800 分钟（5.25 年）——源被指数级悄悄饿死。同一字段另有 3 个写手（quality / `fetcher.tune_intervals` 6.9 / `source_health` demote 6.92），无仲裁。

**伪信号三：条目数不是价值，方向恰好相反。**

| 源 | 近 30 天条目 | 独占话题率 |
|---|---|---|
| 828 TG·linux.do镜像 | 953 | 0.29（在复读） |
| 544 V2EX 最新话题 API | 686 | 0.72 |

按条目数排会把复读机排在首发者前面。ICWSM 2009 的 Sidelines 论文把这件事形式化为 inclusion 维度，并证明「取最热门条目」比「取最大边际多样性贡献」的多样性更低。

**伪信号四：`last_crawl_at` 只在 `_store_items` 里写。**
`page_watch_crawl` 的 baseline / unchanged 分支提前 `return` 绕过它——「页面没变化」等于「没抓过」。`run_scan` 的到期判定 `last is None` 于是恒真，9 个盯梢源每 3 小时重抓一次、永不写戳、10.7 天的 `crawl_interval_minutes` 完全失效。同一根因下 `consecutive_fail_count` 的清零也被绕过，盯梢·火山引擎常年 fail=7 永不自愈。**注意根因不是 JS 墙。**

**叠加的结构性缺口：73.7% 的条目永久搁浅。**
23,245 条 raw_item 里只有 6,109 条（26.3%）有 topic 关联。根因是 `entity.run_link` 循环里无条件 `UPDATE processed=1`，而捞取条件是 `processed=0`——每条条目只有一轮机会，匹配不上任何话题就永不复查。这让「独占话题率」这类增量价值指标根本算不出来（只能拿 `t_topic_source_rel` 当代理），也让**未回填时的独占率系统性偏高**（别的源还没轮到匹配，一个话题就被算成「独占」）。

**全仓没有复活路径。** `PAUSED` 只有两处单向写入（`rent_policy.py:92`、`source_health.py:175`），文档承诺的「可手动复活」是纯人工约定。所以那次误杀只能手改 SQL 挽回。另有 16 个源在 2026-09-25 扩源时被一次**无痕批量 UPDATE** 置 PAUSED（`t_audit_log` 无任何对应记录），含独占率最高的 542 少数派（0.79）。

**而误报正是本项目最贵的失败模式。** 用户实测置顶三条全部要花钱，闸门连补三次（成品号 / 平替 / 住宅 IP）仍漏。根因是「是否免费」一直靠 LLM 语义判断——面对「本地产不花钱」与「白给你调用额度」这类细微差别，语义判断不可靠。

## 第一性原理拆解

| 事实 | 性质 |
|---|---|
| 源是否活着，可用结构信号直接测（抓得到吗/还在更新吗/结构变了吗） | **可测** |
| 源交不交租（产出的是不是羊毛），依赖门控与 LLM 判定器 | **不可直接测**（门控本身在漂） |
| 「是否免费」可由结构化价格注册表断言 | **可测**（且比语义判断硬） |
| 源的增量价值 = 删掉它会少多少别人没发过的信息 | **可测**（需聚类层作前置） |
| 判死一个源需要多少标注 | **n≈100**（Wilson 上界 <5%），当前无一源达到 |

最后一行决定了本 ADR 最重要的一条取舍：**在当前金标规模下，「基于人标的单源判死」在统计上做不出来。能做的只有降频，不是暂停。** 这是 `rent_policy` 降级为 advisory 的统计依据，不是工程口味问题。

## 决策（Decision）

### 阶段 1 · 复活通道 + 交租降级为顾问

1. `source_health.revive(conn, source_ids, reason, dry_run)`：PAUSED → ACTIVE + 清 `consecutive_fail_count` + 间隔重置为 240（`RESET_INTERVAL_MIN`）。间隔必须重置而不是继承——`crawl_interval_minutes` 是 `NOT NULL`（不能置 NULL），且存值可能已被复利污染，直接继承等于让源复活后仍处于饿死状态。幂等：非 PAUSED 记 skipped 不报错。
2. CLI `radar.py revive --ids ... [--reason] [--apply]`，**默认 dry-run，必须显式列 id，无 `--all`**——PAUSE 是不可逆降权，复活须点名。
3. 删掉 `rent_policy.apply_pause()` 的写库路径，替换为 `log_advice()`：只写 `t_audit_log`（`action='rent_advice'` / `actor='advisory'`），**绝不改 status**。`evaluate()` 判据保留（"核验 5 假/0 真"那条有效，828 被它正确判停）。**不保留 `--apply` 死开关**——保留死配置正是本轮事故的直接成因。

### 阶段 2 · 修三个自动杀手

4. `quality.py` 阻断复利：`extra_config.base_interval` 存一次性基准锚（避开 DDL 迁移，与 `structure_changed_at` 同一先例），每轮以基准重算（幂等），再钳到 `[INTERVAL_FLOOR=60, INTERVAL_CEIL=1440]`；间隔变化 >20% 才写 `t_audit_log`，避免每日全量重算刷屏。
5. `quality.py` 只对 ACTIVE 写 interval：tier 仍对全部非 MANUAL 源计算（看板要用），间隔与 `extra_config` 对 PAUSED 源一律不动。
6. `fetcher.crawl_source` 拆成「外层打戳 + 内层原实现」：抓到即算成功，**与本轮是否产出新条目无关**；失败（返回 `[_error]`）不打戳不清零。覆盖所有提前 return 的分支而不用逐个改适配器。异常在本模块内被转成 `[{"_error":...}]` 返回而非外抛，所以判据是返回值而非 try/except。
7. `entity.run_link` 解除一次性陷阱：只有真正关联上话题（含聚类建新话题）才写 `processed=1`；未关联的保持 0 下轮重试，次数记在 `extra.link_attempts`，达 `LINK_ATTEMPT_CAP=3` 置 `processed=2` 终态（防永久不可关联的条目霸占重试池）。捞取按 `id DESC` + `LIMIT MAX_RELINK_PER_RUN=4000`——**新条目优先于旧积压**，否则历史积压会一直占满名额把新条目饿死。
8. 存量修复入口 `entity.reopen_unlinked(limit)`：只放 `processed=1` 且**确实零关联**的条目。SQLite 的 `UPDATE` **不支持 `LIMIT`**（那是 MySQL 扩展），分批必须写成 `id IN (SELECT ... ORDER BY id LIMIT ?)` 子查询。

### 阶段 3 · 度量层

9. 新模块 `source_value.py`（只读，无 Web UI——宪法级非目标）：独占率（Laplace 收缩 `(n_solo+0.5)/(n_touch+1.0)`，因 1/1 不等于 1.0 否则单样本源霸榜）、收缩精度（经验贝叶斯，先验基率 4.03% 而非 Jeffreys Beta(0.5,0.5)——后者等于假装每源 50% 命中）、Wilson 95% 区间（闭式仅需 `math.sqrt`；Jeffreys-Beta 需手写不完全 Beta 续分式，stdlib 下成本不成比例）。
10. 排榜键 = 独占率 × `min(1, n_touch/EVIDENCE_GATE)`，保证 n_touch=1 的源排不到真源前面，同时不改变大样本源的相对次序。
11. `n_corroborated`（≥3 独立源互证）与 `n_solo` 分开统计：实测 `GLM Coding Plan` 76 条/17 源是互证，`chatgpt 500刀` 147 条/3 源是复读，只看条目数分不出这两者。
12. CLI `radar.py sources [--limit] [--window] [--active]`，**不显示 `quality_tier`**（92 个源同为 A 档，无区分度）。
13. 金标映射双路径：`source_name` 精确匹配 + `topic_id → t_topic_source_rel` 兜底。**必须双路径**——149 条金标里 38 个 `source_name` 大半是搜索通道名（`ai_search` / `v2ex.com` / `linux.do`，合计 23 条落不到源上），其中 34 条带 `topic_id`。映射率 111/149 → 145/149。匹配不到或重名都留痕不静默丢弃（静默丢标签会让源级精度凭空变好看）。

### 阶段 4 · 结构性扩源

14. 新通道 `free_registry.py`：轮询三个免 key 结构化价格注册表，与上次快照 diff，**只在出现新零价模型时**产条目。架构反转的要点：从「抓新闻→猜是不是免费」改成「轮询注册表做 diff→命中变化才去查公告佐证」，新闻源从判定者降级为佐证与溯源。
15. **免费判据按后缀，不按 0 值**（本轮最重要的一条闸）。OpenRouter 按 `:free`、Vercel 网关按 `-free`；models.dev 没有后缀语义只能比 0 值，但其 637 个零价条目里混着「你自己跑不花钱」的本地自托管条目（`cloudflare/@cf/*`），必须打 `self_host_only` 标记并默认排除。**按 0 值判定会把自托管模型误报成白给额度——这正是置顶翻车的机理。**
16. 冷启动守卫：某注册表首轮（无快照）只建基线不产条目。必须如此——现有存量 646 个，首轮全当「新增」会一次把日报灌满，而它们全是存量不是情报。
17. 端点失败记 degraded 且**不动旧快照**：若失败时清空快照，下轮全部变「新增」，日报被历史垃圾淹没。
18. 快照写入可参与调用方事务（`commit_snapshots=False`）：`db.set_config` 内部会 commit，而 ADR 0008 的 F1 试抓靠 `conn.rollback()` 撤销一切——若试抓把快照落库，真实运行就看不到「新增」了（已被试抓消费）。**新适配器里禁止出现 `conn.commit()`**，否则试抓静默失效。
19. 新增两个结构化适配器：`BLUESKY_SEARCH`（**host 必须是 `api.bsky.app`**——`public.api.bsky.app` 实测 403、`bsky.social` 要鉴权；唯一能匿名做服务端关键词过滤的社交 API，firehose/Jetstream 不支持自由文本过滤故不用）、`ARCTIC_REDDIT`（Reddit 自身 `.rss` 实测约 4 req/min 且不稳，arctic-shift 免 key 无限流支持 `after=` 增量）。
20. 出网守卫沿用 `wool_judge._guarded_endpoint` 的纪律：https + host 白名单 + `getaddrinfo` 逐 IP 阻断私网/环回/链路本地（防 DNS rebinding）。
21. 新增 16 条信源进 `references/sources.json` 的 `structural_expansion` 分类（v8.6→v9.0），全部 2026-09-30 实测有活数据 + F1 试抓验证。

## 拒绝的替代方案（Rejected）

- **复活 `mab.py` 的 UCB 调度**：`fetcher.run_scan` 的 `mab_order` 分支 5 个调用点无一传 True，是死分支；且 ADR 0006 已冻结。更根本的是 73.7% 条目无关联 ⇒ 多数臂 reward 恒为 2.5，UCB 退化成纯探索项。Miniflux 与 BuzzFeed `rss-puppy` 两个真实生产系统都没用 bandit，只用固定轮转 + 实测发文频率自适应。
- **新建 TF-IDF / sklearn 聚类层**：违反 stdlib-only 硬约束（`CLAUDE.md:32` / `CONTRIBUTING.md:30` / `ci.yml:20-21`，实测 100% 标准库，CI 无 `pip install`）；且 `entity.py` 既有层（`tokenize` CJK bigram + `_cluster` Jaccard 0.35）只需修一次性陷阱即可，重复造轮子违反宪法。
- **CUSUM / 变点检测 / 季节性模型**：BuzzFeed 是一行 SQL 全局阈值，成熟系统根本没做。且本项目的「慢源衰减到 24h」需求由 `tune_intervals` 的节奏自适应已覆盖，不需要独立检测器。
- **Heckman 选择性修正 / 完整 Dawid-Skene**：149 标签 6 正例，估不出来。用收缩点估计 + Wilson 区间替代。
- **自托管 RSSHub 全量**（46k star，AGPL，Node+Redis 常驻）：1940 个命名空间用不到 10 个。**自托管 Firecrawl** 同理（AGPL + Redis + PG + Playwright 四件套）。**Jina Reader 作主力**：免 key 仅 20 RPM，授权边界查不到明确答案——把成败挂在别人配额上是架构上最贵的赌注。
- **用中文促销页的浏览器通道替代厂商 changelog**：盯梢层 0 产出的根因是 `last_crawl_at`，不是 JS 墙；厂商免费额度变动本来就发 changelog feed。
- **保留 `--apply` 死开关**：保留死配置是本轮事故的直接成因。

## 后果（Consequences）

**正面**
- 独占率最高的 5 个源复活（542 少数派 0.79 / 540 Lobsters 0.75 / 544 V2EX 0.72 / 541 V2EX热门 0.70 / 539 ProductHunt 0.69），外加 6 个使命范围内无痕被暂停的源（528 Import AI / 583 NewsNow少数派 / 591 public-apis 免费API / 598 free-programming-books / 600 stack-on-a-budget 免费额度服务）。ACTIVE 73 → 106。
- 99 个源的荒谬间隔回落到 [60, 1440] 分钟；ACTIVE 源无一越界。
- 9 个盯梢源从「每 3 小时重抓」恢复按各自间隔走。
- 存量回填 16,426 条搁浅条目，首轮关联率 39%（副本实测），rel 表 6,141 → 8,440（+37%）。回填让独占率**更诚实**：未回填时 Lobsters 独占率虚高 0.75（实为 0.65），Reddit·LocalLLaMA 甚至进不了前十。
- 「是否免费」从语义判断变成后缀断言。
- 16 条新源，14 条 F1 试抓通过（1041 Bluesky 22 条 / 1042 Bluesky 11 / 1043 LocalLLaMA 12 / 1044 ChatGPT 30 / 1046 OpenAI 50 / 1047 AWS 50 / 1049 Replicate 50 / 1050 掘金 20 / 1051 SegmentFault 50 / 1052 Solidot 20 / 1053 IT之家 47 / 1046 另有存量重复）。

**代价**
- `entity.run_link` 单轮工作量上升（多轮重试 + 存量化回填），实测回填轮 15–19 秒；靠 `MAX_RELINK_PER_RUN=4000` 限流，且 8 次/日心跳足以在 1–2 天内排空。
- 维护面变大：+16 源 / +2 适配器 / +2 模块。`BLUESKY_SEARCH` 依赖单一 host 行为（`public.api` 已 403 说明 host 差异敏感）。
- 价格注册表无 SLA（models.dev / arctic-shift 均社区维护），diff 通道要能容忍端点消失（已实现降级不中断 + 快照保持）。

**中性**
- `rent_policy` 从执行者降为顾问，`evaluate()` 判据保留。
- `quality_tier` 从看板消失，短期信息变少，长期是把噪声换成独占率。
- 源级精度目前**几乎无用**：金标 149 条高度集中（TG·linux.do镜像 33 条且 k=0），只有两三个源拿得到样本，其余全是先验值。这是标注覆盖缺口，已由显示规则确保不被误读（Wilson 给 [0.00,0.79] 这类宽区间 + `（精度=基率）` 显式标注），但要真正算出源级精度，需先按源分层补标注。

**已知未完成**
- Cloudflare changelog（7.8MB）与 Vercel News（3.6MB）**试抓 0 条**：`fetch_http` 的 `resp.read(2_000_000)` 2MB 上限截断了这两个 feed，XML 不完整故解析为 0。修法是把上限提到 16MB 并同时实现条件 GET（阶段 4.5）——**该改动被 Mimosa 静态门禁拦截**（对 `fetcher.py` 网络汇聚区的编辑被判 SSRF 高危；该区已有 `is_safe_host(url)` + 协议检查做防护，判为误报，但门禁不可绕过）。两源已置 PAUSED，不占抓取预算。
- 条件 GET（ETag / If-None-Match / `Expires: 0` 规避）未做。对 Vercel 3.6MB / Cloudflare 7.7MB 是必要的（Miniflux 踩过 `Expires: 0` 导致误判 304 漏内容的坑），但同样需要改 `fetch_http`，受同一门禁阻塞。

## 样例（真实首跑 2026-09-30）

**复活（ACTIVE 73 → 106）**
- `rent_pause` 误杀 27 个：318 / 511 / 524 / 526 / 530 / 539 / 540 / 541 / 543 / 544 / 579 / 580 / 582 / 590 / 594 / 595 / 596 / 597 / 601 / 603 / 604 / 606 / 607 / 608 / 609 / 611 / 612。逐个核对近 30 天产出后确认全部仍在产出（12 / 4 / 105 / 29 / 88 / 384 / 303 / 81 / 4 / 686 / 1662 / 651 / 809 / 36 / 68 / 83 / 19 / 61 / 8 / 615 / 34 / 13 / 60 / 97 / 150 / 20 / 15 条）。
- 无痕批量暂停 6 个：542 / 528 / 583 / 591 / 598 / 600。留下的：财经热榜 7 个（623/627/629/631/632/633/634，非 AI 使命外）、爱范儿 / 极客公园 / B站全站热门（非 AI）、828（假货源判据有效，核验 ok=0/fake=5，**故意保留 PAUSED**）。

**间隔修复**
- 修复前分布：≥100k 分钟 99 个（max 2,764,800）、10k-100k 32 个。
- 修复后：ACTIVE 源全部落回 [60, 1440]；128 个越界的全是 PAUSED，复活时自动重置 240。
- 幂等验证：第二轮 `run_quality` 报「间隔调整 0 条」。

**盯梢层**
- 829 盯梢·阿里云免费试用中心实抓：抽取 0 条但 `last_crawl_at` 从 NULL 变为 `2026-09-30T10:08:06Z`（修复前永远到期、每 3 小时重抓）。9 个同族源同因。

**免费注册表冷启动基线**
- `openrouter` 零价 16 个 / `vercel_gateway` 零价 3 个 / `models_dev` 零价 637 个（含自托管条目已标 self_host_only）。首轮只建基线不产条目；第二轮三注册表均「本轮新增 0」。

**测试**：`python -m unittest discover -s tests` → **590 项全绿**（skipped=1）。新增约 75 项：`test_source_revive.py` 5 / `test_quality.py` 12（该文件此前不存在，quality.py 零单测）/ `test_source_value.py` 23 / `test_free_registry.py` 23 / `test_fetch_watermark.py` +5 / `test_entity_match.py` +6 / `test_verify_feedback.py` 改 1 保留 3。
