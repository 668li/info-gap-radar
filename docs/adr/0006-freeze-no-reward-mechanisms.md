# ADR 0006：act 破零前冻结无奖励机制（frontier/MAB/explore）

- 状态：已接受（2026-09-29，三镜头对抗审查会合判决：ljg-think 追本 / karpathy-perspective / ljg-rank 降秩）
- 关联：README §〇 宪法（§〇.1 act 唯一硬指标）；ADR 0001（冻结删除政策）、ADR 0002（frontier 假设引擎）、ADR 0004/0005；`scripts/db.py`（frozen_no_reward）、`scripts/frontier.py`、`scripts/prospect.py`、`scripts/fetcher.py`、`scripts/radar.py`、`scripts/doctor.py`

## 背景（Context）

2026-09-29 三镜头审查在同一个点会合：**act=0 是系统唯一硬指标的零**（t_interaction 停在 08-17，59 条反馈几乎全是 agent 自说自话），而 reward 分母为零的机制运行只是装饰。实证数字：

1. **frontier**：3 天生成 151 条假设，95% 永久 pending（生成速率约为消费速率 8 倍）；唯一端到端成功案例 nodeloc 证明机制真实，但泵小一个量级。
2. **explore**（t_explore_task）：58% cancelled，最后一次 done 停在 2026-08-21——此后五周零完成。
3. **MAB**：臂=已有源、奖励=已有话题均分——act=0 时分母为零，UCB 排序是装饰品。
4. 追本结论：工具不创造欲望，工具放大欲望；欲望为零时，放大器放大的是零。降秩结论：无奖励闭环是三根根柱之一——没有真实动手就没有真值回流，没有真值回流，一切「智能调度」都在空转。

同期 P0 已把 act 记账通道修好（`did N` + 动作收件箱，2026-09-29），破零的路径已铺。

## 决策（Decision）

1. **冻结范围**：frontier 假设生成与站点播种（`frontier.generate`/`plan`/`seed_candidates`/`run_pipeline_phase`）、explore 派单（`prospect.plan`）、MAB 排序（`fetcher.run_scan` 的 mab_order 分支）。**不冻结**：`frontier record_result` 与 `prospect harvest`（回填是喂奖励，不消耗预算，恰恰是解冻的前提数据）。
2. **开关实现，不删码**：`db.frozen_no_reward(conn)` 读 t_runtime_config 键 `adr0006_freeze_no_reward`；**键未写=冻结（默认）**，显式写 `off` 才解冻。冻结语义按 ADR 0001：不删、不改结构、不进新功能，模块处置表标注冻结状态。
3. **解冻条件**：近 30 天 act ≥10 条，且由用户显式批准（写配置或明示 agent 写配置）——与 ADR 0001「删除权在用户」同构，agent 不得自行解冻。
4. **doctor 可见性**：核验反哺检查（7.6）与反馈闭环检查（7）已覆盖奖励回流健康；frontier 冻结期间 pipeline 日志明示「ADR 0006 冻结中」，不静默。

## 拒绝的替代方案（Rejected）

- **直接物理删除三模块**：违反 ADR 0001 流程（冻结满 90 天才提请删除，且删除权在用户）；且 nodeloc 案例证明 frontier 机制真实，解冻后可复用。
- **保持运行等 act 自然破零**：装饰机制每天烧 pipeline 时间与日志注意力，产出的 pending 队列越积越大（已 95% 搁浅），解冻时先得还债——冻结即止损。
- **用 agent 自评当奖励分母**：43.5% 纯度自报被实测 20-26% 证伪——自评会腐化，不构成真值回流。

## 后果（Consequences）

- pipeline 每轮少跑生成/播种/派单三步，日志出现「ADR 0006 冻结中」——这是**预期行为**，不是故障。
- act 破零后解冻，机制恢复的入口不变（CLI 与 pipeline 挂载点原样保留）。
- 若 90 天后 act 仍为零且用户提请，三模块按 ADR 0001 走删除流程。
