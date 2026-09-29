# ADR 0007：金标注校准台（gate-eval）——判断器的可重放评测

- 状态：已接受（2026-09-29，AIHOT 对标研究落地；原稿为心跳自动化 agent 起草、编号与 ADR 0006 撞号，同日用户批准采纳并改号 0007。**落地状态：仪器已实现**——`scripts/gate_eval.py` + `radar.py gate-eval` + 影子层④挂钩 + `tests/test_gate_eval.py` 17 项，第一轮基线报告 `reports/gate_eval_2026-09-29.md`；代码待用户提交）
- 关联：README §〇 宪法（§〇.3 反幻觉三闸、§〇.4 膨胀出口/兜底判据 §六.1）；ADR 0004（排序判决）、ADR 0005（核验进管线）；`scripts/gate_eval.py`（已实现）、`scripts/wool_shadow.py`、`scripts/radar.py`
- 外部来源：AIHOT（github.com/KKKKhazix/AIHOT）的 gold.jsonl 校准方法学与「提示词版本=内容哈希」

## 背景（Context）

影子筛选层（spec 2026-09-26 R07-R09）只记录不评测：改一轮闸门词表要等 ≥7 天影子观察期，且没有量化对比；43.5% 纯度自报被实测证伪（2026-09-26）说明判断器缺外部对照时会自欺。宪法 §〇.3 反幻觉三闸管「产出」，不管「判断器本身」。

调研（2026-09-29）确认两块既有地基：

1. **guards 是可离线重放的纯函数**（`ItemCtx` + 词表常量，无网络无时钟；`tests/test_guards.py` 即纯函数测试）；
2. **行为真值已积累**：`t_interaction`（act，最强）、`t_feedback`（有用/薅到了/已领取=正；骗局/无关=noise=纯度负）、`t_translation`（重放未译闸所需译文）。

缺的只是把两者接起来的仪器：金标注集 + 离线重放评测台。

## 决策（Decision）

1. **校准目标 = 纯度拒绝闸**（真值口径）：`guards._hard_drop` + `digest._gate_reject` + `digest._main_news_reject` + `digest._has_chinese`。B 层三正则准入（`_WELFARE_HINT_RE` 等）是分层/排序考量，不是纯度拒绝，不入本台（`gate_version` 哈希范围随之只含拒绝闸词表与正则）。
2. **金标注 `data/gold.jsonl`**（gitignore 已拦 data/，个人数据不出本机）。schema 每行一条：`case_id / title / summary / source_name / category_id / gold / label_source / topic_id / labeled_at / note`。`gold ∈ {select, reject, either}`（either=两可，不计入准确率——AIHOT gold 原设计）；`label_source ∈ {act, feedback, ai, manual}` 是血统字段，报告按血统分组呈现指标（ai 弱标注不得与行为真值混算后冒充强数字）。
3. **血统规则（不变式）**：act > feedback（同条目双标时 act 胜）；feedback 负反馈里**只有 `骗局/无关/noise` 是纯度负标注**，`过期/已失效` 是生命周期判决，永不进 gold（防止「羊毛腐烂了」被标成「当初就不该收」）；仅被核验过的条目不作标注来源（闸门幸存者，进集虚高 precision）。中段难例（被拒条目）从 `t_raw_item` + `t_topic` 重放抽样，agent 预标（`label_source=ai` 弱标注）后由用户抽查复核。
4. **`gate_version` = 词表内容哈希**（sha256 前 12 位）：拒绝闸全部词表常量与正则 pattern 的规范化拼接。词表一改版本自动变，评测报告与 t_audit_log 留痕永远带版本号——「先改标准再动门槛」的每一次实验可跨版本对比。
5. **指标**：precision（闸放行者中金标 select 占比）/ recall（金标 select 中闸放行占比）/ accuracy；错例全列表（select 被拒带拒因、reject 放行）；按拒因类别分组。二元词表闸没有连续阈值，**不做门槛扫描**（AIHOT 的 40-90 扫描对应它的连续评分；这里的等价物是按拒因类别的错例消融）。报告落 `reports/gate_eval_<date>.md`，t_audit_log 落一条 `action='gate_eval'`。
6. **影子层挂钩**：`wool_shadow.shadow_report` 第④段已知样本优先读 `data/gold.jsonl`（select→wool、reject→非羊毛），无文件回退现役 KNOWN_SAMPLES。影子转正评估从「7 天人工观察」升级为「对金标注离线重放」。
7. **工作流**：`radar.py gate-eval --export`（导出自动标注 + 待标难例 `data/gold_pending.jsonl`）→ agent 预标 → `radar.py gate-eval --import`（已标条目并入 gold.jsonl）→ `radar.py gate-eval`（出基线报告）。第一轮基线 = 宪法 §〇.3 要求的外部对照交付物。

## 拒绝的替代方案（Rejected）

- **付费回执 + 预算熔断（AIHOT receipts.ts）**：无付费 API 可管——车都没有，不修停车场。触发条件：首个付费 API 落地（如 Jina 类渲染器解盯梢层 JS 页瓶颈）当日重提。
- **guards 加 UNKNOWN 第三态（AIHOT 预筛三态）**：AIHOT 的 UNKNOWN 防 LLM 预筛幻觉性 BLOCK；本闸门是确定性正则，只会误报误漏、不会「不知」。材料不足已有结构出口（翻译缺口→AI 自译、仅标题→富化抓取）。不确定性归属**标注协议**（either 桶），不归属判定器。
- **digest 榜头「本轮 N 源未按时抓取」标注**：doctor 检查块3已在喊失败源，第二嗓子是噪声；若指标证据完整性成为事故复盘结论再提。
- **热度=独立源计数+半衰期**：人气锚，与 ADR 0004「est_value 退出排序」同罪，不立项。
- **给 t_wool_shadow 加 rule_version 列**：版本记在评测报告与 audit 够用，不动 schema；影子快照未来确需版本对比再提。

## 后果（Consequences）

- 正面：闸门改动从「等 7 天影子观察」变成「10 分钟离线重放」；错例驱动的词表迭代有了可复现基线；影子层转正判据从仪式变仪器；act/feedback 数据第一次成为判断器的对照物（宪法 §〇.1 的行动账与 §〇.3 的反自欺闸在此交汇）。
- 代价：金标注的召回侧（select 标注）依赖 agent 弱标注 + 用户抽查，ai 血统的数字必须带血统标签呈现；gold 存 data/ 不入 git，换机需重导出（自动标注部分可再生成，ai/manual 标注需随库走）。
- 中性：本 ADR 只建仪器不调仪器——第一轮基线报告出来之前，不改任何词表；词表改动由基线错例数据驱动，属下一轮迭代。
