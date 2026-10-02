# ADR 0017：词表外置批 0-2 + LLM 判定缓存 + 单轮熔断

日期：2026-10-02 · 状态：已采纳并实测验收
前置：[ADR 0016](0016-general-engine-v2.md)（引擎 v2）/ [specs/002](../../specs/002-general-engine/spec.md)

## 背景与决策

ADR 0016 验收暴露两个成本缺陷：①每轮日报 LLM 重判全量（无跨运行缓存）；
②key 欠费/限流日，102 次 API 错误调用×完整重试烧穿数分钟。同日启动词表外置
六批次方案（specs/002 调研附录）中的低风险三批，为判定核心（批 4-5）铺安全网。

### 决策① 词表外置加载器（`scripts/wordlists.py`）

- 数据源 = `engine/profiles/wool.json` 的 `ext` 段——**领域知识唯一入口**（specs/002）
- **import 期回填**（非延迟加载/非全链注入）：各模块尾部 `wordlists.backfill(__name__)`
  ——wool_shadow 的 getattr 反射、测试的 `from entity import X` 全部无需改动
- 失败语义：ext/文件/键缺失 → no-op（零行为变化，逐批接入前提）；
  malformed/类型错 → **raise**（宁可炸启动不许静默半回填）；
  `RADAR_WORDLISTS_OFF=1` 全局逃生口（对拍基线/事故回退）
- 七种回填类型：tuple_str（顺序敏感）/ list_str / dict_str / dict_num / num /
  rules（quality.KEYWORD_CIRCLE 形）/ patterns（正则串 join+compile，零转义损伤）

### 决策② 字节等价不变式 + 对拍工具

`scripts/dump_wordlists.py`：`--emit` 从活代码生成 ext JSON（杜绝手抄 typo）；
`--check` 双子进程对拍（OFF 基线 vs 实况回填）repr 逐字节相等。**对拍工具上线
当天就抓到一个真错**（_CLAIM_PATH_WORDS/_ENRICH_DENY_WORDS 原生 tuple 被误标
list_str——repr 括号差异）——证明它在批 4-5（gate_version 字节等价前提）上的价值。

### 决策③ LLM 判定缓存（复用 t_runtime_config，不建新表）

键 `engine_judge_cache:<profile>:<prompt_version>:<model>`，值 {content_hash: verdict}。
**三维隔离**：profile（域）/ prompt 版本（一改=全失效）/ model（换模型=换判定器）。
容量 FIFO 2000。缓存只加速永不阻断（读写异常→照常调 API）。**评测重放路径不过
缓存**——重放纪律要求判定器现判。

### 决策④ 单轮熔断（ERROR_BREAKER_N=10）

连续 10 次调用失败 → 本轮停调 API，剩余即时兜底（下轮自动重试）。实测：
102 错误×完整重试≈5 分钟 → 10 错误熔断+92 即时兜底 = **30 秒**，计数如实。

## 验收证据（2026-10-02 全部真跑）

1. `--check` 字节等价 OK：13 受管属性，OFF 基线 == 实况回填
2. 主仓 704 全绿（四模块接线 + guards 批 0 提名均零行为变化）；引擎 51 全绿
3. 缓存管线级证明（test_second_run_all_cache_hits）：二跑 judged==0、
   cache_hits==全量、通过列表逐条一致；评测路径 4 次全现判（绕缓存验证）
4. 熔断 E2E：key 抖动日全轮 30 秒完成，gate_obs `{llm.errors: 10, llm.fallbacks: 102}`
5. emit 幂等：JSON 成为唯一真源后，改词=改 JSON，emit 仅重建

## 批次进度

| 批次 | 内容 | 状态 |
|---|---|---|
| 0 | guards 内联元组提名（_BETA/_CONTEST_TYPE_WORDS）+ 加载器 + 对拍 | ✅ 本轮 |
| 1 | quality 三表 + score 三轴参数 + entity 厂商族 | ✅ 本轮 |
| 2 | welfare_enrich 五词表 + EXPIRY 正则族 | ✅ 本轮 |
| 3 | score_core 六表（冻结 oracle，改 JSON 须同步改 oracle） | ⏳ 下轮 |
| 4 | guards 10 词表（wool_shadow 反射回填 + gate_version 字节等价） | ⏳ 下轮 |
| 5 | guards/digest 判定正则（gate_version scope 对拍 + gold 双跑） | ⏳ 下轮 |
| 6 | entity 身份层/persona/wool_judge prompt 外置 | ⏳ 另立 ADR |

## 待办

- 真 API 双跑缓存成本证明（key 稳定日复测：二跑 judged==0）
- 批 3-5（对拍工具就绪，批 4-5 需 gold 双跑等价证明留痕）
- S4 信号文案「AI命中」去羊毛字样（纯展示）
