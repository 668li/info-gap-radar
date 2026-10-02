# CLAUDE.md — Agent 会话入口

> 本文件是下次会话恢复上下文的入口，不是第二份 README。**产品唯一权威定义 = [README.md](README.md)（§〇 宪法五条最高优先级）**；领域术语唯一权威 = [CONTEXT.md](CONTEXT.md)。

## 一句话定位

AI 羊毛雷达：每天自动把全网的 AI 羊毛（免费 token/额度/限时福利）挖成一份**只报当天新货的日报**（空日诚实留白）+ 一张按需刷新的**累计总榜**，只回答「今天有什么值得花 5 分钟去薅」。

## 怎么跑

```bash
python -m unittest discover -s tests        # 全绿是任何变更的收工底线（无 pip 依赖，数量以实跑为准：2026-09-30 为 590 项）
python scripts/radar.py pipeline            # 采集→实体化→评分→核验→判定器→act收件箱→间隔自适应→心跳
python scripts/radar.py doctor              # 体检，CRIT 立即上报
python scripts/radar.py digest --search     # 🐑 每日羊毛日报：只报今天出现的信息，空日诚实留白（reports/ 下）
python scripts/radar.py board               # 📜 羊毛总榜：累计全景存货（digest --board 同义；按需刷新的纯视图）
python scripts/radar.py did N               # ✍️ act 记账：主榜第 N 行真实薅到了（唯一硬指标）
python scripts/radar.py act-inbox           # ✍️ 解析动作收件箱（data/inbox/act_*.txt 行首 ✅/❌/💾，心跳已自动跑）
python scripts/radar.py gate-eval           # ⚖️ 闸门校准台：金标注离线重放评测（ADR 0007；--export 先导出、--import 并入标注）
python scripts/radar.py gate-eval --judge   # ⚖️ 判定器校准：LLM 判定器对同一份金标出报告（ADR 0010，与词表闸同卷对比）
python scripts/radar.py wool-judge          # 🧭 LLM 四要素判定器：主榜准入+四要素抽取落 t_wool_judge（ADR 0010；--redo 重判 / --dry-run / --limit）
python scripts/radar.py scan --source-id N --dry-run  # 🔍 试抓单源：真抓→回滚零写入，扩源转正前必做（ADR 0008）
python scripts/radar.py tune-intervals      # ⏱ 间隔自适应：按 7 天产出调抓取间隔（每日一次；--dry-run 预览）
python scripts/radar.py source-health       # ⚰️ 信源死亡熔断：零新增/连续失败/结构突变/关键词脱轨 → 降频或 PAUSE（每日一次随心跳，--dry-run 预览；ADR 0009）
python scripts/radar.py sources             # 📊 信源价值榜：独占话题率 + 收缩精度 + Wilson 区间（只读；--active 只看活跃；ADR 0012）
python scripts/radar.py revive --ids N...   # ♻️ 复活 PAUSED 源：清失败计数 + 间隔回默认（默认只预览，--apply 生效；ADR 0012）
python scripts/radar.py rent                # 💰 源交租金**建议**（advisory）：只写留痕不再 PAUSE（ADR 0012；--apply 仅写 t_audit_log）
python scripts/free_registry.py            # 🎁 免费注册表 diff：OpenRouter/Vercel网关/models.dev 新增零价模型（--dry-run 预览；ADR 0012）
python scripts/entity.py --reopen-unlinked N  # 🔓 放回 N 条「processed=1 但零话题关联」的搁浅条目（ADR 0012 存量修复）
python scripts/radar.py backup              # 💾 数据资产备份：主库快照+金标注+act收件箱 → 仓库外 info-gap-radar-backups/（每日一次随心跳，保留 14 天；--dry-run=backup-dry 预览）
```

前置：Clash 开启 + `RADAR_PROXY=http://127.0.0.1:7897`（被墙源唯一通道）。真库 `data/radar_live.db`（radar.db 是 8 月只读归档）——**一切库连接走 `db.get_connection()`，禁止裸 sqlite3.connect**。

## 技术栈与约定

- Python ≥3.10 **stdlib-only** + SQLite；Node/Playwright 仅浏览器通道（可选进阶）
- 真库连接一律 `db.get_connection()`；测试用 tempfile 库，绝不碰真库
- 词表/阈值改 `scripts/guards.py` 等常量 + 配套测试样本，禁止硬编码进逻辑
- 架构决策写 [docs/adr/](docs/adr/)；每轮迭代复盘写 reports/long-run/`<日期>`/（八模块模板见 docs/retrospective/）
- **commit/push 待用户指令**（README §五 P3：push 前硬闸五件套）；frozen 归档不删不改

## 目录

`scripts/` 活模块（含 source_scout.py 信源侦察·ADR 0015：`radar.py scout --topic 领域 --keywords 词1,词2`，引擎自寻源→probe→候选入池，**只入池不自动转正**）+ browser_probe.js（浏览器通道）· `engine/`（通用信息差引擎·ADR 0016/specs/002：radar_engine 包 + profiles/wool|edu.json + prompts/，`python -m radar_engine --profile ... --demo|--did N|--governance|--eval 金标`；LLMJudgeGate 提示词外置+版本指纹；act 回执+did 锚沉底；治理 S4 信号注入化·主仓默认行为不变）· `tools/gate-eval/`（独立校准台）· `tests/` · `references/`（sources/watchlist/ontology/value_anchor 配置）· `docs/`（adr/examples/retrospective）· `reports/`（个人数据，不入库）· `.github/`（CI + issue 模板）

## 当前状态（2026-09-30）

- 提交史：9523c9b 初始 → 8e67b20 act 破零 → 893ed78 gitignore → 496e39e 文档同步 → 0326c62 ADR 0007 采纳入册 → f0d488a 金标注校准台落地 → 2fea71a ADR 0008 信源接入内化 → dde94c6 ADR 0009/0010/0011 收口。**ADR 0012 改动仍在工作区未提交**（见本节末）
- **commit/push 待用户指令**：本机 Mimosa 钩子对已核实误报（存量文件 SSRF/注入类）硬闸拦 agent 提交，管道提交通道（write-tree→commit-tree）可用但每次需向用户说明。**已知误报清单见 [docs/security-audit-2026-09-26.md](docs/security-audit-2026-09-26.md)**，其中含 `fetcher.py` 的 urlopen 区（抓取目标只来自仓库内 sources.json，非用户可控）
- ⚠️ **改 `scripts/fetcher.py` 的 `urlopen` 汇聚区会被 Mimosa 判 SSRF 高危拦截**（2026-09-30 实测两次）。该区域已有 `is_safe_host(url)` + 协议检查防护，且历史审计已核实为误报，但**门禁不可绕过**。被拦的具体需求见 ADR 0012「已知未完成」：`fetch_http` 的 2MB body 上限（截断 Cloudflare changelog 7.7MB / Vercel 3.6MB 成 0 条）与条件 GET。要动这两处先向用户说明
- **act 破零装置已上线**（2026-09-29）：`did N` 短命令 + 动作收件箱双通道；act≥10 条/30 天前 frontier/MAB/explore 冻结（ADR 0006，解冻权在用户）
- **闸门校准台已上线**（2026-09-29，ADR 0007）：金标注 data/gold.jsonl × 离线重放；2026-09-30 反馈消毒清洗后 149 条（select 仅 6——历史 select 侧 71% 是机器 verify 行灌水）。词表闸真实基线 P24/R100（reports/gate_eval_2026-09-30.md）；判定器 v3 P100/R66.7/acc98.6（judge_version b0ab02e86fb4dac2，reports/gate_eval_judge_2026-09-30.md）
- 源面：ACTIVE 118（2026-09-30 ADR 0012 后）/ 共 286 源。rsshub.app 公共实例 403 仍是死路。**盯梢层 0 抽取的根因已查明并修复**——不是 JS 墙，是 `last_crawl_at` 只在 `_store_items` 写、`page_watch` 的 baseline/unchanged 分支提前 return 绕过它，导致永远到期每 3h 重抓；ADR 0012 改为「抓到即算成功」后 9 个源恢复正常节奏
- **信源调度已去伪信号化**（2026-09-30，ADR 0012，代码已落地未提交）：①复活通道 `revive`（此前全仓没有 PAUSE 的逆操作）②交租降级 advisory 不再 PAUSE（它的输入 `last_rent_paid` 在自动化里从不刷新，2026-09-30 一次误杀 25 源含独占率最高的 5 个，已全部复活）③修间隔复利（99 源被指数饿死，最长 5.25 年一抓）④`radar.py sources` 用独占话题率取代条目数排序 ⑤`free_registry.py` 把「是否免费」改成后缀断言。测试 590 项全绿
- 影子筛选层观察期至 **2026-10-03** 前后拍板转正（判据口径=当日新增，材料 reports/shadow_*.md + promotion-eval；2026-09-29 起 ④ 段已知样本改读金标注 data/gold.jsonl，ADR 0007）
- 自动化双保险：ZCode cron（不追火，已如实记录）+ Windows 计划任务 `InfoGapRadarHeartbeat` 兜底（S4U+电池可跑，09-29 注册）
- **四态回执 + 信源死亡熔断已上线**（2026-09-29，ADR 0009）：act 收件箱行首 ✅成功/❌失败(可附原因)/🚫不适用/👀仅触达/💾收藏，行级幂等、失败原因随 reason 留痕喂校准台；信源四快信号（零新增 14 观察/21 硬死、连续失败≥3、结构指纹突变、AI 词脱轨）→ 降频×2 或 PAUSE，pipeline 6.92 挂钩。同日顺手修 tune/backup/source-health 日界守卫盲区（CN 16 点后失效，统一 CN 零点转 UTC）
- **评分标准换尺·分层判定制已上线**（2026-09-30，ADR 0010）：病根=单一加权分数兼三职 + ✅核验语义只是"页面可达" + 机器 verify 反馈污染（金标 select 侧 71% 是机器标的，清洗后词表闸真实 P24）。新结构：L0 词表粗筛降职（+非AI消费羊毛窄品牌词闸，非AI整体出榜 2026-09-30 拍板）；L1 `wool_judge.py` LLM 四要素判定器（admit/合规/what/how/amount/deadline → t_wool_judge，pipeline 6.75，admit=0 全榜移除、无判定走旧路径）；L2 排序元组序 (tier, -四要素完整度, 截止, 核验, 新鲜)；L3 gate_eval 金标导出与 purify eff 排除 `reason LIKE 'verify:%'`（历史行保留不删）。校准：判定器 judge_version=b0ab02e86fb4dac2 对金标 P100/R66.7/acc98.6（同卷词表闸 P24/R100）；漏收 t209（新用户+渠道信号边界）待 act 真值扩容后再调，禁对 n=6 样本反复调提示词。金标清洗后 select 仅 6 条——act 回执破零仍是第一优先。同日落地**四要素反哺渲染**：`digest._display_howto` 统一展示源，领取列用 judge.how 覆盖脏富化文本、est/expiry 缺失时用 judge.amount/deadline 补位，错站率指标与渲染同源（量的就是展示的）
- **双层产物：日报+总榜已上线**（2026-09-30，ADR 0011）：用户定稿「总榜=多次全流程跑出来的累计资产；日报=集中在这一天发生的事，今天发了什么羊毛就端什么，没有就诚实报告」。`digest` 默认出日报（generate_daily：当日 CN 窗口新入库过闸话题按信源分组全量端出 + 今日全量流，空日诚实留白）；`board`/`digest --board` 出总榜（generate_ledger，纯视图不再写 history/收件箱）；did N/动作收件箱锚定日报行序；doctor 产出质量读 digest_daily/digest_ledger 双审计
- 待批清单：金融拉新口径 / deny 词表收窄项 / 富化提额（不提）——最新版见 reports/long-run/ 各 final.md
