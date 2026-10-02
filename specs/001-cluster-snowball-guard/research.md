# Phase 0 Research: 簇雪球 + 榜面口径同源

**日期**: 2026-10-01 · **方法**: 全决策在 `data/radar_live.db` 上实测模拟，不靠推理（宪法第二条）
**基线**: rels 7,976（实体 7,177+本轮重连后 7,976）· topics 475 有 summary · 测试基线 643 绿

## R1 雪球进路的精确机理（T000 重放确证，2026-10-01 修订）

**⚠️ 本节修订**：初版 R1 声称「summary 吸收成员正文」——**代码复核证伪**（`entity.py:480` 簇建 summary 本就是标题串联 `"；".join(others)[:500]`）。真实机理经 T000 只读重放（23 个污染成员逐条过现行闸）确证，**23/23 全部仍会挂上**，进路两类：

1. **URL 尾巴充身份（10/23，全部 NodeSeek 帖）**：标题尾巴 `https://www.nodeseek.com/post-xxx` 贡献 `nodeseek`+`post` 两个「身份词」，与既有成员标题里的同类链接尾巴互撞（sc 0.20-0.40）。
2. **厂商单词+讨论套话凑数（13/23，Reddit/论坛 ChatGPT 讨论帖）**：`openai/chatgpt/gpt` 厂商归一后仅一词，配 `anyone/else/got/added/found` 等套话凑够 MIN_INTER=2（sc 0.21-0.39）。

**Decision**：三修堵漏——① tokenize 剥 URL（链接是出处不是内容，出处由 reference_url/rel.source 承载）；② 厂商词不参与 strong 计数（厂商只经金额键 `offer_key` 仲裁与 0.95 强关联生效）；③ `_EN_STOPWORDS` 扩真库实证套话（anyone/else/got/added/found——23 条重放即证据，非拍脑袋）。
**Rationale**：正主无损——62,500 类带金额条目走金额键强关联（0.95）；无金额正主靠 ≥2 非厂商身份词。
**Alternatives considered**: 初版 D1（summary 全量回填为成员标题）——**否决**：前提被证伪，且会误伤 harvest/manual 话题的正当领取路径 summary（判定器输入+榜面展示受损）；「title_discipline 扩到全量条目」——research R2 已否决（断链 11.5%）。

## R2 匹配面收紧方案全被数据否决（关键：避免拍脑袋）

| 方案 | 断链率 | 裁决 |
|---|---|---|
| raw 侧匹配改 title-only（不动话题签名） | **11.5%**（906/7,882） | **否决**：GitHub 登录页「Sign in to GitHub · GitHub」、DigitalOcean「AI-Native Cloud」这类短标题条目身份全在正文 |
| 话题签名改 title-only（不动 raw 侧） | **14.5%** | **否决**：summary 是正当证据面（同一话题另一渠道的标题都在里面） |
| 签名 = title + 成员标题串联（D1） | **3.2%**（252/7,882） | **采纳**：3.2% 中多数本就该按标题纪律断；噪声面从「所有成员正文」缩到「成员标题」 |

**Decision**: D1 —— 断污染源（summary 语义变更），不缩匹配面（raw 侧 full-text 保持，签名仍是 title+summary 但 summary 变干净）。
**Rationale**: 雪球的放大器是「别人的正文」，不是「信号面宽度」。把 summary 换成成员标题后，任何条目的正文只能与**标题级**证据互动，吸引环在物理上不成立。
**Alternatives considered**: 清空 summary（判定器输入变薄 + 榜面失真）；summary 只存首条成员全文（仍是正文面）。

## R3 榜面口径分裂的修复收益（实测）

**Decision**: `_howto_is_real` 改读 `_display_howto`（judge.how 优先）。
**Rationale**: 实测同库 29 条存活：现行准入 11（38%）→ 同源后 16（**55%**）；`alive` 集合不变（0 召回代价），纯口径修复。渲染早就吃 judge.how（ADR 0010 四要素反哺），准入没跟上——注释里写着「保证量的就是展示的」，实测没做到。
**Alternatives considered**: 反向改（渲染退回 welfare_howto）——否决，会让 09-30 日报四要素反哺成果（13/15 有值）退回。

## R4 错站率 36% 的错因拆解（抽样 17/107）

**Decision**: 富化 howto 质量闸加两类噪声识别（新闻导语行、引流广告词），不追求自动「修正错站」。
**Rationale**: 抽样错站 6 例：无关链接 2（#208 Kimi 聊天页、#230 QQ 红包接口）、新闻正文 1（#232 PANews 8月31日消息）、残渣 1（#663 image1920×1872 307KB）、引流广告 1（#664 快跑AI 中转低价开票）、非羊毛回复帖 1（#681）。前五类可在 howto 层判非；第六类是内容问题（判据：非羊毛话题本不该有 howto——由判定器/闸门管）。
**Alternatives considered**: 「错站率=howto 域名 vs 出处域名」的口径本身——保留（渲染与指标同源要求），改为清洗输入而非改口径。

## R5 fetch_http 2MB：外部阻塞，正路留痕

**Decision**: 本 feature 不实现 FR-006 的代码改动；写清改法（`resp.read(2_000_000)` → 16MB + 条件 GET ETag/If-None-Match）+ 验收命令，交用户终端。
**Rationale**: ADR 0012 记录 Mimosa 静态门禁判 fetcher.py 网络汇聚区编辑为 SSRF 高危（误报但不可绕），宪法第五条禁止 `--no-verify`/改 hook/改判定逻辑。宪法第二条精神亦要求：安全门不可绕，走正路。
**Alternatives considered**: 自托管 RSSHub 镜像两源（AGPL+常驻四件套，ADR 0012 已拒）；换小体积镜像源（覆盖度未知、引入新信任面）——记录不采纳。

## R6 核验率 8%：欠账非故障，本轮不动

**Decision**: 不改核验配额（ADR 0005），只记录当前存量欠账（配额 12/日 vs 榜面 200 量级）。
**Rationale**: ADR 0013 合并+纠偏后新增一轮重判需求（实测 23 判/轮），核验需求短期上升；先让 digest 判定前移消化，核验配额调整属独立决策（用户 act 数据为准，ADR 0006 冻结关联）。

## R7 summary 语义变更的下游影响面

**Decision**: summary = 成员标题串联（≤8 条、≤500 字符），判定器输入、榜面「补充」列、搜索通道证据摘要共用此字段——逐一核对不破。
**Rationale**: `wool_judge._work` 输入含 `summary[:400]`——成员标题串联对人可读（「这簇是 62500 补偿」一目了然），不损判定；`digest._topic_urls`/`_visible_topics` 不依赖 summary 内容；`entity._backfill_community_signals` 用 raw_item.community_signal 独立字段。
**Alternatives considered**: 新增 `member_titles` 字段保留原 summary——YAGNI，475 话题的旧 summary 本就是污染，唯一消费者（签名）不需要正文。

## 残留风险与监控
- 断链 3.2% 中若出现「真关联被误断」样本 → 走 `radar.py feedback` 拉回（既有回执通道），不推翻 D1
- 雪球告警阈值 60% 单成员 token 占比为本 feature 提议值，落地后按 doctor 实测校准
