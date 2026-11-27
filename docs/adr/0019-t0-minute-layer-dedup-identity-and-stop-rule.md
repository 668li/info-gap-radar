# ADR 0019：T0 分钟层 + 去重双键 + 停机条件

- 状态：已接受并落地（2026-10-04，真库实测 + 双轮 GitHub 调研）
- 关联：ADR 0012（信源调度去伪信号化，基准锚）、ADR 0018（导航即信源）、ADR 0016（LLMJudgeGate）；新增 `scripts/tg_watch.py`、`scripts/urlnorm.py`、`scripts/scheduled_watch.ps1`、`scripts/install_watch_task.ps1`，改 `scripts/db.py`、`scripts/fetcher.py`、`scripts/quality.py`、`scripts/radar.py`
- 判决来源：`data/radar_live.db` 实测 37,762 raw_item / 314 源；两轮 GitHub 调研（TG 实时化、零依赖 feed 桥接）

## 背景（Context）

这一轮不是从功能缺口起头，是从**用户提出的元问题**起头：「我对你这个项目已经优化很多次了，每次都能找到新问题，我觉得无能为力……从刚开始的架构设计就有问题。」

这个抱怨是对的，而且可以被量化。2026-10-04 对真库做了一次归因测量：

| 事实 | 数字 | 出处 |
|---|---|---|
| 羊毛条目来自哪类源 | TELEGRAM_WEB 131 条（avg 延迟 2.9h）/ DISCOURSE 37（14.1h）/ 社区 API 42；**15 个官网盯梢源全历史 0 条** | `t_wool_judge` × `t_topic_source_rel` × `t_raw_item` |
| 官方源延迟有多差 | ATOM 2 条 avg **420h**、BLUESKY 1 条 150h、HF_MODELS 1 条 122h | 同上 |
| 产出集中度 | 近 7 天 ACTIVE 源入库 21,049 条，**top10 占 58%**；微博热搜 1,128 条、今日热榜 1,123 条 | `t_raw_item` group by source_id |
| TG 到货延迟 | avg 2.9h ≈ **恰好一个 3 小时轮询周期** | `published_at` vs `fetched_at` |
| 判定器状态 | 9/30 判 393 条（中 48 真羊毛）→ 10/01 起每天 9~16 条、0~2 命中 | `t_wool_judge` 按天 |

**「2.9h ≈ 一个轮询周期」这一行是全篇的支点**：它说明延迟不是协议问题、不是源质量问题，**是抓取节奏被心跳间隔锁死**。3 小时一轮意味着任何发布后 3 小时内出现又消失的线报，永久不可见。

**第二个支点是判定器停摆**：DeepSeek 自 2026-10-02 起 402 余额耗尽，注册表里 `internai` 与 `stepfun` 无 key，`DEFAULT_ORDER` 三个 provider 全不可用。所以最近几天「抓了但没人判」，日报是空的。这不是新 bug，是一个根因制造出的下游假象——**它解释了为什么过去几轮「每轮都能找到新问题」：很多「新问题」是同一个欠费的下游表现。**

## GitHub 调研：为什么不上 MTProto

两轮调研（TG 实时化 / 零依赖 feed 桥接），均实际打开仓库核验 star、最后提交与许可证：

| 项目 | star | 最后提交 | 许可证 | 结论 |
|---|---|---|---|---|
| Telethon | 12.1k | **2026-02 已归档** | MIT | 否决：唯一成熟的 Python MTProto 库已归档 |
| Kurigram（Pyrogram fork） | 834 | 2026-09 | LGPL-3.0 | 否决：star 量级不足以托付单点依赖 |
| Pyrogram 官方 / GramJS | — | 均已归档停更 | — | 否决 |
| Nitter | 14.5k | 2026-09 归档 | AGPL | 否决：2026-08 收 X 律师函，公共实例停摆 |
| snscrape | 5.5k | **2023-11 停更** | GPL | 否决 |
| RSSHub | 46.4k | 活跃 | **AGPL-3.0** | 否决：Node+Docker 常驻；**实测其 telegram 路由无 `before=` 翻页、不取 data-post、无编辑检测，比本仓现有实现更简陋**；ADR 0012 已否决过一次 |
| rss-bridge TelegramBridge | 9.3k | 2026-10 | **Unlicense** | 唯一可自由移植者，但其做的事（翻页 + permalink GUID）本仓已实现 |
| changedetection.io | 32.9k | 活跃 | Apache-2.0 | 否决：80+ 直接依赖，与 15 个 0 产出源完全不成比例 |

结论：**在 stdlib-only 约束下，现成轮子的完成度低于本仓现有实现**。调研最有价值的产出不是某个项目，而是三条可直接落地的设计（见下）。

## 决策（Decision）

### 阶段 1 · T0 分钟层（新增 `scripts/tg_watch.py`）

1. **不做常驻进程**。Windows 计划任务的最小重复间隔是 1 分钟——官方 `RepetitionPattern.Interval` 明写 "the minimum time allowed is 1 minute"，`schtasks /create /sc minute /mo` 有效范围 1–1439。故 `InfoGapRadarWatch` 任务每 2 分钟唤醒跑一轮几秒的增量轮询：崩溃自愈、无常驻进程可维护（本仓全仓原本无守护进程，不新增这个运维面）。
2. **一行抓取逻辑都不重写**：`tg_watch.watch_once` 复用 `fetcher.crawl_source` 全链路——`parse_telegram_web` / `telegram_web_backfill` / `t_fetch_watermark` / `_store_items` / `fetch_http` 内建按域节流。新代码只负责三件事：选源、间隔节流、失败退避。
3. **T0 名单由证据选出，不拍脑袋**：`seed_t0` 按 `admit=1` 真羊毛归属数排序、近 7 天产出兜底，从 18 个 TG 源里选出 10 个。首日实测排名 827 TG·白嫖|情报推送（101 条真羊毛归属）、828 TG·linux.do镜像（20）、1054 二庆（6）——与诊断阶段「羊毛产在人工策展频道」的判断完全吻合。
4. **失败退避复用既有字段**：`effective = 1min × 2^min(consecutive_fail_count, 3)`，连败达 10 次本层不再抓（重活交回 3h 心跳的死亡熔断）。不新增 schema。
5. **按源间隔 1 分钟 < 任务唤醒 2 分钟**，是实测修正：首夜日志显示唤醒间隔有抖动（1.7~2.0 分钟交替），若按源间隔也设 2 分钟，则约一半轮次因「距上次 1.7min < 间隔 2min」整轮空转，有效节奏退化成 4 分钟。
6. `Register-ScheduledTask` 的 S4U 形态需管理员权限（实测 `0x80070005` 拒绝访问），故 `install_watch_task.ps1` 走 `schtasks /create /ru <当前用户>`（交互式登录态，锁屏仍算已登录），并保留提权后的 cmdlet 分支。

**实测验收（2026-10-04 首夜）**：首轮 10 源全成功、入库 383 条（3 小时积压一次补齐）。稳态对照（同一条 SQL，只换时间窗）：

| 口径 | n | 中位延迟 | p90 | 最大 |
|---|---|---|---|---|
| 改造前全部 TELEGRAM_WEB 条目 | 6,051 | **72 min** | **358 min** | — |
| T0 分钟层最近 10 分钟入库 | 14 | **1.7 min** | **2.3 min** | 3.6 min |

停机条件第 1 条（p90 < 10 分钟）达成，**实测 100% 落在 10 分钟内**。计划任务自主触发实测：23:30 / 23:32 / 23:34 / 23:36 / 23:38 连续 exit=0；把按源间隔从 2 分钟降到 1 分钟后（23:42 起）每轮都推进，不再有空转轮。

> 测量口径提醒（留给下一个人）：`t_raw_item` 的插入顺序是「页面顺序 = 时间倒序」，所以补抓批次里 **id 大的反而是最旧的条目**。用 `ORDER BY id DESC` 取样会测到补抓积压而不是稳态延迟——本轮第一次测量就踩了这个坑（测出 52 分钟，与逐行数据矛盾）。稳态延迟必须按 `fetched_at` 时间窗取，或直接看最近 id 段。

### 阶段 2 · 去重双键（新增 `scripts/urlnorm.py`）

`content_hash = sha256(title|link)` 有三个结构性硬伤：标题改写即重复入库；链接挂 `utm_*`/`fbclid` 即重复入库；**消息被编辑完全不可见**。

拆两列（借鉴 Miniflux「主键不掺标题 + 剥追踪参数」与 FreshRSS「内容指纹排除 date」的源码做法，两者均可零依赖移植）：

- `link_key = sha256(canonical_url(url))` —— 幂等主键
- `content_fp = sha256(title + 正文)` —— 内容指纹，**排除一切时间戳**

行为：同 `link_key` 再次出现即「已见过」；指纹不同 = 被编辑 → **UPDATE 原行 + 写 `t_audit_log(action='raw_item_edit')`，不产生第二条**。

7. **`canonical_url` 保留 fragment**（实现期修正）。首版按常规做法剥掉 fragment，实测立刻暴露危险：论坛 `.../t/topic/112199#post_5` 与 `#post_6` 是两条不同楼层消息，剥 fragment 后后者被当成前者的「编辑」而**覆盖原行**。宁可留一条 junk 行交给话题层聚类，也不能改写已有内容。
8. **回填只补键不删行**：`radar.py dedup-backfill` 分批回填（真库 38,163 行 / 8 批），存量重复行的合并留给话题层——在这一层擅自合并等于替用户做不可逆决定（宪法第三条）。
9. 跨源同链接同标题**仍被合并**，这是 `UNIQUE(profile_id, content_hash)` 的既有语义，本层不改（互证计数依赖的是不同标题的跨源条目）。

实测：按 fragment 修正后的真实收益是 **344 个重复组 / 403 行冗余**（首版误算为 787 组 / 2100 行，多出来的是被错误折叠的楼层与 TOC 锚点）。按正确口径，403 行是旧哈希完全漏掉的真重复，占全库 1.06%。

### 阶段 3 · 分层调频（不删源）

`t_source.extra_config.tier ∈ {T0, T1, T2}`，`quality.resolve_base_interval` 改为**分层优先于 frequency 锚**：T0/T1 = 60 分钟、T2 = 1440 分钟。T0 与 T1 同值不是偷懒——T0 的分钟节奏由独立间隔驱动，60 只是分钟层停摆时的兜底。

10. `seed_t2` 只认 `hotlist` 频道类型与 `TOHUB`/`REBANG` 源类型，**不认 `aggregator_deal`**：后者覆盖 TG「限免/免费AI」频道，是羊毛正相关源，降到 1440 分钟属误伤（首版判据过宽，预览时误选 611/612，修正后入选 5 源：579 今日热榜 / 624 / 635 雪球 / 1059 NodeSeek / 1061 魔搭）。
11. 只调频不删源（2026-10-04 用户拍板）：删源是不可逆降权，在金标只有 6 条正例的规模下没有统计依据（ADR 0012 已定：能做的只有降频）。

### 阶段 4 · 停机条件（治「每轮都有新问题」）

发现类系统没有「抓全了」的真值——你永远不知道漏了什么，所以**问题清单在结构上无限长**，任何一轮审计都必然有产出。这是游戏定义问题，不是执行力问题。解法不是继续修，是先定义什么叫够好：

1. T0 到货延迟 **p90 < 10 分钟**
2. 判定器**连续 7 日无 402**，单日判定量 ≥ 300
3. `gate-eval --judge` 精度 **P ≥ 80 / R ≥ 70**（金标上量）
4. **act 记账 30 天 ≥ 10 条**（真实消费条数，唯一无法自欺的指标）

四条同时满足即**冻结优化轮**，只做维护。此后新问题只进 backlog，不触发新一轮架构改造。

## 后果（Consequences）

**正面**
- 时效：TG 羊毛条目 2.9h → 约 1.2 分钟（实测，非估计）
- 判定器断层的根因已定位到「三家 provider 全不可用」这一具体事实，其中 internai/stepfun 是**缺 key**（去平台免费取），deepseek 是 **402**（充值）——两条不同的解法
- 去重：403 行真重复被识别，编辑过的消息从此可见（`t_audit_log.raw_item_edit`）
- 抓取预算：T2 五源从 240 分钟降到 1440 分钟，腾出的配额给 T0

**代价**
- 新增两个常驻面：计划任务 `InfoGapRadarWatch`（每 2 分钟）与日志 `reports/watch_task.log`
- 双键多两次索引查询/条目（T0 轮次 300 条量级，实测无感）
- `extra_config.tier` 是一个新的语义层，未来改分层口径要同时看 `tg_watch` 与 `quality`

**时效口径（2026-10-06 诊断补记）**
- **停机条件①（p90 < 10 分钟）仅在机器开机时段内成立。** 2026-10-05 实测：Kernel-Power 睡眠 12.7h + 重启 2.7h 造成 T0 watch 空窗 967min、heartbeat 空窗 36.2h，事件逐分钟吻合；watch 恢复后 5 分钟内一轮回捞 425 条积压——断档是电源事件，**不是抓取代码回归**，下一轮不得把空窗误诊为代码问题。
- 对策与显式退化：`install_heartbeat_task.ps1` / `install_watch_task.ps1` 注册参数加 **WakeToRun**（watch 侧 `-NoWake` 可退出——该任务每 2 分钟触发，唤醒生效即等效「不睡眠」，是否让机器夜间真睡属用户电源策略决策）；`powercfg /waketimers` 验证，硬件/BIOS/电源计划不支持唤醒计时器时走退化方案 = **接受空窗 + 开机即回捞**（补偿机制实测有效）。T1 官方层维持不升频：WEB_PAGE_WATCH 全历史 0 产出（本文阶段 3 已实测），升频无证据支撑。
- 主跑撞锁：主跑 pipeline 分钟级长写事务会让 2 分钟 watch 轮撞 `database is locked`（2026-10-05 诊断 6/239 轮，busy_timeout=60s 仍不够）——`tg_watch.watch_once` 已加撞锁原地等待重试一次；scan 批末对失败源做一轮定向重试 + 成功率 <50% WARN（10-03 14:30 批 ok=13/fail=72，该 3h 窗近全漏的教训）。
- 延迟度量盲区收口：`published_at` 缺失的条目（全库 37.3%，TOHUB/REBANG/HTML_LIST 等整类 100% 缺失）自 2026-10-06 起入库时回填 `published_at=fetched_at` 并打 `extra.published_estimated=true` 标；**延迟分布统计必须排除这些行**（`json_extract(extra,'$.published_estimated') IS NULL`），否则热榜/聚合类以 0min 假象拉低统计。历史行用 `radar.py published-backfill` 分批回填（空闲窗分批跑，避免与心跳抢写锁）。

**已知未完成 / 新发现**
- **TOC 爬虫缺陷（新发现，未修）**：`cloud.google.com/free/docs/gcp-free-tier/#compute` 一类锚点链接被抓成 31 行同标题条目（源 459）、论坛楼层被重复入库 20 次（源 988）。这是**采集适配器**的缺陷，不是去重层的——去重层掩盖它等于藏问题。该修 adapter，本轮不动。
- **源分类脏数据**：源 374「微博热搜」被标为 `RSS/github_signal`，不匹配任何 T2 判据，故未被降频（7 天仍灌 1,128 条无关条目）。分类修正属数据订正，本轮不动。
- **X 通道**：Nitter 关停、snscrape 停更，现有 `BROWSER_X` 通道实测 3 条真羊毛 / avg 10.4h 延迟。实时化暂无可行路径，维持现状。
- **判定器仍停摆**：Phase 0 卡在凭证上（internai/stepfun 取 key 或 deepseek 充值）。恢复后**必须重跑 `gate-eval --judge`**——换模型等于换尺子，沿用 9/30 的 P100/R66.7 是自欺。

## 停机条件（第 4 条已挂 README §六.8）

本 ADR 的四条停机条件已写进 [README §六](../../README.md) 作为自主迭代规则的第 8 条，与「全绿才能收工」并列。含义：**从本 ADR 起，允许宣布「做完了」。**