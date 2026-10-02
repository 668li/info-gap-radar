# Feature Specification: 通用信息差引擎（radar-engine 子框架）

**Feature Branch**: `main`（本项目不强制开分支；commit 待用户终端）
**Created**: 2026-10-02
**Status**: Draft（竞品校准节待调研回填 → Plan → scaffold）
**Input**: 用户指令 2026-10-02「把你的优势集成到一个通用的框架；先做充分的 GitHub 最佳实践调研——调研不充分就完蛋了；羊毛和教育都只是这个引擎的实例」

## 背景（全部有实测依据）

1. **可复用度实测 4.5/10**（2026-10-01）：~5000 行通用引擎（fetcher 76% / db 92% /
   radar 95%）vs ~4000 行焊死判定核（guards 31.5% 领域词表 / score 三轴羊毛公理 /
   welfare 九列）。头号焊死点=词表以 Python 常量存在（`CLAUDE.md:39` 把常量定为
   官方配置格式）。
2. **引擎会觅食了**（ADR 0015，2026-10-02）：scout 循环（GNews 候选域法 + probe
   实证 + 人工准入）已用教育域验收——78 条真抓入库。「换领域=scout 一条命令」
   的最贵前提已打通。
3. **但判定/蒸馏/评分仍是羊毛焊死**：教育域条目现在只能采集入库，过不了纯度闸
   （WELFARE_STRONG 全不命中教育强信号），出不了教育日报。
4. **用户定调**：在这仓库里立一个**子框架**，把已验证的优势（觅食/提纯/蒸馏/
   回执）集成为通用引擎，羊毛与教育都是它的 profile 实例。

## 目标

给一个领域 profile（JSON），引擎从零跑通：觅食接入 → 采集 → 提纯闸门 → 结构化
蒸馏 → 评分 → 日报。**换领域 = 换 profile 文件 + 人工复核候选，不改引擎代码。**

## 非目标（宪法边界不动）

- 不改羊毛主管线一行代码（羊毛照跑，scripts/ 现状冻结）
- 不引入第三方依赖（stdlib-only 铁律；profile 用 JSON 不用 YAML）
- 不做 Web UI / 云端 / 多租户（README 非目标）
- 不自动转正信源（ADR 0008/0015 人工闸保留）

## 契约设计

### 1. Profile 契约（JSON，`engine/profiles/<name>.json`）

```jsonc
{
  "profile": "edu",                      // 唯一键，= db profile_id
  "display_name": "教育信息差雷达",
  "mission": "只回答：今天有什么教育机会值得花 5 分钟去申请？",  // 宪法级一句话
  "in_scope":  ["奖学金", "助学金", "竞赛", "保研", "夏令营", "交换", "科研资助"],
  "out_of_scope": ["培训机构广告", "留学中介软文", "K12 应试"],   // 硬拒判例
  "scout": {
    "topic_keywords": ["奖学金", "竞赛", "保研"],
    "noise_domain_patterns": [],          // 领域追加噪声域（叠加 SCOUT_NOISE_RE）
    "locale_boost": ["edu.cn", "gov.cn", "ac.cn"]
  },
  "gate": {
    "strong_signals": ["奖学金", "助学金", "公示", "申报", "截止", "名额", ...],
    "weak_signals": [...],
    "hard_drops": [...],                  // 正则/词，命中即拒
    "llm_judge": { "prompt_file": "prompts/edu_judge.txt", "model": null }  // null=继承主仓配置
  },
  "distill": {                            // 四要素的领域语义（engine 只管形状）
    "fields": {
      "what":     {"label": "奖什么/什么机会"},
      "how":      {"label": "怎么申请"},
      "amount":   {"label": "多少钱/几个名额", "unit_pattern": "[\\d,.]+\\s*(元|万元|万|名|个|项|人)"},
      "deadline": {"label": "截止何时"}
    }
  },
  "score": {                              // 三轴公理由 profile 论证——不是通用代码
    "value_note": "机会稀缺度：名额少/覆盖窄 > 人人可申",
    "accessibility_table": {"国家奖学金": 4.0, "校内助学金": 5.0}
  },
  "digest": { "seats": {"act_now": "该申请", "board": "教育机会总榜"} }
}
```

设计依据：profile 承载**全部领域知识**（词表/公理注记/四要素语义/席位文案），
引擎代码零领域词——这是 4.5/10 评估给出的唯一解耦路径（wool_ontology.json 先例
的推广）。LLM 判定器提示词外置成文件，版本=文件 sha256（复用 judge_version 纪律）。

### 2. 管线阶段协议（`engine/radar_engine/`）

| 阶段 | 模块 | 协议 | 复用的既有验证资产 |
|---|---|---|---|
| intake | intake.py | 适配器注册表 `{source_type: callable}`，返回 items | fetcher.fetch_http / parse_feed / 水位线（已审计 SSRF 闸） |
| discover | —（直接复用） | — | discovery.py 雪球 + source_scout.py 觅食（均已领域无关或已 profile 化） |
| gate | gate.py | `Gate` 协议：`judge(item)->(pass, reasons)`，拒因不短路；链式组装 | GUARD_CHAIN 可插拔模式 + gate-bench 判定器协议（tools/gate-eval 已独立验证） |
| distill | distill.py | profile.fields 驱动的抽取器；字段语义在 profile，抽法通用 | welfare_enrich 四要素形状（what/how/amount/deadline 通用化） |
| score | scoring.py | 三轴 derive 函数读 profile 注记；**公理语义由 profile 论证** | score.py 三轴形状 |
| digest | digest_lite.py | 当日新知按源分组 + 总榜纯视图（ADR 0011 口径） | 日报双层标准 |
| act | act.py | 四态回执（✅❌🚫👀）行级幂等，act>feedback 血统 | interaction/feedback_engine + gate-bench lineage 四规则 |
| governance | governance.py | 源健康/价值/熔断/复活 | source_health / source_value / rent_policy / ADR 0009 |

### 3. 数据策略：profile_id 复用 32 表骨架（白送的）

引擎**不建新库不建新表**——`profile_id` 已贯穿全部 32 张表（索引就绪），教育用
`profile_id='edu'` 直接隔离。t_topic 的 9 个 `welfare_*` 列对教育域语义重命名理解
（welfare_howto=怎么申请）——**不迁移列名**，靠 distill 层映射；这是 4.5/10 评估
里"extra_json 逃生舱"路径的最小化使用。

### 4. 插件注册表（registry.py）

```python
REGISTRY = {
  "intake": {"RSS": intake_rss, "GNEWS_QUERY": intake_gnews_query, ...},
  "gate":   {"wordlist": WordlistGate, "llm": LLMJudgeGate, ...},
  "score":  {"three_axis": ThreeAxisScorer},
  "distill":{"four_element": FourElementDistiller},
}
```

Profile 通过 `"plugin"` 键选择实现；新领域若词表不够用，写一个 Gate 插件注册进来，
引擎主循环零改动（GUARD_CHAIN 已验证的模式）。

## 竞品校准（2026-10-02 调研回填，very thorough 全网+GitHub）

**终审：组合是真空白，引擎路线成立。** 四能力（自觅食/可评测/回执/profile 化）
没有任何现有项目凑齐两个以上；最强者 TrendRadar（62.6k★）缺自觅食、缺可评测、
缺回执三环且心智是"热榜聚合"。**全市场零先例的两环：金标注校准台（P/R 可测
判定器）与"行动回执→信源价值审计→熔断/复活"治理闭环——这就是护城河，不是雷达。**

直接竞品四类（各缺关键环）：
- TrendRadar 62.6k★：聚合器心智，源= newsnow API 手配，v6.5 才补 AI 筛选（还要
  回退关键词——连头部都不信任 LLM 判定稳定性）；无发现/无回执/无评测
- meridian ~2.4k★：嵌入聚类最强，但源手工喂、简报还是手动 notebook
- zenfeed ~1.7k★：声明式管道最先进（Prometheus 式），无发现、数据只存 8 天、无回执
- auto-news 909★：K8s/Helm/ArgoCD 编排重量=个人引擎死亡陷阱的活标本

契约抄法（Q1 定案）：**轻层=open-aggregator 式声明式 profile**（配置+词表+prompt
模板，fork 即改）；**重层=Huginn/RSSHub 式 Python 适配器协议**（注册表+标准
items 返回）。RSSHub 的"文档与插件同 PR"纪律照搬。

三个直接抄的对象：
1. **newscope**（Go+SQLite，与我同款哲学）——反馈闭环协议：like/dislike → 每 N
   条触发偏好摘要重算 → 注入评分 prompt。引擎 act 层升级它为"条目+信源双层记账"
2. **open-aggregator**（驱动 ethernews.org）——gating/聚类/prompts 分文件、
   feeds.json 信任分层+权重、LLM 故障降级路径、候选源审核提示词
3. **news-llama**——源发现五级渐进控成本 + source_health/source_contributions
   记账表（与我 ADR 0009/0012 同构，交叉验证设计正确）

两个死亡陷阱（立项即规避）：编排重量（守住 stdlib+SQLite 单机）、不可评测黑盒
（`radar eval` 一键 P/R 做旗舰功能——别人最难追）。

定位词纪律：**绝不用"聚合/热点/热搜"**（TrendRadar 领地，会被 star 碾死）；锚定
"自觅食信源 / 可评测闸门 / 用掉=投票"。License 建议 MIT/Apache-2.0（竞品 GPL/AGPL
是生态壁垒也是我们的机会）。外部评测参照：NEWSAGENT benchmark（arXiv 2509.00446）。

## 验收标准（量化）

1. `python -m engine radar --profile edu digest` 产出教育日报（当日新知/空日诚实），
   零羊毛词残留。
2. `--profile wool` 用外置词表跑通等价链路（回归证明：词表外置不损行为——
   主仓 646+ 测试仍全绿是底线）。
3. 换领域演练：新建第三领域 profile（如"竞赛/会议 deadline"）只写 JSON 不改
   engine 代码，digest 能出。
4. gate 可评测：教育闸门接 gate-bench 出 P/R 基线（仪器先于优化）。
5. 引擎测试全绿；主仓测试零回归。

## 开放问题

- Q1 插件契约最终形态（JSON 选择器 vs Python 入口类）——等调研 Q3 回填
- Q2 LLM 判定器的 profile 间成本预算（每 profile 独立配额还是共享）
- Q3 教育域 est_value 锚（奖学金金额 ≠ token 价值，锚表要 domain 化）
