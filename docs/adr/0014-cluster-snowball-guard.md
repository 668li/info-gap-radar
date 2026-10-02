# ADR 0014：簇雪球熔断（URL 尾巴/厂商套话三修）+ 榜面口径同源

- 状态：已接受（2026-10-02 实施完成；规划=speckit 流程 specs/001-cluster-snowball-guard，T000 取证重放在先）
- 关联：ADR 0012（信源调度）、ADR 0013（优惠身份键）；`scripts/entity.py`、`scripts/guards.py`、`scripts/digest.py`、`scripts/welfare_enrich.py`、`scripts/doctor.py`
- 判决来源：T000 只读重放——#2137（62,500 补偿话题）的 23 个污染成员逐条过现行闸，**23/23 全部仍会挂上**，进路两类确证

## 背景（Context）

ADR 0013 落地后遗留的最后一个结构性缺口：**簇雪球**。#2137 建簇时 9 个干净成员（09-30 16:34Z），两轮 relink 后膨胀到 33 成员，混入 NodeSeek 抽奖帖与 ChatGPT 日常讨论帖。规划阶段（speckit）初版设计是「summary 改成员标题串联 + 全量回填」——**被 T000 证伪**：

- `entity.py:480` 证明簇建 summary 本来就是成员标题串联（`"；".join(others)[:500]`），不吸收正文；
- harvest/manual 话题（ai_search 圈）的 summary 是正当领取路径文本，全量回填会误伤判定器输入与榜面展示。

诚实修正设计（research.md R1 修订 + data-model 重写 + tasks.md Phase 2/3 收敛），真实机理经重放确证：

| 进路 | 数量 | 机理 |
|---|---|---|
| URL 尾巴充身份 | 10/23 | 标题尾巴 `https://www.nodeseek.com/post-x` 贡献 `nodeseek`+`post` 两个「身份词」，与其他成员标题里的同类链接尾巴互撞（sc 0.20-0.40） |
| 厂商单词+套话凑数 | 13/23 | `openai/chatgpt/gpt` 厂商归一后一词，配 `anyone/else/got/added/found` 讨论套话凑够 MIN_INTER=2（sc 0.21-0.39） |

## 决策（Decision）

### 三修堵漏（entity.py）

1. **tokenize 剥 URL**：`re.sub(r"https?://\S+|www\.\S+", " ", text)`——链接是出处不是内容，出处由 reference_url/rel.source_id 承载。千分位归一后、ASCII/CJK 抽取前执行。
2. **厂商词退出 strong 计数**：`_match_score` 的 strong 集合排除 `WOOL_VENDOR_FAMILY` 全部键与值——厂商只经 `offer_key` 金额仲裁（0.95 强关联）与 `title_discipline_ok` 生效，「openai + anyone else」的缝合法断路。
3. **虚词表扩真库实证套话**：`_EN_STOPWORDS` += anyone/else/got/added/found/seeing/issue/update/looking/using/trying/need/want/make/made/come（T000 的 23 条即证据，非拍脑枚举）。

正主无损：62,500 类带金额条目走金额键 0.95 强关联分支；无金额正主靠 ≥2 非厂商身份词。

### 成簇纪律与可观测（run_link + snowball_share + doctor）

4. **成簇成员复核**：`run_link` 建簇后逐成员跑 `title_discipline_ok`（与建链/prune 同一把尺），不合格不挂 rel、不终结（processed 保持 0）；全员被拒则撤销建簇（不留孤儿话题）。审计 `entity_auto_topic.detail` 增 `linked` 字段。
5. **雪球占比熔断**：新函数 `snowball_share(conn, topic_id)`——最大成员身份 token 占全体成员并集比例；**≥3 成员且占比 >0.60** 才写 `t_audit_log(action='cluster_snowball_warn')`。首跑教训：单成员高信号独立成篇（HN/L1.5 合法形态）share 恒 1.0，无成员数门槛时一轮误报 79 条。
6. **doctor 汇总位**：读近 24h `cluster_snowball_warn`，输出 `⚠️ 簇雪球 N 处（#id 占比 x.xx …）`；无数据不打印（不制造噪声）。

### 榜面口径同源（digest.py，FR-004）

7. `_howto_is_real` 取值改走 `_display_howto`（judge.how 优先），残渣/模板/汉字≥2 判据逐条保留。事故史：渲染早已吃 judge.how，准入只读 welfare_howto——「量的不是显示的」，实测同库可执行率 38%→55% 的系统性低估。**存活集合不变（纯口径修复，零召回代价）**。

### howto 噪声形态闸（guards.py + welfare_enrich.py，FR-005）

8. `HOWTO_NEWS_LEAD_RE`（`X月X日消息/电/讯/网讯`、`据悉/据报道` 开头）+ `HOWTO_AD_RE`（中转/低价/稳定不封/开票/站群/代充/卡密/独享号）——错站样本 #232（PANews 导语当 howto）、#664（引流广告）即证据；反例组锁定「3月1日起每日可领」「据官网说明」不误杀。
9. `build_howto` 接入：新闻导语句不取为动作句；引流正文整体否决（动作句全灭且无链接/兑换码 → None，条目不删回退裸域名 ⏳）。`_howto_is_real` 用同源常量同判据（防两端口径分叉）。

## 拒绝的替代方案（Rejected）

- **summary 全量回填**（初版 D1）：前提证伪 + 误伤 harvest 话题，取消。
- **匹配全面 title-only**（raw 侧/签名侧）：断链 11.5% / 14.5%（实测模拟），短标题条目（GitHub 登录页等）身份在正文。
- **title_discipline 扩到全量条目**：等价于上一条的变体，同否决。
- **fetch_http 2MB→16MB**：Mimosa 静态门禁硬拦 `fetcher.py` 网络汇聚区（宪法第五条不绕），改法留档 `contracts/cli.md` C4 交用户终端。

## 后果（Consequences）

**正面**
- T000 实录 23 条重放：**23/23 → 0**（标题级与带正文级双重放一致）。
- 存量修复实证：新尺 `prune_rels` 一轮裁 **1,604 条污染 rel**（2137 从 33 回到 9 干净成员），revive 1,595 条按新尺重连，round1/round2 重挂 1,060 条全部干净。
- 672 项测试全绿（较基线 643 净增 29：三修回归 + T000 实录集 + 口径同源 + 噪声形态反例组）。
- 可执行率口径修复后 09-30 总榜实测见 `reports/`（Polish 步对照）。

**代价**
- URL 剥离使「标题里带羊毛站域名」的条目失去域名身份（如 `freellm.net`）——该类条目的身份靠站名 token 或金额键，实测未发现回归；若后续出现断链走 `radar.py feedback` 拉回。
- 厂商词退出 strong 后，纯厂商+普通词的真关联会漏——按「宁紧勿松」纪律接受，反馈通道兜底。

**中性**
- `summary_rebuild` 命令与 `summary_rebuild` audit action 随证伪取消（contracts C1 留痕）。
- 核验率 8% 为配额欠账（ADR 0005），本 ADR 不动。

## 已知未完成

1. `fetch_http` 16MB + 条件 GET：Mimosa 门禁阻塞，留档交用户终端（contracts C4）。
2. `snowball_share` 的 0.60 阈值为提议值，随 doctor 实测校准（宪法第二条：阈值改动须真库证据）。
3. 09-30 之前的存量话题若仍有旧代码污染（prune 已裁一轮），靠心跳逐轮 `prune_rels` 幂等复核兜底。

## 验收对照（SC-001~006）

- SC-001 ✓ T000 重放 0/23（标题级+正文级）
- SC-002 ✓ 正主 0.95 回归（TestClusterSnowball.test_genuine_amount_member_strong）；全量回填取消（无形断链面）
- SC-003 ✓/待实测——总榜重生成对照见 Polish 步输出
- SC-004 ✓ TestHowtoNoiseForms（6 正例 + 5 反例零误杀）
- SC-005 ✓ 672 绿（≥645 目标）
- SC-006 ✓ `git diff scripts/fetcher.py` 无本 feature 改动（16MB/条件 GET 零命中）
