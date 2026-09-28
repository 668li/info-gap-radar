# ADR 0002：假设前沿引擎——搜索空间自增殖，把"去哪找"从用户身上卸下来

- 状态：已接受（2026-09-25，用户指令"真正的集成到这里面去"，全自主会话完成）
- 关联：README §一 铁律、§四 架构（explore/prospect/discovery 勘探兵）、§六 自主迭代规则；ADR 0001

## 背景（Context）

2026-09-25 用户定调：当前链路的一切搜索输入都是"死"的——用户不先知道"该去哪找"，系统就无法前进，这本身就是以用户为中心的信息茧房。具体三个封闭集：

1. `references/sources.json` 固定源（采集层封闭）；
2. `references/watchlist.json` search_playbook 固定搜索词手册（搜索层封闭，且明文"替代 agent 每日自由发挥"）；
3. `prospect.plan()` 的剧本派生词/已知基线反向词（认知提升时代的遗留，根子在用户脑中的已知概念）。

已有的自扩展机制只有 `discovery.py` 的外链自举——从**已抓页面**的外链长候选，是已有源的邻域扩张，跳不出去。调研（2026-09-25，两个子 agent 实网核实）证实：全行业 deal/freebie 监控项目（Slickdeals-Tracker、smzdm-monitor、penny-finder 等）的源与词全部人工维护，无一有自动发现机制；可借鉴的自主机制在别处——Voyager 自动课程（按状态生成下一任务）、Ntoulas/Liakos 词库自增殖（迭代查询 <100 次可覆盖 1400 万文档站点的 90%）、生产推荐系统 ε-greedy 探索配额。

## 决策（Decision）

新增 `scripts/frontier.py`（假设前沿）+ 表 `t_frontier_hypothesis`，不新建任何转正/入库路径，全部复用既有闸门：

1. **生成（S1-S4，全部不依赖用户输入）**：S1 本体叉积（`references/wool_ontology.json` 数据文件：厂商×福利类型×限定词，中英分池——数据与代码分离，宪法 §〇.2）；S2 数据外推（羊毛信号条目的高频品牌→同族查询；信号域名未入库→站点假设）；S3 死源葬礼（rent PAUSED 源→替代源搜索假设）；S4 元查询（聚合站/清单仓库——让系统自己找"找羊毛的地方"）。每策略每轮限量，多轮轮换铺开。
2. **进化选择（查询层 ε-greedy）**：探索份额 40% + 利用侧（reward≥0.3 且 7 天到期重搜，对齐全景窗口口径）。奖励=EWMA(真实搜索回填的羊毛产出)，**只接受真实回报、不接受自评**；连续空手且低奖励→dead。ε 取 0.4 远高于生产推荐系统惯例（1-10%）：本场景单次试错成本=一条搜索，而茧房代价=整个系统退化为用户已知集的复读机，故意取激进值。
3. **站点假设归宿（实证转正，复用同一条路）**：探到可用 feed 且过 L4 闸门（guards+score_core 同一把尺子）→ `discovery._promote`（channel_type='discovered'，审计留痕）；可达无 feed → `no_feed` 状态，仅作为盯梢建议呈现在 `frontier status`——**绝不自动改 watchlist.json**（ToS 审慎，宪法 §〇.5/§八，人工判断后才进）。
4. **挂载点**：pipeline 步骤 3.4（生成+播种，失败不阻断主链路）；`prospect.plan` 前沿假设排最前；SKILL.md 搜索层契约新增"搜完必回填 `frontier result`"（空手也回填——不回填=前沿失明）。

## 拒绝的替代方案（Rejected）

- **ExpeL 式经验表（insight, importance）**：有真实价值但未立项——按宪法 §〇.4 新功能默认拒绝，待 frontier 跑出真实数据后再提请。
- **Ntoulas 词级 term pool**（命中条目分词→tf/idf→注入探索池）：S2 品牌级共现已覆盖同一信号且更贴羊毛域（品牌实体 vs 裸 token），暂不做。
- **自动转正 watch_pages**：拒绝，理由见决策 3。

## 后果（Consequences）

- 正面：搜索空间从 ~50 个固定词变为自增殖空间（本体组合空间数百条 + 数据外推持续供给），"去哪找"不再依赖用户先知道；死源自动触发替代假设；全部假设可审计（t_frontier_hypothesis + t_audit_log）。
- 代价：agent 每轮搜索多一次回填调用（`frontier result`）；生成侧依赖人工维护 wool_ontology.json 的厂商/类型原子（这是数据补课，不是机制缺陷——与 watchlist 同一维护模式）。
- 风险与缓解：假设质量参差 → dead 规则自动淘汰；英文查询 → 走既有英文羊毛三层词表管线（kind=query_en 区分）；生成-死-再生循环 → 去重含 dead 状态（死假设不复活）。

## 追记：2026-09-26 首次实跑与对抗审查修复

首次 3 轮真实工作流迭代（搜索员子代理实搜实入库）：23 条羊毛命中声明经回测核实为真（24 条带真实出处的 AI 羊毛入库：百炼/华为云/千问 token、硅基流动代金券、ChatGPT Plus 学生 4 个月等）；但暴露 9 条聚合站借道 harvest 污染 topic 池（22% 污染率）——已 feedback noise 清理，并新增 `candidates add` 正路（只登记域名的唯一合法入口）+ SKILL.md 收紧。同日 project-critic 对抗审查 12 条发现，P0/P1 全部修复：探索侧 FIFO 饿死（plan 按 origin 优先级 + 生成背压 CROSS_BACKPRESSURE）、叉积绕过已搜词基线、cooccur 守卫串不一致、meta 切片截断、dead 规则误杀慢热方向（新增 peak_reward 峰值免死列）、词汇茧房未真破（S2 已知集差集抽取本体外新品牌 + ontology_suggestion 审计提请人工补本体）、site 闸门吃 feed 实文、record_result 加 kind/evidence 守卫、harvest 强制出处。227 测试全绿。P2 遗留：harvest 仍无羊毛纯度结构闸（靠契约+闸门兜底）、本体更新仍是人工瓶颈（审计建议通道已建）。
