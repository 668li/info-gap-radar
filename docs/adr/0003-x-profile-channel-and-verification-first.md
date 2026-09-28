# ADR 0003：X 登录态只读搜索通道 + 验证优先修复（真值闭环）

- 状态：已接受（2026-09-26，用户指令"开始 x用我的登录态"，AskUserQuestion 确认持久化 profile 方案）
- 关联：README §〇 宪法（§〇.4 膨胀出口、§〇.5 最小披露）、§三 闭环、§八 披露；ADR 0002

## 背景（Context）

2026-09-26 调研员外部核验当日榜单头部 8 条：仅 1 条真实可领，其余死于出处张冠李戴、过期未沉底、估值双口径。用户追问"迭代多次为何一直卡"，反思定论（memory: verification-inversion-bottleneck）：

1. **验证倒挂**：唯一的条目级核实（福利富化）挂在 pipeline 6.5/6 末尾，且硬绑 source_id=750（只有 linux.do 福利板有核实通道），probe 挑战实测成功率 ~1/5；
2. **真值缺失**：近 30 天 act=0，负反馈只降源权不杀条目，死条目下轮榜单照常复活（#672 标题【已结束】却标 ✅）；
3. **平台盲区**：X 是 AI 羊毛线报的活跃层，但搜索引擎不索引（site:x.com 实测 0 结果），站内搜索只能走登录态浏览器。

用户批准修复三步：①真值闭环 ②富化最小改造 ③X 登录态通道。

## 决策（Decision）

**① 真值闭环**：负反馈（已失效/过期/骗局/无关）除降源权外，将 `t_topic.welfare_status='已失效'`（digest 死词闸立即沉 💀）；SKILL.md 自动化契约新增"真值核验"步骤——每轮心跳对榜单头部 ≤10 条做 WebFetch/WebSearch 外部核实，结论走 feedback 中文枚举入库。

**② 富化最小改造（不动 pipeline 阶段顺序）**：
- `select_welfare_topics(source_id=0)` 跨源模式：全库选带出处 URL、未富化、未被反馈杀死的候选，按 est_value > 综合分降序；pipeline 6.5 改 `run(0, 15, False)`（原 `run(750, 5)`）；
- 抓取链升级：批量预取 → probe 单帖（重试 1 次）→ `r.jina.ai` 公开页匿名兜底（复用 fetcher DISCOURSE_JSON 方案；只发 URL 不带任何本地 cookie，宪法 §〇.5）；
- digest `_welfare_mark` 标题过窄死词表（`已领完|已过期|已失效|已结束|名额已满`，去掉裸"结束"防"周末结束前"误伤）。

**③ X 通道（BROWSER_X）**：
- `browser_probe.js` 新增 `xlogin`（有头窗口手动登录一次）与 `xsearch "<query>" [n]`（f=live 最新流，滚动 ≤1 轮，提取 article→JSON）；
- 登录态方案经用户确认：**Playwright `launch_persistent_context('data/x_profile/')`**（cookie+指纹固定同目录，零新依赖）；预留 `X_CDP_ENDPOINT` env 走 `connect_over_cdp`，未来升指纹浏览器（AdsPower/比特）零改动；
- fetcher 新 source_type `BROWSER_X`（搜索词存 `extra_config.search_query`，缺省回退源名；`add-source` 补 `--extra-json` 参数；`FREQ_INTERVAL` 加 `every_12h`=720min 档）；doctor `_KNOWN_CHANNELS` 同步登记；
- 注册 2 个初始搜索源（「AI 免费 额度」「免费 token 线报」）+ 1 个 TG 线报频道（我爱白嫖 t.me/s/anranbp，2026-09-26 搜索层白捡）。

## 拒绝的替代方案（Rejected）

- **抖音通道**：video 原生（正文需 ASR）+ 最重反爬，单位工程量收益低于 TG/X，不做；
- **重排 pipeline（富化挪到评分前）**：候选选择依赖综合分，改动面大，违背最小改造约束；先跨源+提量验证收益再议；
- **X 无登录抓取（nitter/搜索引擎）**：nitter 已死、搜索引擎不索引 X，实测不可行；
- **storageState 单文件方案**（照搬 linux.do）：指纹每次新建不一致，X 反自动化比 linux.do 严，风险高——用户点名要持久化 profile。

## 后果（Consequences）

- 正面：真值反馈从此能杀死条目（反馈→榜单的闭环补全）；核实通道从单源 5 条/轮 → 全库 15 条/轮且有 jina 兜底；标题死词沉底根治"源头宣判仍上榜"；X/TG 扩源覆盖线报平台盲区。
- 代价：X 登录态有封号风险（低频+只读缓解，锁号损失=随时重开的 profile）；jina 兜底引入第三方中转（仅公开 URL、零凭据）；富化耗时上限上升（15 条 × 双通道）。
- 风险与缓解：X 风控限流 → probe 检测 Rate limit/登录墙如实失败不重试，频率红线 720min；登录态泄露 → `.gitignore` 扩为 `data/browser_state*.json` + `data/x_profile/`（原单文件名条目会漏掉新 state 文件，本 ADR 修复）；README §八 披露段同步更新。

## 验收记录（2026-09-26）

- 全库 unittest 237 绿（新增 test_welfare_enrich_select 4 用例、test_feedback_cooldown 沉底断言、test_digest_rules 标题死词 5 用例）；
- 富化跨源冒烟与 X 真实抓取见当日会话报告。
