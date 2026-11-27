# ADR 0018：导航即信源——导航站元信源与目录抽取泛化通道

日期：2026-10-03 · 状态：已采纳并实测验收（首站 nav.edumails.cn 全链路落地）
前置：[ADR 0015](0015-source-scout-discovery-loop.md)（侦察只入池不转正）/ [ADR 0008](0008-source-intake-internalization.md)（试抓/信号源/间隔自适应）/ [ADR 0012](0012-source-scheduling-and-structural-expansion.md)（结构性扩源与 external_links→候选池钩子）

## 背景（Context）

2026-10-03 用户定调：每次扩源都是**用户自己找数据源**，这是主动性缺失的直接症状。
优惠导航站（学生优惠/羊毛目录站）是「发现器的发现器」——一个站就把几十上百个
优惠官方入口按分类组织好了（nav.edumails.cn 实测全站 187 条目、17 个分类）。
此前引擎对这类站无专门通道：HTML_LIST 会把导航站当普通页抽链接（锚文本即条目名
这条最有价值的信号被丢掉，且详情页「相关推荐」的广告店铺外链会混进候选池）。
本 ADR 把「吃掉一个导航站」变成引擎常备动作，形成闭环：
**导航站 → 候选池（origin 带来源+分类）→ ADR 0008 试抓 → `candidates list`
人工复核 → `candidates promote` 拍板转正**。今后任何导航站，引擎自己吃。

## 决策（Decision）

1. **泛化抽取器 `scripts/nav_directory.py`**（不写死任何站点）：解析 WebStack/
   OneNav 系导航主题的通用模板模式——条目卡 `<a href=站内详情页 data-url=站外
   优惠直链 title=条目名>`、分类标题 `<h4 class~tab-title|ax-header>`、详情页
   `div.site-go` 主链。输出 `[条目名, 详情页URL, 分类, 优惠外链]`。两条实测纪律：
   ① 抽取点**只认 data-url / site-go 主链，绝不盲抓全页外链**（实测 nav.edumails.cn
   详情页侧栏混入 edumailshop.com 广告店铺）；② 脏数据如实跳过不猜测性修复
   （实测 #382 `data-url='ttps://...'` 缺 h、#117 `data-url=''`——跳过即正确，
   其中 #382 本就是 edu 邮箱售卖条目）。分类页按 WordPress 通用 `/page/N/`
   翻页到空/404 即止。条目名级风险（成品号/账号售卖，RISK_NAME_RE）在 parse
   层即剔除。抓取一律走 `fetcher.fetch_http`（scheme 白名单 + is_safe_host
   解析级 SSRF 拦截，本模块零裸 urlopen）；解析层另有字符串级 SSRF 第一道
   （拒 IP 字面量/localhost 优惠链）。CLI：`python scripts/nav_directory.py
   --url <导航站> [--category-url 名=URL ...] [--ingest] [--exclude-domain ...]
   [--exclude-category ...]`。

2. **fetcher NAV_DIRECTORY 适配器**：`parse_nav_directory_items`（条目落
   t_raw_item，url=站外优惠直链保证出处闸口径，extra 带详情页与分类供复核溯源）
   + `_crawl_source` elif 分支（external_links=条目外链 → run_scan 批末既有
   `discovery.record_candidate_batch` 钩子自动入候选池，fetcher.py:2160-2169，
   锚文本供信号词命中）+ STRUCT_HASH_TYPES 成员（结构指纹突变检测覆盖）+
   `migrate.TYPE_MAP["nav_directory"]`。分支内零 commit——ADR 0008 试抓回滚
   语义保持成立（实测：`scan --source-id 1167 --dry-run` → DRY-OK 161 条，库零残留）。

3. **候选入池走 `ingest_entries`（证据链精确到分类）**：逐条经既有
   `discovery.record_candidate` 三重闸（AD_BLACKLIST / 已登记注册域归并 / 候选池
   内注册域归并），origin 证据 = `{"via": "nav_directory", "site", "category",
   "detail_url", "entry"}`——满足「evidence 标注来源=导航目录+分类」。站点侦察
   标出的风险走两层显式排除（exclude_domains：edumail.vip / edumailshop.com /
   chatgpt.yxflow.xyz 返佣镜像；exclude_categories：「邮箱推荐」整类拉黑）。
   大批量入池写 t_audit_log（action=nav_directory_ingest）。

4. **scout probe 目录页探测钩子（半自动）**：`_probe_domain` 遇 no_feed 域名时
   抓一次首页，`detect_directory_page`（跨域优惠域名数 ≥20 且命中羊毛语境
   WOOL_CONTEXT_RE）命中 → 目录外链批量入候选池（origin.via=scout_directory_page，
   report 计 directory_pages_found / directory_pool_new）。**元信源本身不自动
   注册**——「probe 遇目录页 → 自动 add-source」跨了 ADR 0015 纪律④（侦察只入池
   不转正）的边界，留作下一步由用户拍板（见 Rejected②）。

5. **首站接入实测（2026-10-03，nav.edumails.cn）**：全量抓取 18+12 页 0 失败，
   185/187 条目（与 wp-sitemap-posts-sites-1.xml 交叉验证，差集=上述 2 条源站
   数据缺失条目）；入池 169 拟入域名 → **新候选 138 / 重复 31**，风险剔除 4 条目
   （成品号×3 + 返佣镜像×1）；注册元信源 id=1167（seed-sources 路径，NAV_DIRECTORY，
   daily/240min，**signal_only**，留痕 t_audit_log source_participation）；试抓
   DRY-OK 161 条零残留；对信号命中最高的 3 个 AI 相关新候选零残留试抓（临时源行
   随事务回滚，不构成转正）：wisprflow.ai=31 条 / dify.ai=31 条（含 /education）/
   meshy.ai=31 条（含 /education、/fellowship）——三站均可抓但均无 RSS feed，
   HTML_LIST 形态抽到的多为站内页链接，转正价值待 `candidates list` 人工复核。

## 拒绝的替代方案（Rejected）

- **盲抓全页外链**：详情页「相关推荐」混广告店铺（实测教训），会把成品号店铺
  灌进候选池污染转正闸。只认 data-url / site-go 主链。
- **probe 遇目录页自动注册元信源（INSERT t_source）**：与 ADR 0015 纪律④
  「绝不自动转正进 t_source」直接冲突；修订纪律属架构决策，需用户拍板。本次只做
  批量入池（半自动），注册动作仍人工：`add-source --type nav_directory` 或
  seed-sources。下一步若拍板放开，钩子挂点在 run_scout 的 directory_pages 分支。
- **写死 edumails.cn 的解析**：泛化失败。抽取器只依赖 WebStack/OneNav 主题模式
  （中文导航站生态广泛复用），换站只改调用参数。
- **猜测性修复脏 data-url**（'ttps://' 补 h）：抽取器不该猜——补错了就是把风险
  条目（#382 成品号）放进候选池。如实跳过 + 覆盖率如实报告（185/187）。
- **注册源默认抓全部分类页**：_crawl_source 是单页 fetch 后解析的结构，多页
  抓取需特例形态（free_registry_crawl 式），本次不扩栈。NAV_DIRECTORY 源每轮抓
  biz_url 单页=首页（161 条露出），增量覆盖受首页露出限制——权威全量/增量走
  `nav_directory.py --ingest` 工具路径或 sitemap diff（见 Consequences）。

## 后果（Consequences）

- 正面：主动性缺口闭合——用户给一个导航站 URL（甚至只是 scout 搜到一个 no_feed
  域名），引擎自己抽取、自己入池、自己试抓、自己留证；人工只剩 `candidates list`
  复核拍板。首站一次入池 138 个新候选（其中 AI 相关 31 个），是 ADR 0015 以来
  单动作最大增量。
- 代价：①注册元信源每轮只抓首页，22 条非首页露出条目靠工具路径补全；权威增量
  应改吃 wp-sitemap-posts-sites-1.xml 的 loc/lastmod diff（站点实测 187/187 带
  lastmod，一次请求全量增量）——下一步接入 FREE_REGISTRY 式 diff 通道。
  ② 导航站条目是「优惠入口目录」不是「羊毛线报流」，产出以候选池与证据为主，
  t_raw_item 条目多为常青页（无时效），signal_only 参与模式避免其占主榜席。
  ③ RISK_NAME_RE 是词表级防御，新灰产话术（「包售后」「学生认证代办」变体）
  可能漏网——兜底依赖 candidates 复核与 AD_BLACKLIST。
- 中性：词表闸/判定器口径零改动；ADR 0015 纪律④原样保留；候选池 origin 证据链
  新增 via=nav_directory / scout_directory_page 两种形态，`candidates list` 可审。
