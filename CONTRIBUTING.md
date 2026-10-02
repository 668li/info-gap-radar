# 贡献指南 · CONTRIBUTING

> 这个项目由 AI agent 自主迭代，有一部[写下来的宪法](README.md#〇宪法五条最高优先级)。
> 人类贡献者同样受它约束——这正是它有趣的地方。改动前请读完五条，尤其是第 4 条：**新功能默认拒绝**。

## 环境准备

```bash
git clone https://github.com/<user>/info-gap-radar.git
cd info-gap-radar
python -m unittest discover -s tests   # 277 个测试，应全绿（Python ≥3.10，无 pip 依赖）
```

不需要数据库——测试用 tempfile 自建库。**绝不要**用 `data/` 下的真库调试（那是运行者的个人数据）。

## 提什么 PR 值得欢迎

| 类型 | 说明 | 验收标准 |
|---|---|---|
| 🐛 缺陷修复 | 词表误伤、解析失败、时区/幂等问题 | 必须先有失败测试再修（TDD），修复后全绿 |
| 📡 新信源 | 公开可抓的羊毛源（TG 频道/V2EX 节点/官方活动页） | 走 `references/sources.json` 增量注册；抓取行为符合 [README §八合规披露](README.md#八抓取与合规披露宪法-_5) |
| 📖 词表修正 | 误杀真羊毛 / 漏放噪声 | 词表只改 `scripts/guards.py` 常量 + `tests/test_guards.py` 回归样本，**禁止**硬编码进逻辑 |
| 🌍 英文羊毛 | 英文源适配/英文词表补强 | 中英同权是护城河，测试必须覆盖英文样本 |
| 📄 文档 | 翻译、示例、纠错 | 文档不写易变数字（宪法 §〇.2），阈值以代码/配置为落点 |

## 不会合并的 PR

- 新功能（除非先过「这能多薅到一只羊毛吗？」判据并在 issue 里获得批准）
- Web UI / 云端 / 多租户（README 非目标，宪法级）
- 引入第三方 Python 依赖（stdlib-only 铁律）
- 触碰 `data/`、`reports/` 或任何个人数据
- 反向修改 README 迁就代码行为（治理规则：改代码向文档对齐）

## 加一个信源的最小流程

1. 确认源公开可抓（或明确披露登录态依赖），跑通一次 `python scripts/radar.py add-source --help`
2. 在 `references/sources.json` 增量注册（channel/interval/keyword_filter）
3. 跑一轮 `scan`，确认条目入库且过纯度闸门
4. PR 里附：源 URL、抓取通道、首轮条目数、羊毛命中样例

补充纪律（2026-09-30 ADR 0012 之后）：

- **F1 试抓必做**：`python scripts/radar.py scan --source-id N --dry-run` 真抓→回滚零写入，扩源转正前必过。**新适配器里禁止出现 `conn.commit()`**，否则试抓静默失效。
- **判断该不该加，先看独占率不看条目数**：`python scripts/radar.py sources`。条目数会把复读机排在首发者前面。
- **体积上限 2MB**：`fetch_http` 的 `resp.read(2_000_000)`。超限的 feed 会被截断成不完整 XML 而**静默解析出 0 条**（Cloudflare changelog 7.7MB / Vercel 3.6MB 实测中招）。加入前先看响应体大小。
- **接登记价格类数据时**：免费判据按后缀（`:free` / `-free`）不按 0 值——见 `free_registry.py` 模块头。
- **不接的源要说清原因**：什么值得买（腾讯验证码，打码=规避反爬）、linux.do / NodeSeek 的 Discourse 端点（Cloudflare JS 挑战）、知乎 v4 API、Discord 任何 self-bot。拒绝的源要留痕，不静默丢弃。

## 提交纪律

- 一个 PR 一个行为变更
- commit message 用一行说清「行为变更 + 证据」（测试名或真库数字）
- `python -m unittest discover -s tests` 全绿是收工底线（CI 会跑 3.10/3.12 双版本）

## 对 AI agent 贡献者的特别条款

如果提交由 AI agent 生成：请在 PR 描述里说明 agent 的角色与人类审核点。
本仓库的实践是「对抗式审查先行」——欢迎在描述里附上你的自审查发现，我们会当真的看。
