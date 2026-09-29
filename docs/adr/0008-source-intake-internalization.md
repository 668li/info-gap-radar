# ADR 0008：信源接入内化——试抓 / 信号源 / 间隔自适应（AIHOT 对标第二批）

- 状态：已接受（2026-09-29，用户指令「内化搭建护城河」；AIHOT 信源体系研究落地）
- 关联：ADR 0006（act 冻结与水位线）、ADR 0007（校准台）；`scripts/fetcher.py`、`scripts/digest.py`、`scripts/radar.py`、`scripts/db.py`
- 外部来源：AIHOT（github.com/KKKKhazix/AIHOT）信源接入流水线（docs/sources.md：试抓/参与模式/频率自适应/旧文不刷屏）

## 背景（Context）

扩源是本项目的主要增长杠杆（0929 单日 +27 源），但接入动作缺乏确定性保障：`add-source` 之后要等 pipeline 才知道抓没抓对；讨论型源（Reddit/HN）单条非羊毛却占主榜注意力；抓取间隔是 0925 手拍数字，高产源不提频、空转源不降频。AIHOT 的五道接入闸（试抓→限量→隔离→参与模式→频率自适应）证明这些环节可以解耦且每步可刹车。

## 决策（Decision）

1. **试抓 dry-run 升级为真试抓**：`scan --source-id N --dry-run` 真实走完采集→解析→去重→落库链路，事务末尾 ROLLBACK 丢弃全部写入（t_raw_item/水位线/探活状态/扫描日志零残留）；未指定 source_id 时保持旧语义（仅列待抓清单）。实现依赖既有事实：crawl_source 调用链内部无 commit，隐式事务可整体回滚。
2. **信号源 participation_mode**：t_source 新列（`editorial` 默认 / `signal_only`）。signal_only 源条目照常采集、评分、富化；其话题若**无任何 editorial 源佐证**，主榜准入判负——折叠附录区（保留可见但不占 ≤20 主榜席）。对应 AIHOT 的 `hot_signal`（只作热度证据不单独展示）；我们选附录折叠而非隐藏，遵守「宁多勿漏」。CLI：`radar.py source-mode <id|名称> signal_only|editorial`，变更留痕 t_audit_log。
3. **间隔自适应 tune_intervals**：每日一次（CN 日界守卫，同核验配额口径），按近 7 天 t_raw_item 产出调整 ACTIVE 源的 crawl_interval_minutes——高产（≥40 条/7d）减半（地板 60 分钟）、零产加倍（天花板 1440 分钟，再慢交给 rent）。**豁免整类**：BROWSER_X（ADR 0003 的 ≥12h 合规红线）、BROWSER_DISCOURSE、WEB_PAGE_WATCH（登录态/基线指纹节奏不交给自动调）、MANUAL；连续失败源不动（doctor/rent 管辖）。已 ≥天花板的源不再动。CLI：`radar.py tune-intervals [--dry-run]`；pipeline 6.9/6 挂钩（失败不阻断）。
4. **护城河定位**（回应「内化搭建护城河」）：本次内化的是接入流水线的确定性；项目的护城河本体是四个复利回路——独家过墙层（浏览器通道）、校准仪器（ADR 0007）、行动飞轮（--did）、接入纪律（本 ADR + candidates 闸）。任何单点机制都可被抄，回路的周转速度抄不走。

## 拒绝的替代方案（Rejected）

- **external HTTP 推送口（AIHOT INGEST_TOKEN）**：多租户场景的设计；本项目单人本地部署（非目标：无 Web 无服务器），`radar.py ingest` + agent 代投已覆盖，加网络监听口纯增攻击面。
- **initialBackfillLimit / 旧文 48h 归档**：防刷屏是新闻站时效逻辑；本项目全景窗口口径（能领就一直在榜），存量本来该收，闸门与三态标注管质量。
- **signal_only 话题直接隐藏**：违反「宁多勿漏」；附录折叠保留可见性。
- **提频地板低于 60 分钟 / 触碰 X 720 红线**：X 抓取频率是 ADR 0003 合规承诺，自动调参绝不越线；浏览器通道登录态抓取节奏人工把控。

## 后果（Consequences）

- 正面：扩源从「配置对不对等一周后看库」变成「30 秒试抓即知」；讨论型源可安全保留勘探价值不污染主榜；抓取注意力开始跟随产出（能者多劳、空转让路）。
- 代价：dry-run 真抓需要网络与代理在线（与正式 scan 同前置）；interval 自适应每日最多动一次，见效周期以天计；participation_mode 是新概念，误标 signal_only 会让源沉入附录——doctor 不加专检（变更留痕在 audit，出问题查 `source-mode editorial` 回滚即可）。
- 中性：三件套全部不动宪法口径；gate_version 不变（拒绝闸词表零改动）。
