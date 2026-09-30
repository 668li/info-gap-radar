> ⚠️ 本文件为脱敏样例（真实榜单截取、用户名已替换，2026-09-28 准入倒置形态），仅演示产出格式；头部排序口径文案已同步至 ADR 0010 现行版。**2026-09-30 起本形态为「羊毛总榜」（累计全景，`radar.py board`）；日常默认产物是羊毛日报，样例见 [sample-daily.md](sample-daily.md)（ADR 0011）。**

# 🐑 AI 羊毛总榜（累计全景）· 2026-09-28

> 🎯 **最值得的已置顶；下面全量列举当前仍可薅的所有羊毛，四要素齐 > 截止近 > 已核验（排序口径见 ADR 0010/0004，¥ 估值仅展示不排序）。**
> 📌 口径（2026-09-25 定稿）：**当前仍可薅的全景**——活动没过期就一直上榜，🆕=今天新上榜。每条标注 ✅可领（富化确认）/ ⏳待确认（关键词候选，富化前别全信）/ 💀已失效。
> 🧾 榜单质量：可执行率 23%（47/204） · 核验率 4%（8/204） · 重复率 2%（4/204） · 错站率 67%（28/42） —— ⚠️ WARN：可执行率 23%＜阈值 30%、核验率 4%＜阈值 10%、错站率 67%＞阈值 30%
> 💰 估值锚：¥0.1/1M tokens（2026-09-25 校准，唯一落点 references/value_anchor.json）；所有 ¥ 均为估算，不是报价。
> 🚫 两不收（2026-09-25 你定的）：要先花钱的（返校季购机类）不收；一直都在的常青福利（新用户/永久/每日额度）不收——白给的、新出的、快过期的才叫羊毛。
> 🛡 风险类（代充/卖号/出入金/灰产）与游戏/课程蹭词硬拒不进榜。看完榜请用文末模板反馈（同源连续 3 次负反馈自动冷却）。
> ✍️ 回执四态（ADR 0009，10 秒记账）：✅成功 · ❌失败（可附原因）· 🚫不适用 · 👀仅触达 —— 打开 data/inbox/act_<日期>.txt 在行首加一个符号即可，心跳每 3 小时自动落账；主榜条目薅到了也可 `python scripts/radar.py did N`。

## 🔥 今天先领这 3 个

1. **#1428** [阿里云云工开物×挑战杯：参赛大学生每人 300 元/年 免费算力券](https://university.aliyun.com/action/tiaozhanbei) — 估¥300
   领取：university.aliyun.com/action/tiaozhanbei：学生身份认证后领取，每人每认证期一张，1年有效
   薅到了？`python scripts/radar.py did 1`
2. **#203** [招商银行运通工程师信用卡：首刷36元领MiniMax算力，最高18亿Token/月 ⚡AI信用卡](https://together.ai/blog/serving-minimax-m3) — 估¥180
   领取：招商银行App→申请运通工程师信用卡→大专以上学历→核卡后首刷36元→三选一领MiniMax Token套餐
   薅到了？`python scripts/radar.py did 2`
3. **#148** [微信AI小程序成长计划：1亿Token腾讯混元额度+免费云开发资源](https://cloud.tencent.com/product/hunyuan) — 估¥10
   领取：从 控制台–点进去，在服务区管理页面，可以看到免费升配，然后点击“免费升配”就可以了
   薅到了？`python scripts/radar.py did 3`

## 📜 主榜（20 条，真 howto+深链准入 ≤20；四要素齐 > 截止近 > 已核验，ADR 0010）

| 状态 | 羊毛 | 类型 | 价值 | 截止 | 领取/说明 |
|---|---|---|---|---|---|
| ⏳ | #1428 [阿里云云工开物×挑战杯：参赛大学生每人 300 元/年 免费算力券](https://university.aliyun.com/action/tiaozhanbei) | 免费额度 | 估¥300 | — | university.aliyun.com/action/tiaozhanbei：学生身份认证后领取，每人每认证期… |
| ⏳ | #203 [招商银行运通工程师信用卡：首刷36元领MiniMax算力，最高18亿Token/月 ⚡AI信用卡](https://together.ai/blog/serving-minimax-m3) | — | 估¥180 | — | 招商银行App→申请运通工程师信用卡→大专以上学历→核卡后首刷36元→三选一领MiniM… |
| ✅ | #206 [农业银行Kimi联名信用卡：3笔18元领3个月Kimi Andante会员 ⚡AI信用卡](https://www.abchina.com/cn/CreditCard) | 免费额度 | 估¥18 | — | 农业银行App→申请Kimi联名信用卡→核卡后次两月内消费3笔≥18元→领3个月Kimi… |
| ✅ | #148 [微信AI小程序成长计划：1亿Token腾讯混元额度+免费云开发资源](https://cloud.tencent.com/product/hunyuan) | 内测名额 | 估¥10 | — | 从 控制台–点进去，在服务区管理页面，可以看到免费升配，然后点击“免费升配”就可以… |
| …（其余省略，全榜 ≤20 条） | | | | | |

## 📎 附录（146 条，未达主榜准入/超出席位——合规条目全量保留可见，2026-09-28 判决②）

| 状态 | 羊毛 | 类型 | 价值 | 截止 | 领取/说明 |
|---|---|---|---|---|---|
| ✅ | #176 [硅基流动：9B以下模型永久免费+学生认证送50元+企业认证送500元](https://cloud.siliconflow.cn) | 免费额度 | 估¥500 | 至2026/9/30 | 活动持续时间：2026/7/20 至2026/9/30 打开App，找到活动中心 ima… |
| ⏳ | #1371 [WorkBuddy 开学福利，可白嫖 4000 万 Token，接近 125 元](https://www.v2ex.com/t/1240510) | 免费额度 | 估¥125 | — | v2ex.com |
| ⏳ | #1342 [Muse 注册并填邀请码免费领 10 亿 Token](https://google.com/) | 免费额度 | 估¥100 | — | 领取链接: https://about.google/?fg=1&utm_source=… |
| ⏳ | #1602 [Muse 最近是真的有点火 我自己摸了一遍，发现它现在不光有免费 10 亿 Token，据说还可以直接搞到一台 …](https://x.com/symbol59/status/2103656269630538135) | 免费额度 | 估¥100 | — | x.com |
| ⏳ | #1425 [硅基流动「认证专享礼」实名领 16 元全平台通用代金券（活动至 2026-12-31）](https://aitishiku.com/api-guide/916) | — | 估¥16 | — | 硅基流动活动中心→认证专享礼→领16元券；需支付宝人脸实名+账户充值0.01元激活 |
| ⏳ | #1409 [华为云开发者空间：百万免费 Tokens 大派送（昇腾算力加持）](https://developer.huaweicloud.com/space/developerspace/tokens.html) | 免费额度 | 估¥0 | — | ai_search |
| ✅ | #204 [浦发科技菁英信用卡(云智版)：开卡申领最高30亿千问Token算力补贴 ⚡AI信用卡](https://tongyi.aliyun.com/qianwen) | 免费额度 | — | 3天 | 本帖使用社区公益推广，符合推广要求。 我申明并遵循社区要求的以下内容： 总结 **我的项… |
| …（其余省略；附录不设上限，跑 `enrich-welfare` 补真 howto/深链后可升主榜） | | | | | |

## 💀 已失效/已领完（15 条）

- #673 SomeWool 活动已领完（已领完）
- …等 15 条

---

> 📊 **勘探量**：最近扫描 2026-09-28 08:30Z · 成功 41/46 源 · 新入库 12 条 · 榜单：可领/待确认 204（主榜 20 · 附录 146 · 🆕 5）· 失效 15 · 闸门挡掉 232 条噪声/风险 · 已隐：常青 28 · 需先消费 15（白给的才上榜）

> 📮 **反馈模板**（看完榜顺手记一笔，产品只靠这个变准；act=真实薅到，是唯一硬指标）：
> ```
> python scripts/radar.py did 1   # 置顶1 #1428 阿里云算力券 真实薅到了
> python scripts/radar.py did 2   # 置顶2 #203 招行运通卡 真实薅到了
> python scripts/radar.py did 3   # 置顶3 #148 混元额度 真实薅到了
> python scripts/radar.py feedback <#id> --value useful   # 有用
> python scripts/radar.py feedback <#id> --value noise    # 不是羊毛
> python scripts/radar.py feedback <#id> --value dead     # 路径失效
> python scripts/radar.py act-inbox   # 或直接编辑 data/inbox/act_今日.txt：行首标 ✅成功 / ❌失败 / 🚫不适用 / 👀仅触达 / 💾收藏
> ```
> （`did N` 的 N=主榜自上而下第 N 行；同批主榜条目也已写进动作收件箱，改文件更省事）
