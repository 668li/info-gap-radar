# ADR 0015：信源侦察循环——引擎侧主动觅食（source_scout）

日期：2026-10-02 · 状态：已采纳并实测验收

## 背景与问题

2026-10-02 用户定调：本项目的 27 个信源**全部是人肉喂入**的，引擎只有"消化系统"
没有"觅食能力"。要把它变成可迁移到任何信息差领域（教育是第一个验收域）的处理器，
核心缺口不是词表也不是评分，而是：**给定一个领域名词，引擎自己找数据源、自己
验证能抓、自己接入**。时效性/广泛性/精确性三关全部卡在源层。

具体三缺口（2026-10-02 代码考古定案）：

1. **候选只来自已抓内容的外链**（discovery.py 雪球式）——已有 27 源不外链教育站，
   教育源永远不会出现，新领域冷启动为零。
2. **查询词手册固定**（watchlist.json 固定 30 词）——教育域的查询词一个都没有。
3. **搜索靠 agent 人肉跑**（search-layer-runbook 是写给自动化会话的剧本）——引擎
   自身不执行搜索。

## 决策

新增 `scripts/source_scout.py` + `radar.py scout` 子命令，五步循环：

```
seed(确定性查询生成) → search(四通道) → domain(聚合层评分) → probe(feed实证) → admit(候选入池)
```

### 决策① 搜索通道选型（2026-10-02 本机实测）

| 通道 | 实测 | 角色 |
|---|---|---|
| Google News RSS（`news.google.com/rss/search`） | 200 OK 标准 RSS | **主通道**。每条 `<source url>` 直给原始站域名——MediaRank（KDD 2019）法的核心：搜索结果的源域名=候选池 |
| Bing News RSS（`format=rss`） | 200 OK | 备份 |
| Bing 网页版（b_algo + `u=a1` base64url 解码） | 200 可解析 | 末位 |
| DDG html/lite | **双 202 反爬** | 弃用 |
| GitHub API（无认证 10 次/分，封顶 5 查询） | 200 | 清单仓库/OPML 挖矿 |

外部调研对齐：Miniflux 的 feed 发现纪律（**解析出 0 条目不算验证通过**）、
open-news 的多通道降级架构、MediaRank 的候选域法。

### 决策② 域名聚合层评分（首轮实测教训换来的）

领域命中在**域名聚合层**计算（kw_hits=该域名命中领域词的结果条数，
n_hits=被引条数），按 (kw_hits, n_hits) 排序花 probe 预算——**不依赖 DB 状态**。
首轮实测干跑时 DB 全 0，排序退化成字母序，probe 预算全喂 shields.io 徽章站；
聚合层评分修复后，`hub.baai.ac.cn`/`zqb.cyol.com`/`news.sciencenet.cn` 等
真教育域立即浮顶。

配套三重过滤：`SCOUT_NOISE_RE`（徽章/CDN/邀请链域，首轮实测 shields.io/
codecov 淹没机会链接）→ `discovery.AD_BLACKLIST` → 已登记注册域；
GitHub README 挖矿加**机会语境行过滤**（`README_LINE_CTX_RE`，无语境行不挖）
并支持 OPML `xmlUrl` 直出。

### 决策③ 「查询即信源」接入形态（教育域实证）

新闻门户站大多无根路径 feed（zqb.cyol.com 等实测 no_feed），但 **Google News
查询 RSS 本身就是标准 RSS**。领域接入的正确形态不是逐站找 feed，而是把
"领域×关键词"的查询订阅注册为信源。教育域首批两条：

```
id=1161 GNews·奖学金订阅(scout)   → signal_only
id=1162 GNews·竞赛保研订阅(scout) → signal_only
```

### 决策④ 侦察只入池，绝不自动转正

scout 只写 `t_source_candidate`（origin JSON 留全证据链：通道/查询/URL/标题/
probe 结果），转正闸门不动——跨域新源由人拍板 `add-source --channel scout`。
与 ADR 0008 试抓纪律、宪法 §八 ToS 审慎一致：**自动化只做可验证的事，
不可验证的判断留给人工**。

## 验收证据（2026-10-02 实测）

1. 干跑发现：150 原始命中 → 53 新域名，真教育域浮顶（智源社区 16 命中、
   中青报 9、科学网、澳门政府奖学金公告）；scout 与既有雪球通道交叉印证
   同一源（mittrchina.com 被引 47 次）。
2. 真落库：49 候选带完整证据链入 `t_source_candidate`。
3. **真抓捕获：注册 2 条查询源 → scan 实抓 78 条教育域条目入库**
   （源 1161 抽 50 条、1162 抽 28 条；罗德奖学金/保研/ACM 等），
   走与羊毛 27 源完全相同的采集管线（fetch→parse_feed→水位线→raw）。
4. 测试：31 个 scout 测试 + 全仓 704 回归全绿；零第三方依赖（fetch 全走
   已审计的 `fetcher.fetch_http`；News RSS 用正则解析，**不引 ElementTree**
   ——XML 实体炸弹面归零，Mimosa 审计通过）。

## 后果与边界

- **换领域成本**：从"重写引擎"降为"`scout --topic X --keywords ...` 一条命令
  + 人工复核候选"。
- 已知局限：中文查询会混入海外中文媒体（malaysiakini 实测 16 命中但相关性 0），
  后续可加域级 locale 先验；门户站无 feed 的可改用 query-feed 形态覆盖。
- 心跳集成未做：scout 每轮烧搜索配额，是否定期化（如每日 1 次）留待观察
  候选池质量后再定（ADR 0012 调度纪律同款审慎）。
- 领域词表仍焊在查询模板常量里——profile 化外置（ADR 0014 未竟事项）是
  下一步，本 ADR 不碰。
