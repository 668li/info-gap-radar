# 🐑 AI 羊毛雷达 · info-gap-radar

[English](README_EN.md) | 中文

> **每天自动替你把全网的 AI 羊毛挖出来——免费 token、免费额度、限时福利、内测名额。只回答一个问题：「今天有什么 AI 羊毛值得花 5 分钟去薅？」**

**零第三方 Python 依赖**（stdlib + SQLite）· 本地部署 · 数据不出本机 · 单文件榜单交付

|[示例产出](docs/examples/sample-digest.md)|[架构](#-工作原理)|[快速上手](#-快速上手)|[为什么不自己刷榜单](#-为什么不自己刷榜单)|[合规披露](#-抓取与合规披露)|
|---|---|---|---|---|

## 这是什么

一个**自主运行的信息差雷达**：多源采集（Telegram 线报 / linux.do 羊毛板 / V2EX / Reddit / GitHub awesome 仓库 / 官方活动页盯梢 / AI 搜索员）→ 羊毛纯度闸门 → 价值估值 → 每天一份**全量羊毛榜**。每条羊毛带三态标注（✅可领 / ⏳待确认 / 💀已失效）、¥ 估值、领取路径、截止时间。

它和你收藏夹里的羊毛频道区别只有一条：**每一条都回答「现在还能不能领、怎么领、值多少钱」，并且可以被你证伪**。

```markdown
## 🔥 今日最值得
1. #176 [硅基流动：9B以下模型永久免费+学生认证送50元] — 估¥500 · 截止 2026/9/30
   领取：活动中心 → 领取页面 · 薅到了？`python scripts/radar.py digest --did 176`
```

**四件别人没做的事**（也是这个项目存在的理由）：

| 机制 | 一句话 | 为什么重要 |
|---|---|---|
| **真值锚点** | 每条羊毛带 `last_verified_at`，核验走「与存储值差分对比，变了才写」 | awesome 清单的条目腐烂问题（free-for.dev 靠 1600+ 人肉 PR 救）在这里是数据模型问题，不是人力问题 |
| **行动级反馈飞轮** | `digest --did N` 记录你真实薅到的每一条；负反馈自动沉底条目+降权信源+冷却源 | 全网羊毛工具都停在「推送」，没有工具知道「你真的领了没有」 |
| **影子筛选层** | 新排序规则先影子跑（只记录不投递），≥7 天观察期对比报告，由人拍板转正 | 「英文羊毛静默丢弃半年」这类事故在结构上不可能再发生 |
| **反自欺工程** | 「验证通过」必须附外部对照（真库数字/实抓页面/测试断言）；审计日志逐动作落库 | 爬虫项目最大的敌人是「看起来在跑」——本项目的每一条数据都能回答「你从哪来的」 |

## 🚀 快速上手

```bash
git clone https://github.com/<user>/info-gap-radar.git
cd info-gap-radar
python scripts/radar.py init          # 建 SQLite 库（全量表结构）
python scripts/radar.py seed-sources  # 种入公开信源（references/sources.json）
python scripts/radar.py pipeline      # 采集→实体化→评分→质量闸门
python scripts/radar.py digest        # 🐑 生成今日羊毛榜（reports/ 下 markdown）
```

要求：**Python ≥ 3.10，无 pip 依赖**。被墙源（TG/Reddit）需自备代理并设 `RADAR_PROXY=http://127.0.0.1:7897`。

**可选进阶**（默认不开，文档如实标注）：

- **浏览器通道**（linux.do 福利板登录态、X 只读搜索）：Node.js + `npm i playwright` + `node scripts/browser_probe.js xlogin`（手动登录一次）。不装也能跑——多数条目来自无需登录的公开源。
- **自动化心跳**：把 `pipeline → digest` 挂 crontab/任务计划。**Windows 一条命令**（注册每 3 小时计划任务，自判每日主跑/快速扫，错过可补跑）：

  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_heartbeat_task.ps1
  # 卸载：Unregister-ScheduledTask -TaskName InfoGapRadarHeartbeat -Confirm:$false
  ```

  运行日志在 `reports/heartbeat_task.log`。AI 自译/搜索层/盯梢报警处置依赖 AI agent 配合（本项目由 ZCode 自动化承担）。
- **AI 搜索员**（prospect/frontier 搜索空间自增殖）：依赖 AI agent 配合执行，属「可选进阶」，开箱只含引擎与契约。

## ⚙️ 工作原理

```mermaid
flowchart LR
    subgraph SOURCES[多源采集 fetcher]
        TG[TG 线报<br/>web 预览]
        LD[linux.do 福利板<br/>登录态只读]
        GH[GitHub awesome<br/>commits 盯梢]
        RD[Reddit / V2EX<br/>公开 JSON]
        WP[官方活动页<br/>基线指纹]
        AS[AI 搜索员<br/>可选]
    end
    SOURCES --> RAW[(t_raw_item<br/>content_hash 去重)]
    RAW --> ENT[实体聚合<br/>多源同事件合并]
    ENT --> GATE{羊毛纯度闸门 guards}
    GATE -->|硬拒| X[游戏/课程/风险/生活噪声]
    GATE -->|收| SHADOW[影子筛选层<br/>BM25 三段路由<br/>只记录不投递]
    SHADOW --> SCORE[羊毛价值分<br/>¥估值锚见 references/value_anchor.json]
    SCORE --> ENRICH[正文富化<br/>怎么领/截止/状态]
    ENRICH --> VERIFY[真值核验<br/>差分回填 last_verified_at]
    VERIFY --> DIGEST[🐑 每日全量榜<br/>三态标注]
    DIGEST --> FB[行动反馈 --did / feedback]
    FB -->|条目沉底/源降权/冷却| GATE
    DIGEST --> DOC[(reports/ 每日 markdown)]
```

数据全部落本地 SQLite（`data/` 被 .gitignore 拦截）；榜单是纯 markdown，任何编辑器可读。

## 🆚 为什么不自己刷榜单

| 方案 | 条目保鲜 | 真伪核验 | 领取路径 | 你的行动反馈 | 覆盖 |
|---|---|---|---|---|---|
| free-for.dev（138k★） | ❌ 靠 1600+ 人肉 PR | ❌ | 部分 | ❌ | 通用免费资源 |
| awesome-freellm-apis（3.3k★） | ⚠️ 只刷元数据 | ❌ | ❌ | ❌ | LLM API |
| epicgames-freegames（1.9k★） | ✅ 单点 | ✅ 官方 API | ✅ | ❌ | 仅 Epic 商店 |
| **info-gap-radar** | ✅ 全景窗口+失效沉底 | ✅ 差分核验+真值锚 | ✅ 富化「怎么领」 | ✅ **--did 行动飞轮** | AI 羊毛全域 |

信息差口径：**信息差 = 行动时间差 + 行动路径差**。公开活动也是好羊毛（限时免费人人可搜，错过就亏）；新闻蹭福利词不是羊毛（没有可领取的路径）。

## 📖 项目纪律（宪法五条，浓缩版）

这个项目由 AI agent 自主迭代，因此有一部写下来的宪法防止它漂移/自欺/膨胀（[全文见 §〇](README.md#〇宪法五条最高优先级)）：

1. **唯一使命唯一指标**：只做 AI 羊毛；真实动手（`--did`）是唯一成功指标，连续空转 = CRIT
2. **文档不写易变数字**：阈值/价格锚只活在配置与真库，文档只写不变式
3. **反幻觉三闸**：A 层条目必须有出处 · 一切 ¥ 带「估」字+估值锚 · 心跳必附产出证据
4. **新功能默认拒绝**：先过「这能多薅到一只羊毛吗」
5. **最小披露红线**：个人数据/登录态/secrets 永不入 git（见下方合规披露）

工程纪律：`python -m unittest discover -s tests` **全绿**是任何变更的收工底线（数量以命令实跑为准）；架构决策走 [docs/adr/](docs/adr/)；每轮迭代强制复盘（[docs/retrospective/](docs/retrospective/)）。

## 📦 抓取与合规披露

只抓取**公开可访问**或**本人已登录账号可见**的内容，数据仅存本地、绝不分发：

- **linux.do**：本人账号登录态（`data/browser_state*.json`，不入 git）只读福利板块——等同人工浏览；不绕付费墙、scan 有 respect-interval 节流
- **X (Twitter)**：本人账号持久化 profile（`data/x_profile/`，不入 git）**只读搜索**，≥12 小时一次，不关注/点赞/发帖
- **Telegram**：走 t.me/s/ 公开 web 预览页
- **官方页盯梢**：低频基线指纹对比（等同人工盯页面的脚本）
- 不抓任何需付费/需破解/明确禁止自动化的内容；被源方要求停止即停

## 🗺 路线图

- [x] 多源采集 + 羊毛纯度闸门 + 全量榜（2026-09-25 定稿口径）
- [x] 影子筛选层 + 真值核验差分回填（2026-09-26）
- [ ] 真值核验覆盖率提升（agent 外部实抓批量回填）
- [ ] TG/X 扩源（watchlist 三段式消费）
- [ ] CI + 英文文档完善（内容稳定后）

## 📄 License

MIT。见 [LICENSE](LICENSE)。

---

# 项目章程（权威定义 · 原文保留）

> 本节是产品唯一权威定义。与代码行为冲突时，改代码向本章程对齐，不允许反向修改章程迁就代码。门面区（上方）是本章程的对外导读，语义冲突时以本节为准。

## 〇、宪法（2026-09-25 定稿，五条，最高优先级；与下位规则冲突时以本节为准）

1. **唯一使命，唯一成功指标**：只回答「今天有什么 AI 羊毛值得花 5 分钟去薅」；`radar.py digest --did N`（真实动手）是产品成功的唯一硬指标。信号分级：连续多日榜留白/零产出 = 系统空转（CRIT 级）；长期无 act 且无反馈 = 闭环断链（WARN 级，提醒喂反馈）。具体阈值以 doctor.py 为准。
2. **宪法禁写状态快照**：README/CONTEXT 只写不变式判据与口径。源数、页数、间隔、价格锚、一次性统计数字等易变数据只活在 references/ 配置、代码或真库里，文档只引用落点、不抄数值。发现两份文档同一事实不一致 = 按事故上报，不当小事。
3. **反幻觉三闸**：①A 层条目必须有出处（reference_url 或源关联），无出处强制 ⏳ 待确认、估值不参与置顶排序；②一切 ¥ 展示带「估」字，榜单头注估值锚及校准日期（`references/value_anchor.json`）；③心跳必附产出证据（当日榜 alive/shown 条数），禁止只刷活性。
4. **膨胀出口**：新功能默认拒绝，用户批准才立项（兜底判据见 §六.1）。作废哲学在文档只留一行墓碑（名称+一句话原因+日期），代码帮助文本与注释同步清除。归档 = 冻结（不删、不改、不进新测试），冻结满 90 天由 agent 提请、用户批准后物理删除——删除权在用户。
5. **最小披露红线**：个人路径、secrets、登录态、私域身份永不入公共 git 历史；ToS 灰色抓取行为（linux.do 登录态、TG web 预览）在 README 主动披露。

## 一、铁律：唯一使命（2026-09-25 定稿）

**这个产品只回答一个问题：「今天有什么 AI 羊毛值得我花 5 分钟去薅？」**

一条信息能不能进简报，只看一条判据：

> **错过它，我会少薅到真金白银吗？**

- ✅ **算羊毛**：免费 token / API 额度 / 新用户红利 / 限时赠送活动 / 内测·公测名额 / 学生·开发者权益 / 云 GPU 额度 / 会员·订阅赠送 / 价格漏洞·支付折扣 / 返现·代金券
- ❌ **不算羊毛（再有趣也不收）**：认知提升 · AI 资讯 · 模型发布快讯（除非发布即送额度）· 行业分析 · 技术教程 · 热榜新闻 · 融资动态 · 观点评论

**历史定位全部作废**：2026-08~09 漂移出来的「判断雷达 / 认知跃迁 / 伟大头脑方法论 / 一人公司推演 / 陌生视界」等产品叙事，凡与本铁律冲突的一律砍掉。简报里出现一条非羊毛条目 = 回归事故。

**治理规则（防再次漂移的根）**：本 README 是产品唯一权威定义。与代码行为冲突时，改代码向 README 对齐（按 §五 迁移计划），**不允许反向修改 README 迁就现有代码**。

### 非目标（2026-09-25 用户对齐，与铁律同优先级）

- **不做 Web UI**：markdown 简报（`reports/`）是唯一界面，无前端、无服务器。哪天真要做网页，必须先与用户重新对齐，任何会话不得自作主张加 UI（用户原话："做网页有点复杂"）。
- **不做云端/多租户，产品形态 = 本地部署**：个人电脑 + Python stdlib + SQLite + 自备代理。GitHub 开源按「诚实个人项目」口径：clone + 挂系统定时任务即可跑 采集→评分→榜单；AI 搜索层（prospect 编排/AI 自译）依赖 AI agent 配合，文档如实标注为「可选进阶」，**不承诺开箱即用、不承诺一键复刻**。
- 兜底判据不变：任何新功能先过「这能让我多薅到一只羊毛吗？」（§六）。

## 二、「信息差」的正确口径（纠正 2026-09-10 的 moat 哲学）

- 信息差 ≠「搜索引擎搜不到」。**信息差 = 行动时间差 + 行动路径差**：你比不知道的人早知道，而且知道怎么领。
- 公开活动也是好羊毛（限时免费额度人人可搜，但错过就亏）；新闻蹭福利词不是羊毛（没有可领取的路径）。
- 准入闸门因此从「来源独家性」改为「**羊毛纯度**」，三问：
  1. 有**可执行领取路径**（注册→领的明确步骤）吗？没有路径的福利传闻只进状态板标「待验证」；
  2. 有**真金白银价值**吗（¥ 估值口径见 §三）？
  3. 有**时效**吗（限时/限量加分；常青免费层正常收录但沉底）。
- 独家矿（过墙浏览器通道挖到的内测/隐藏活动）仍然加分，但**不再是一票准入制**——2026-09-10 的 `--moat` 源过滤曾把简报滤到四席全空，此哲学作废。

## 三、产品形态：每日羊毛全量榜（唯一产出）

每天一份**全量榜**（2026-09-25 用户定稿原话："把全部的信息差给我列举出来，然后在最上面和我说最值得的，这就完了"）：

1. **🔥 今日最值得**：置顶 Top3（价值最高 + 有领取路径优先）
2. **📜 全量羊毛**：过闸条目一张表，价值降序。A 层全量无上限；B 层候选最多展示 40 条（防新闻蹭词刷屏，设计如此，上限数以代码 LEDGER_CAND_CAP 为准）；**不凑数**——3 条就列 3 条
3. **💀 已失效/已领完**：沉底区

- **全景窗口**：活动只要还能领就一直上榜（"只推新"口径作废）——周末 token 分发这类持续 2-3 天的活动不再只出现一次；今天新上榜的标 🆕。
- **三态标注**：✅可领（富化确认）/ ⏳待确认（关键词候选，富化前别全信）/ 💀已失效。
- **评分口径（羊毛价值分）**：`¥估值 > 有领取路径 > 已富化 > 截止近 > 综合分`。¥ 估值锚定见 `references/value_anchor.json`（token 额度按该锚折算，锚过期由 agent 提请重校准）。**删除**：认知密度、身份契合 fit、新奇度、成长关键词、主攻方向向量等一切认知提升维度。
- **闸门只做减法不做精选**：风险类（代充/卖号/出入金/灰产）、游戏/课程蹭词、生活噪声、未翻译内容硬拒；**两不收**（2026-09-25）：要先花钱的（返校季购机类）不收、常青福利（新用户/永久/每日额度）不收；其余宁多勿漏——2026-09-10 的"留白/精选"哲学作废（用户原话："每天就给我那几条，让我非常恶心"）。
- **搜索层（每日必跑）**：references/sources.json 的固定源集合是封闭的，官方活动页/学生补贴/新赛事首发不在其中——自动化 agent 必须对开放网页跑羊毛搜索词，命中经 `ai_search` 渠道 ingest 入库（首条战果：阿里云云工开物学生算力券，此前因封闭源集漏抓）。
- **闭环**：榜单每行带 #id，`radar.py feedback <id> --value <枚举> --reason "..."` 条目级反馈（枚举以 CLI `--help` 为唯一落点：正反馈=有用/薅到了/已领取；负反馈=无关/过期/已失效/骗局）。负反馈除信源降权降速外，**条目本身置已失效沉底**（2026-09-26，ADR 0003）；同源连续 3 次负反馈自动冷却；`radar.py digest --did N` 记录真实动手（产品成功的唯一硬指标）。
- 海外内容必须中文交付（底线不变）。
- 旧四席精选简报保留为 `digest --legacy`（2026-09-10 形态，含情景推演/探索段），不再是默认产出。

## 四、系统架构（现状盘点：保留 / 砍掉 / 暂停）

活链路（双保险：ZCode 定时自动化每 3 小时心跳自判，契约见 SKILL.md；Windows 计划任务 InfoGapRadarHeartbeat 系统级兜底——ZCode 宿主 cron 不追火的 2026-09-28 教训，机械主链路不再依赖会话存活）：

```
python scripts/radar.py pipeline        # 采集→实体化→评分→质量闸门→心跳
python scripts/radar.py doctor          # 体检，CRIT 立即上报用户
# AI 自译补 t_translation 翻译缺口
python scripts/radar.py digest --search   # 🐑 每日羊毛全量榜（羊毛纯度闸内置；--legacy=旧四席）
```

跑批前置：Clash 开启 + 进程设 `RADAR_PROXY=http://127.0.0.1:7897`（TG 线报、tophub 等被墙源唯一通道）。

| 模块 | 处置 |
|---|---|
| fetcher / channels / browser_probe.js（含 linux.do #750 福利羊毛等 4 常驻源） | **保留**——过墙独家矿是信息差的硬核部分 |
| browser_probe.js xlogin/xsearch（BROWSER_X，ADR 0003） | **保留**——X 登录态只读搜索，覆盖线报平台盲区 |
| entity / purify（翻译）/ db / migrate / doctor / 心跳 | **保留**——基础设施 |
| 福利护栏（福利词表、¥ 估值、双规则验证、enrich-welfare） | **保留并升格为核心** |
| digest 四席结构（认知跃迁/该动手/陌生视界/今日新奇） | ✅ P0 重构完成（新五区），旧四席降级为 `--legacy` |
| score / score_core（认知密度、身份 fit、新奇轴、direction 向量） | ✅ P1 改造完成：认知轴删除，综合分=稀缺度/紧迫/便利三维；score_core（提纯信号分）是羊毛闸尺子，原样保留 |
| persona / baseline / direction | ✅ P1 降级完成：仅保留学生/开发者画像推断（entity）+ 薅型检测（score→value_est），CLI 子命令归档不删 |
| explore / prospect / frontier / mab / rent（信源勘探与审计） | **保留**——这是挖羊毛的勘探兵；frontier（ADR 0002）管搜索空间自增殖：假设自主生成（本体叉积/数据外推/死源葬礼/元查询）+ ε-greedy 进化选择，站点假设走 discovery 同一条实证转正路 |
| scenario / diffusion（情景推演、扩散） | **暂停出 pipeline**（判断推演属旧定位漂移物，代码归档不删） |
| interaction / feedback 闭环 | **保留**（行动追踪正对羊毛） |

数据铁律不变：真库 `data/radar_live.db`（`data/radar.db` 只读归档）；Python 零第三方依赖；SQLite/Python 时间戳格式陷阱；content_hash 去重；游戏+课程类硬拒。

## 五、迁移计划（代码向本大纲对齐；已完成项只留一行墓碑，细节查 git 历史）

- **P0 简报重构（✅ 2026-09-25）**：digest 默认改全量羊毛榜；`--moat` 由羊毛纯度闸接管；旧四席降级 `--legacy`；实体聚合串写根治（匹配器 ≥2 非数字 token 共现）。
- **P0-A 源瘦身（✅ 2026-09-25）**：wool-audit 上线，结构性零转化源 PAUSE；缓刑组 30 天复测（2026-10-25 前后）。
- **P0-B 官方页盯梢（✅ 2026-09-25）**：新 source_type `WEB_PAGE_WATCH` 基线指纹盯梢；页面清单在 `references/watchlist.json`。
- **P1 提频与盯梢制度（✅ 2026-09-25）**：`scan --respect-interval`；watchlist 三段式（盯梢页/搜索词/私域）；TG 线报扩容 + 四大云优惠券页入盯梢；TG 源类型映射根修。
- **P1 评分与画像（✅ 2026-09-25）**：score 换羊毛价值分，认知轴全删；persona/direction 降级；测试换 `test_score_wool.py` + `test_entity_match.py` 锁定羊毛口径。
- **P4 宪法定稿（✅ 2026-09-25）**：五条宪法入 §〇；全文清尸；反幻觉三闸（A 层出处闸/¥估字+锚配置化/doctor 产出检查）；归档政策改「冻结+90 天提请删除」（ADR 0001）。
- **P5 源扩容与搜索机制化（✅ 2026-09-25）**：Reddit 3 源（RSS 端点降级，JSON API 实测 403）、V2EX +free/deals 节点、52pojie 盯梢（无 AI 版块，不做全站爬取）、GH_SEARCH 通道（GitHub 调研机制化）、搜索留痕契约（prospect record）；TG 提频 120 分钟/V2EX 240；doctor 增「通道覆盖」审计（根治 REDDIT_JSON 有引擎没车半年）。**两周 wool-audit 复测（2026-10-09 前后）：新源零转化即 PAUSE。**
- **P6 假设前沿（✅ 2026-09-25，ADR 0002）**：搜索空间自增殖——frontier.py 四策略生成（本体叉积/数据外推/死源葬礼/元查询）+ ε-greedy 进化选择 + 站点假设实证转正（复用 discovery 闸门）；pipeline 挂 3.4，prospect plan 前沿优先，搜索层契约加 `frontier result` 回填。
- **P3 GitHub 化（进行中）**：
  1. ✅ `git init`（main）+ `.gitignore` 安全红线实测 + LICENSE（MIT）；
  2. **push 前硬闸五件套**（§〇.5 落地）：去个人路径硬编码、定 commit 公开身份、全仓 secrets 扫描、README ToS 披露段、watchlist.json private_channels 红线声明——未全过不许首次 push；
  3. 待做：README 英文版 + CI（内容稳定后）；首次 commit/push 待用户指令；
  4. 对外仓库名保持 `info-gap-radar`，tagline「AI 羊毛雷达」。

## 六、自主迭代规则（给每一次改动的自己）

1. 任何新功能先问：**「这能让我多薅到一只羊毛吗？」**——不能就不做。
2. **错漏→盯梢循环（茧房只能这样一圈圈打破）**：每次"为什么没抓到 X"必须两步——① ingest X 入库；② 把 X 的源头加进 `references/watchlist.json`（盯梢页/搜索词/私域线报），由 scan 自动消费，变更写 t_audit_log 留痕。只补数据不补监控 = 同样的漏抓会重复发生。搜索中发现"新站但无可领羊毛"时走 `radar.py candidates add <域名>`（只登记候选域，不 ingest——2026-09-26 事故修复出口：9 条聚合站曾借道 harvest 污染 topic 池）。
3. **假设前沿（自主破茧，ADR 0002）**：上面的循环以"有人发现漏抓"为起点，frontier 把起点也自动化——假设前沿引擎自主生成搜索假设（本体叉积/数据外推/死源葬礼/元查询），真实搜索回填奖励，ε-greedy 进化选择，站点假设走 discovery 同一条实证转正路。搜索层执行契约：`prospect plan` 前沿假设排最前，搜完必 `frontier result` 回填（空手也回填，不回填=前沿失明）；`frontier status` 的盯梢建议人工判断后才进 watchlist，不自动改。
4. **覆盖矩阵**（按渠道类型，不是堆同质源）：官方页盯梢（清单：references/watchlist.json）+ 线报社区（TG/linux.do）+ 热榜聚合 + 搜索员（prospect 编排 + playbook + frontier 假设）+ 私域（见下）。每源按 wool-audit 转化率审计，结构性零转化停用，标注瓶颈补标后复测。
5. **私域通道（爬虫唯一结构盲区）**：微信群/QQ 群线报是信息差含金量最高的层，手机看到随手 `radar.py ingest "内容" --channel user_reported` 投喂（或发给自动化 agent 代投）。
6. 每日自动化验收三条：① 简报里每条都是可薅的羊毛（出现非羊毛 = 回归事故，如实上报）；② 有真实行动（`--did`）的日子才算产品成功，空转的天必须报告原因；③ `python -m unittest discover -s tests` 全绿才能收工。
7. 动手前先核对文件 mtime/size 基线，警惕并行会话互踩（2026-09-06 事故）。

## 七、仓库结构

```
scripts/    活模块 + browser_probe.js（过墙浏览器通道）
data/       radar_live.db（真库，不入库）· radar.db（只读归档）
references/ sources.json（信源配置）· watchlist.json（盯梢清单）· wool_ontology.json（羊毛本体，frontier 组合原子）· value_anchor.json（估值锚）
reports/    每日简报与分析报告（个人数据，不入库）
tests/      单元测试
docs/adr/   架构决策记录
docs/examples/  脱敏样例输出
docs/retrospective/   复盘记录（带日期，按复盘纪律八模块）
SKILL.md    ⚠️ 兼容垫片（历史遗留，非产品定义）——产品定义以本 README 为准
```

## 八、抓取与合规披露（宪法 §〇.5）

本项目只抓取**公开可访问**或**本人已登录账号可见**的内容，全部数据仅存本地、绝不分发：

- **linux.do**：用本人账号的登录态（`data/browser_state.json`，绝不入 git）读取福利板块——等同于人工浏览，不绕付费墙、不批量高频率（scan 有 respect-interval 节流）。
- **X (Twitter)**：用本人账号的持久化浏览器 profile（`data/x_profile/`，绝不入 git）做**只读搜索**（`browser_probe.js xsearch`，ADR 0003）——等同人工搜索浏览，不关注/点赞/发帖/转推，抓取频率 ≥12 小时一次；登录态失效需重跑一次 `xlogin` 手动登录。
- **Telegram**：走 web 预览页（t.me/s/ 公开预览）抓公开频道的公开内容。
- **官方页盯梢**：对厂商活动页做低频基线指纹对比（等同一只人工盯页面的脚本）。
- 不抓取任何需付费/需破解/明确禁止自动化访问的内容；被源方要求停止时会停。

**数据边界**：`data/`（库+登录态）、`reports/`（个人简报）均被 .gitignore 拦截；仓库里只有代码与配置。
