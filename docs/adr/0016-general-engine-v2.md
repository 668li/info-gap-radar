# ADR 0016：通用信息差引擎 v2——可评测 LLM 闸 + 行动回执 + 治理注入

日期：2026-10-02 · 状态：已采纳并实测验收
规格：[specs/002-general-engine/spec.md](../../specs/002-general-engine/spec.md)（含竞品校准全表）

## 背景

2026-10-01 可复用性评估（4.5/10）定调：引擎与判定核分离是唯一解耦路径。
2026-10-02 市场调研终审：四能力组合是真空白，但两个护城河——**金标注可评测闸门**
与**行动回执→信源治理**——全市场零先例，必须最先装进引擎。同日引擎 v1 落地
（profile 契约 + 词表闸 + 四要素蒸馏 + 日报），教育域 78 条真数据过闸验收。

## 决策

### 决策① LLMJudgeGate：可评测判定闸（调研判定零先例之一）

- **提示词外置**：`profile.gate.llm_judge.prompt_file` → `engine/prompts/`。
  wool 提示词从 `wool_judge.JUDGE_SYSTEM` 逐字迁出；edu 提示词按教育域
  in_scope/out_of_scope 重写（新领域文档，非翻译）。引擎代码零领域词。
- **版本指纹** = prompt 文件 sha256 前 16 位（judge_version 纪律：一改版本自动变）。
- **调用委托** `wool_judge._chat_json(prompt, user)`：SSRF 端点守卫 + 重试 +
  DEEPSEEK_API_KEY 同源，引擎零 API 管线。
- **失败语义**（gate-bench 口径）：无 key/调用失败/配额超限 → **放行兜底**，
  错误计数挂 gate 实例（`gate_obs` 随日报上报）——API 抖动不是判定器的错。
- **每日配额** `max_daily`：超限待判，防开放世界刷爆账单。

### 决策② act 回执层（零先例之二）

- 复用 `interaction.py` 的 EVENT_TYPES/REWARD 唯一真源；引擎直插 `t_interaction`
  且 **profile_id 参数化**（主仓 record_event 硬编码 'default' 且 ref 解析不到即炸
  ——引擎条目独立成域）。
- 行级幂等 = act_inbox 同款 reason 前缀查重；`legacy_item_id="i<raw_id>"`
  沿既有约定，条目未成话题也能挂回执。
- **did N 锚**：日报行序持久化到 `t_runtime_config`（键含日期），`--did N` 按行
  记 ✅；重跑日报沉底已办/负回执条目，👀 touch 永不沉（未观测≠负样本）。
- 三条保真纪律：touch=0.0 / 负反馈双写（主仓通道，引擎 v1 沉底仅在自身日报）/
  reason 前缀协议（`engine:<profile>:<date>#n`）。

### 决策③ 治理注入化：一行参数换多领域

`source_health.evaluate` 增加 `signal_fn` 参数（**缺省=guards.is_ai_signal，
主仓行为逐字节不变**，704 测试证明）。引擎按 profile 强信号词生成领域信号函数
注入 S4。`source_value` 的先验基率 0.0403 是羊毛金标拟合值——换域出数可以，
prec_hat 列**须重拟合后方可采信**（函数返回值显式携带警告）。

## 验收证据（2026-10-02 全部真跑）

1. **LLM 真判**：DEEPSEEK key 可用，教育域 97 条真判（45 成功 + 52 失败如实计数，
   配额 97/100）；失败兜底路径同轮验证（后续运行 key 抖动 → 97 fallback，词表闸
   结论无损）。
2. **回执闭环**：`--did 1` 记 ✅ → 重跑日报该条沉底带 `['act']` 回执 → did 锚
   渲染正确（`1. [did 1]`）。
3. **护城河当场闭环**：`--eval` demo 金标（10 条 ai 血统）→ P83.3/R100 → 评测
   抓出误放「获奖名单揭晓」（已截止回顾）→ profile 硬拒词补「获奖名单/名单揭晓」
   → 版本 `c87752368f3b`→`28b66ead814d` → **P100/R100**，30 秒完成
   评测驱动改进的完整一圈。
4. **治理报告**：`--governance` dry-run 出四信号阶梯报告（demote 建议只报告
   不动库）；S4 用教育词表计算脱轨。
5. **双仓回归**：主仓 704 全绿（含 source_health 注入化）、引擎 38 全绿。

## 已知成本与待办

- **LLM 判定无跨运行缓存**：每轮日报重判全量（单轮被 max_daily 封顶）。待办：
  判定缓存表（t_wool_judge 的引擎泛化版，键=prompt 版本+content_hash）。
- S4 信号文案仍写死「AI命中」字样（注入后语义是领域词命中）——纯展示，下轮顺手。
- 词表全量外置批 1-6（六批次方案见 specs/002 调研附录）未动，下轮。
- gold_base_rate 换域重拟合：教育金标积累后执行。

## 与竞品的差异定妆（开源叙事用）

| 能力 | TrendRadar 62.6k★ | newscope | open-aggregator | news-llama | **radar-engine** |
|---|---|---|---|---|---|
| 自觅食信源 | ❌（newsnow 手配） | ❌ | △（Farcaster 发现） | ✅ 五级渐进 | ✅ scout 循环+人工准入 |
| 可评测闸门 | ❌（AI 筛选+关键词回退） | ❌（偏好摘要黑盒） | ❌ | ❌ | ✅ 金标注 P/R 一条命令 |
| 行动回执治理 | ❌ | △（like/dislike→prompt） | ❌ | △（source_health 表） | ✅ 四态回执→沉底→熔断/复活 |
| profile 多领域 | △（时段切换） | ❌ | △（prompts 分文件） | ❌ | ✅ 换 JSON 不改码 |
| 部署 | Docker | Go 单机 | Next.js | 单机 | **stdlib+SQLite 零依赖** |
