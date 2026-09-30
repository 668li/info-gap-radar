# ⚠️ 本仓库不是 skill —— 这是一个项目

info-gap-radar 是一个自主迭代的**项目**（目标：开源到 GitHub），不是 skill。此前把它做成 skill 是定位错误，已于 2026-09-25 纠正。

**产品唯一权威定义见 [README.md](README.md)**（§〇 宪法五条为最高优先级）。本文件禁止添加产品逻辑或定位叙述，只保留自动化契约。

## 每日活链路契约（自动化专用）

```
# 前置：Clash 保持开启，进程设 RADAR_PROXY=http://127.0.0.1:7897
python scripts/radar.py pipeline        # 采集（含官方页盯梢 WEB_PAGE_WATCH）→实体化→评分→核验→判定器→心跳
python scripts/radar.py doctor          # 体检；有 CRIT 立即上报用户
# 【真值核验，每轮必跑】对当日榜单头部 ≤10 条做外部核实（2026-09-26 立项，治理"act 0/30天"）：
#   ① 读 reports/ 当日羊毛日报_*.md（无则羊毛总榜_*.md）的置顶+前 10 条（#id + url + 领取路径）
#   ② 逐条 WebFetch/WebSearch 实地核验：URL 与内容相符？活动在期？领取路径真实存在？
#   ③ 结论走 feedback 入库（枚举是中文）：URL 张冠李戴/查无此活动→无关；已过期/已领完→已失效；
#      实证在期→有用。核验不了的保持 ⏳ 不动，不许凭空打标。
#      回填统一走差分命令：python scripts/radar.py verify --topic-id N \
#        --status 可领|已领完|信息不足 [--expiry X --value-cny N --howto "..."] --note "证据"
#      （变化才写福利字段并更新 last_verified_at；核验不了传 --unverified 仅留痕）
#   ④ CRIT 级发现（榜单头部大额假羊毛/状态错标）连同证据立即上报用户。
# AI 自译补 t_translation 翻译缺口
# 【搜索层，必跑】走既有 prospect 编排（勿裸 ingest）：
#   ① python scripts/radar.py prospect plan   → 取探索任务（假设前沿 frontier 假设排最前）
#   ② 假设前沿条目（kind=frontier，带 hypothesis_id）优先搜，搜完必回填（空手也回填）：
#      python scripts/radar.py frontier result --id N --wool K --evidence "羊毛URL/标题"
#      （wool=本次搜到的可领羊毛条数；只搜不回填 = 前沿失明，进化选择会失灵）
#   ③ 按任务 + references/watchlist.json 的 search_playbook 搜索开放网页
#   ④ 命中的羊毛用 python scripts/radar.py prospect harvest 回填（或 ingest --task-id）
#      ⚠️ harvest 只喂真羊毛（有可领取路径的条目）——只发现新站没有羊毛时，改用
#      python scripts/radar.py candidates add <域名> --name "站名"
#      严禁把导航页/聚合站当"发现"走 harvest 入库（2026-09-26 回测事故：9 条聚合站污染 topic 池）
#   ⑤ 发现新官方活动页 → 加进 watchlist.json 的 watch_pages（scan 自动消费）；
#      `frontier status` 的「盯梢建议」（no_feed 站点）人工判断后才进 watchlist，不自动改
python scripts/radar.py digest --search   # 🐑 羊毛日报（默认，只报当天；--board=累计总榜；--legacy=旧四席）
```

- 盯梢报警处理：scan 出现「【盯梢】…页面有更新」条目 = 对应官方页变化，agent 必须人工核查页面，把具体羊毛 ingest 并在反馈里说明。
- **X 通道（BROWSER_X，ADR 0003）**：登录态在持久化 profile `data/x_profile/`（gitignore 已拦）。首次/失效引导：跑 `node scripts/browser_probe.js xlogin`，用户在弹窗手动登录一次即可；抓取报「跳转 /login」同理。频率红线 720min，只读不互动；报 Rate limit = 降低频率，不重试。
- **搜索留痕（硬要求，2026-09-25）**：每轮搜索（search_playbook 或 prospect.plan 任务）执行后必须逐词调 `python scripts/radar.py prospect record "搜索词"`（prospect.record_query 落库）——搜索不落痕 = 视为没搜，doctor 复用该记录防空转。frontier 假设搜索同样须 record（生成侧会自动跳过已搜词，留痕防重复烧钱）。
- 快速扫（每 3 小时）：`radar.py scan --respect-interval`（只抓到期高时效源）+ 一轮 enrich-welfare。影子层随 pipeline 自动跑（5.6 步）；无 pipeline 时手动 `radar.py shadow-run`（影子模式不投递），观察期对比看 `radar.py shadow-report`。
- 自动化归属：ZCode 定时自动化 automation-f02f1eca（每 3 小时心跳自判）。WorkBuddy 旧任务 576aca2e 已退役，待用户侧确认停用。
- 产品判据（铁律/非目标/两不收/评分口径）一律以 README.md 为准，此处不复述。
