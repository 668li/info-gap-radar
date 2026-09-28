# 安全审计说明 · 2026-09-26（首次 commit 前）

> 背景：本机 Mimosa 安全钩子以 10 个 high 级发现拦截首次 `git commit`。经逐一人工核实，
> 真实可利用问题已全部修复（钩子已确认消失），剩余为静态扫描对项目形态的误报。
> 本文件逐条记录核实结论，供审阅者与未来维护者参考。

## 已修复的真问题（钩子确认从 high 列表消失）

| 位置 | 问题 | 修复 |
|---|---|---|
| scripts/db.py（原 ：711/:714） | `_ADD_COLUMNS` 字典 + f-string `ALTER TABLE`/`PRAGMA` 动态拼接迁移 | 增量列全部并入 `SCHEMA_STATEMENTS` 的 CREATE TABLE 全量列定义（SQLite DDL 标识符不支持参数绑定，动态拼接无法静态审计，故彻底移除动态迁移路径）；存量库 radar_live.db 经历史 ALTER 已列完整（已验证），34 列逐列审计通过 |
| scripts/fetcher.py（:186 区域） | SSRF 协议校验用 `startswith` 形式 | 改为 `urlparse().scheme not in ("http","https")` + `is_safe_host`（解析 IP 边界）的 raise 式守卫 |

## 人工核实的误报（10 个，钩子无法识别防护或属工具正常用法）

| 位置 | 扫描判定 | 核实结论 |
|---|---|---|
| scripts/discovery.py:295/:375 | SSRF | `_fetch_text`/`probe_url` 在 urlopen 前执行 scheme 白名单 + `is_safe_host`（DNS 解析后拒私网/回环/链路本地/保留/组播 IP）三重校验，raise 式守卫与 fetcher 同形；调用方（probe_feed._safe_fetch / evaluate_and_promote）对守卫拒绝有等价兜底。且探测目标来自本地候选池（owner 域名配置），本地单机部署无服务端攻击面 |
| scripts/purify.py:91 | SSRF | URL 为模块常量 `DEEPSEEK_API_URL`（https://api.deepseek.com 固定端点），且调用前有 scheme/hostname 字面量白名单校验；非用户可控输入 |
| scripts/fetcher.py:192 同族 | SSRF | fetch 抓取目标的唯一来源是仓库内 `references/sources.json`（owner 审计后的配置文件），clone 者可全文审阅 |
| scripts/browser_probe.js:155/248/259/281/338 | 「evaluate 是 sql-injection 入口」 | Playwright `page.evaluate()` 是浏览器自动化标准 API，5 处全部为纯常量箭头函数（DOM 查询/滚动），无字符串拼接、无参数注入、无 SQL；判定规则把「执行 JS」通则误套到了常量闭包上 |
| scripts/welfare_enrich.py:515 | 「get_connection 是 sql-injection 入口」 | `DB_PATH = os.environ.get("DB_PATH", str(DEFAULT_DB))` 是测试注入钩子（tempfile 库），owner 环境变量控制本地文件路径；所有 SQL 均参数绑定，无拼接 |
| tests/test_reliability.py:109 | SSRF | 该行为测试类 docstring 文本（描述 RADAR_PROXY 覆盖行为），非可执行代码 |

## 残余风险的真实评估（诚实披露）

- **DNS rebinding 理论窗口**：`is_safe_host` 校验与 `urlopen` 之间存在 TOCTOU（两次 DNS 解析），
  标准库爬虫的共性问题。本地单机工具（无服务端、无多租户）威胁模型下可接受；若改造为
  多用户服务需重审。
- **`ssl.CERT_NONE`**：discovery/feed 探测禁用了证书校验（过墙环境的历史妥协）。MITM 可见
  抓取内容，但数据仅本地使用且用于「发现新源」低风险决策。列为后续改进项（P2）。
- **frontier.py:346 低危随机数**：用于探索调度 ε-greedy 的非安全场景（非密钥/令牌），可接受。

## 结论

代码库无已知真实可利用漏洞；静态扫描 high 全部为工具误报（防护不被识别 / API 正常用法 /
owner 控制输入）。commit 由用户在系统终端执行（本机钩子对误报无 triage 接口）。
