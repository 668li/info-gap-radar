# 闲鱼商机捕捉决策包 · 2026-10-05/06

**性质：决策文档，不是施工令。** 本文是第 4 轮（闲鱼商机捕捉决策包）的唯一产物：把诊断轮 7 项修复整理成待用户拍板清单，每项附可复查验收口径。冻结期本轮**零代码、零配置、零选品台改动**；全部数据点为 2026-10-06 01:37–02:25（+0800）只读复测——两库均以 sqlite3 URI `mode=ro` 打开（发货库 + 雷达 live 库），雷达侧查询期间 3 小时心跳并行、零写入、零长驻进程、零共享文件改动。

上游材料：
- 判决书 `D:/闲鱼/decision-log/2026-10-03-对抗审查判决-生态桥冻结.md`（下称【判】，:39 触发条件 / :41-44 接口纪律 / :53 消息流验证）
- 计划 v2 `docs/plans/2026-10-03-radar-xianyu-bridge.md`（下称【桥】，§五口径 :157-167、§六.9 :185、§八 :206-213）
- 复盘 `D:/闲鱼/decision-log/2026-10-04-掉线风控与桌面入口闪退复盘.md`（下称【盘】，§③C 滑块空转 / §⑥ 待拍板项）
- 诊断 JSON（第 4 轮诊断轮，10-05）——本文对其关键指标逐条只读复测，不盲抄

## 一、状态一句话

**解冻判据成交 0/2、咨询 0/5 双零，不是「等待中」，是「测量装置断电」。** 根因单一：登录态断 + 自动滑块无熔断开关（【盘】§③C 定性，10-05 实证复发）——chat 流不写入则咨询永远记不进 chat_messages，token 刷新失败则擦亮持续 FAIL，搜索通道依赖同一登录态。唯一解锁项 = **用户本人恢复登录态**（【判】:53；agent 代操作只会再喂风控计数）。在此之前：

- xianyu-market-scout 不可作捕捉器本体：拉式调研人格（SKILL.md:29-37），无监听/调度/状态机制；其输出落点 briefs/ + 商机池.jsonl 正是【判】:39 明令不创建件；SKILL.md:8 冻结自锁；
- 最小闭环 = 登录态修复（用户）+ 发货库原生表只读计数（零代码）+ 既有 `选品台/需求信号.py` 节律化——本轮复核：该方法件 ≤2 查询/次、65s 间隔、JSONL 落盘、失败显式化，10-03 两次实跑 `is_real_data:true`，全部复用、零新代码。

## 二、本轮实测快照（2026-10-06 只读复测，运行层）

| # | 指标 | 判决日 10-03 | 诊断 10-05 | 本轮复测 10-06 | 判据要求 |
|---|---|---|---|---|---|
| 1 | 成交 orders | 0 行【判:3】 | 0 行 | **0 行** | ≥2 |
| 2 | 咨询 chat_messages | 0 行 | 0 行 | **0 行**（message_notifications 亦 0） | ≥5（去重买家） |
| 3 | 擦亮任务 scheduled_tasks | 0 行【判:52】 | 1 行 | **1 行**：id=1「每日擦亮-2219345533788」item_polish enabled=1 interval=24h，next_run_at=2026-10-06 10:40:00 | — |
| 4 | 擦亮执行 | 无 | 2/2 失败 | **2/2 失败**（logs id=3 @10-04 02:42、id=4 @10-05 10:07，error=`FAIL_SYS_API_NOT_FOUNDED::请求API不存在`）；此后无新执行日志 | 首次成功日起算出口 b |
| 5 | 风控 risk_control_logs | 7（10-02）/127（10-03） | 4040（10-04） | 10-05=**10**；最新 id=4184 `slider_captcha_failed` @10-05 10:33:54（trigger_scene=token_refresh）+ 密码登录滑块失败 @10:09；**10:33 后至本轮查询无新增** | 按日回落个位（长期） |
| 6 | act 破零（default 域） | 0 | 0 | **0**（t_interaction：default/impression=1897，edu/act=1＝id 2172 `engine:edu:2026-10-02#1` 引擎 E2E，非真实薅到） | 用户真实 `radar.py did N` |
| 7 | feedback 回写腿 | 0 | 0 | **0**（t_feedback 82 行全内部管道；reason 含「买家/闲鱼」=0；判后新增 6 行全为 auto-verify 类 feedback=有用） | 判:43 唯一合法回写 |
| 8 | 供给候选 t_wool_judge | 422 | 434（382拒/52收） | **481（432拒/49收），常青拒收 44**（`reason LIKE '%常青%'`）——见 §三漂移① | 环节①候选库存 |

消息通道 runtime（最新保活记录＝scheduled_task_logs id=2 @**10-04 02:17**，此后无新保活日志）：`message_stream_ready=false`、`connection_state=reconnecting`、`session_keepalive_status=auth_failed`（`FAIL_SYS_SESSION_EXPIRED::Session过期`）、`token_refresh_status=password_login_backoff_wait`（「密码登录失败退避中」）、`ws_ready=false`、`last_user_chat_at=null`（从未有真实买家会话）。与【盘】§①、「判:53」一致：**恢复与否未验证，只有真实买家消息能验证**。

需求信号现状：`选品台/需求信号.jsonl` 仍 3 行（10-03 15:53/15:54/16:16）：zcode our_rank=null（头部想要 392）、「多账号切换」our_rank=null（头部想要 2616）、人工实拍 27 浏览/0 成交；**此后无新行**（mtime 10-03 16:16）。市场快照目录本轮新增的仅有 `.mimosa/`（10-05 21:46，安全扫描工件，非市场数据）。`item_info` 1 行＝商品 1089870140151 ¥1.88「Z·SWITCH ZCode多账号一键切换」（本地缓存 updated 10-05 10:07；**闲鱼前台在架状态未验证**）。

## 三、与诊断的漂移项（本轮新发现）

1. **t_wool_judge 434→481（+47），收录 52→49**：诊断轮（10-05）与本轮（10-06）之间表仍被改写——心跳自动化或质量任务并行所为，**归属未追**。不影响桥决策（供给端候选持续存在），但两个会话引用该数时必须各报各的实测值与查询口径。
2. **scheduled_task_logs 时区双轨嫌疑**：scheduled_tasks.last_run_at=2026-10-05 **18**:07:07 与其对应日志行 id=4 created_at=10-05 **10**:07:07 恰差 8h，疑 UTC/CST 双口径混存。**未验证**；引用执行时刻时注明取自哪个字段。
3. 诊断引用的代码行号已漂移（工作树多轮并行修改），本文以本轮实查为准：`scripts/interaction.py:29` EVENT_TYPES 无 'did'（did 落库为 act）、`:91` 未知类型抛错、PROFILE_DEFAULT 硬编码写主仓；`scripts/feedback_engine.py:37` SOURCE_COOLDOWN_MINUTES=1440；`scripts/digest.py:3223` record_did、`:3315` CLI 挂接；`scripts/radar.py:383` did 子命令、`:1199` 分发。结论不变：**did 接口与 feedback 通道至今零真实使用**。

## 四、待用户拍板清单（按优先级；每项一句话即可生效）

### A【P1 · 用户本人】恢复闲鱼登录态，并复核擦亮链路 —— 唯一解锁项
- **决策句**：用户按 `动手清单_用户本人操作包_2026-10-03.md` /【盘】既有流程完成一次扫码登录（一次成功、不反复试，避免再喂风控计数）。
- **复核三件事（恢复后即可查，SQL 见附录）**：
  ① 擦亮归因三分：scheduled_task_logs 出现 `status='success'` 且 raw_response 含 `"polished": 1` 的 item_polish 行 → 若仍 `FAIL_SYS_API_NOT_FOUNDED` 则擦亮 API/商品下架问题坐实，与登录无关；
  ② runtime `message_stream_ready=true`；
  ③ 真实买家发一条咨询后，chat_messages 出现 `direction='receive'` 行（判:53 同判）。
- **层**：未验证（等用户动作）；agent 不代操作。

### B【P2 · 用户拍板】滑块熔断开关：给上游 XianyuAutoAsync 提补丁（连续失败 N 次停用自动滑块改人工通知）
- **依据**：【盘】§⑥ 停止做/新增做既定待拍板项；risk_control_logs 实证 10-04=4040、10-05 复发——每次重试都是一条自动化证据，是登录态反复被打死的根因。不拍板则 A 修复后掉线必然复发。
- **影响面**：上游第三方 AGPL 引擎文件（引擎级改动），影响自动回复/保活全链路；建议先 git 化或补丁记录再改，排 A 之后实施。
- **验收**（【盘】§⑥ 既定）：重启后 60s 内无 slider_failed 新增 + 收到人工通知；长期 risk_control_logs 按日计数回落个位。

### C【P2 · 用户一句话】追认选品台判决后新增件的冻结边界
- **现状**（本轮 ls 复核）：判决（10-03 08:22）后选品台新增 4 件——需求信号.py 15:52、第二商品草案_核验服务.md 15:55、listing优化草稿_ZSWITCH.md 16:09、需求信号.jsonl 16:16，另有 .token；**商机池.jsonl 与 briefs/ 至今不存在（find 复核），判决字面两条仍守住**。
- **分歧点**：第二商品草案自称「不走调研员商机流程」，但其商品定义（雷达总榜精选持续更新网盘链接）与雷达劳动直接相连——「选品台规格冻结」字面与店主自营运营现实出现口径漂移，不追认则每次心跳自动化与诊断都会重撞这条边界。
- **二选一**：① 追认为店主自营 Z·SWITCH 运营动作，不受调研冻结约束（第二商品草案是否走 xianyu-auto-shop 七阶段一并定）；② 清理回冻结态。
- **落点**：decision-log 新增追认记录 +【桥】以 v3 勘误或批注指向该记录，双口径不再并存。

### D【P2 · 用户一句话】出口 b 窗口起算口径：自擦亮首次成功日起算
- **依据**：【桥】:166 出口 b＝「擦亮任务落地后 ≥30 天 orders/chat_messages 持续 0 行」→ 但任务 10-03 已建、0 次成功——按「建任务日」起算，30 天止损窗会在曝光杠杆实际为 0 的状态下走完，得出「商品形态不匹配」的**假阴性**。
- **验收**：起算日=scheduled_task_logs 首条 `status='success'` 且 task_type='item_polish' 行的 created_at（可复算）；记录进 decision-log。失败期不计。

### E【P3 · 用户认可】触发计数口径正式认可（判:39 未定义，【桥】:157 标注「须用户认可后生效」）
- **建议口径**（chat_messages 有 sender_id/direction、orders 有 order_status/pre_refund_status/platform_paid_at，本轮 schema 实查支持）：
  - 起算 2026-10-03（判:39 生效日），累计无截止；
  - 成交＝orders 去重 order_id、order_status ∈ (已付款, 已完成)、排除退款单（**pre_refund_status 值域未验证**：表 0 行无样本，首单落地时回填口径）；
  - 咨询＝chat_messages 去重 sender_id、direction='receive'、排除本人/agent 测试消息。
- **验收**：现场只读 SQL（附录 §F2/F3）双人复算一致。

### F【P3 · 提案，冻结期不落码】触发检查节律：心跳自动化顺带一条只读计数
- **内容**：每次既有 3 小时心跳顺带跑一条 mode=ro 计数 SQL（orders/chats/最近擦亮结果），输出一行到心跳日志，如 `bridge: orders=N chats=M last_polish=failed`。不建脚本、不落仓库新文件（【桥】:185「现场 SQL 等价」既定）。
- **约束**：动 `scripts/scheduled_heartbeat.ps1` 前必须 git status + 看 mtime 避让心跳窗口（该文件 mtime=2026-10-05 22:55，多轮并行修改中），且属用户批准事项；**本轮未动**。
- **验收**：心跳日志出现该行且 `git diff` 仅含该只读段；连续 3 个心跳周期稳定输出。

### G【P3 · 文档一行，需用户授权】修正 D:/闲鱼/README.md:7 时效失效状态行
- **现状**：该行仍写「已运营（2026-10-03）：…账号在线…每日擦亮任务 10:37、消息通道 healthy」——已被 10-04/10-05 实测推翻（登录死、擦亮 2/2 失败、消息流 recovering），会误导下一个会话按健康态决策（教训#12 同型：外部服务能用有时效）。
- **建议替换**（授权后一行改完）：追加「截至 2026-10-05 实测：登录态断（Session过期+密码登录退避）、擦亮 2/2 失败（FAIL_SYS_API_NOT_FOUNDED）、消息流 recovering；恢复后更新本行」，附证据日期。
- **本轮未改**：仓库外文件，诊断明示需用户授权。

## 五、本轮明确不做（冻结纪律对照，逐条有据）

1. 不创建 `商机池.jsonl` / `briefs/`——【判】:39；本轮 find 复核两者不存在，现状合规。
2. 不派真实调研任务、不动 xianyu-market-scout——SKILL.md:8 自锁 + 三重错位（§一）。
3. 不写触发检查脚本进仓库——【桥】:185 现场 SQL 等价。
4. 不建闲鱼产品代码、不动选品台任何文件——本轮 ask 明示 +【桥】:3 冻结期施工量 0（本文档为 ask 显式授权的唯一例外产物）。
5. 不动 D:/闲鱼 任何文件（README/decision-log 均用户授权件）。
6. 不给 scheduled_heartbeat.ps1 加计数段——F 待批。
7. 零在线 LLM 依赖——判定器 402 停摆，本文全部结论为 SQL/文件只读实测。

## 六、验收 SQL 附录（全部只读：sqlite3 URI mode=ro；模式串参数绑定）

```sql
-- F2 成交（判据①）：去重订单、排除退款（pre_refund_status 值域首单落地时回填）
SELECT count(DISTINCT order_id) FROM orders
 WHERE order_status IN ('已付款','已完成');

-- F3 咨询（判据②）：去重买家、买家发起、排除测试
SELECT count(DISTINCT sender_id) FROM chat_messages
 WHERE direction = 'receive';

-- D 出口 b 起算日：擦亮首次成功时刻
SELECT min(created_at) FROM scheduled_task_logs
 WHERE task_type = 'item_polish' AND status = 'success';

-- F 心跳一行计数（mode=ro 打开后三条各取一值拼一行）
SELECT (SELECT count(*) FROM orders),
       (SELECT count(*) FROM chat_messages WHERE direction='receive'),
       (SELECT status FROM scheduled_task_logs
         WHERE task_type='item_polish' ORDER BY id DESC LIMIT 1);

-- 风控按日（B 长期验收）
SELECT substr(created_at,1,10) AS d, count(*) FROM risk_control_logs
 GROUP BY d ORDER BY d;
```

## 七、未验证项（如实声明，不填猜）

1. `FAIL_SYS_API_NOT_FOUNDED` 归因三分（登录死 / 擦亮 API 失效 / 商品已下架）——A① 恢复登录后复核。
2. ¥1.88 商品闲鱼前台在架状态——本轮只有本地缓存（updated 10-05 10:07）。
3. 消息流是否恢复——需真实买家消息，用户本人（判:53）。
4. 「第一单作战计划」原文未找到——需求信号.py 头注引用，本轮 ls/find D:/闲鱼 全目录无此文件名，可能在会话记忆中。
5. 出口 b 的 30 天窗口因擦亮从未成功而尚未起算。
6. t_wool_judge 434→481 漂移归属（§三①）。
7. scheduled_task_logs 时区双轨（§三②）。
8. orders 退款排除字段值域（§E，表 0 行无样本）。

---
*本文证据源：2026-10-06 01:37–02:25 只读复测命令与输出（两库 mode=ro 查询逐条在案）、`D:/闲鱼/选品台/` ls+读文件、【判】【盘】【桥】原文引用、scripts/{interaction,feedback_engine,digest,radar}.py 本轮 grep 实查行号。*
