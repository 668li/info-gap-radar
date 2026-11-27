"""URL 规范化 + 双指纹（ADR 0019 阶段 2）。

为什么
------
`t_raw_item.content_hash = sha256(title|link)` 有两个结构性硬伤：

1. **标题改写即重复**：同一个链接第二次抓来时标题变了（追加「限时」「已验证」），
   哈希就变，于是同一件事以两行入库，日报里出现两条几乎一样的条目。
2. **链接带追踪参数即重复**：同一条消息经不同渠道分发时 URL 会挂上
   `utm_source=...&fbclid=...`，哈希同样变化。

而**消息被编辑**这件事我们完全不知道——Telegram 频道改个金额、官方公告改个截止日，
系统照单全收旧版本，看不出改过。

修法借鉴两个成熟系统的源码（均为零依赖可移植的做法）：

- **Miniflux**（Go, Apache-2.0）：条目主键 `SHA256(GUID, 缺省回落 URL)`，
  **不掺标题**——「不可变标识做幂等主键」；且抓取时统一剥离 utm_*/fbclid 等
  追踪参数再做规范化。
- **FreshRSS**（PHP, AGPL-3.0，仅借鉴其算法不抄代码）：内容指纹
  `md5(link+title+authors+content+tags)` 并在注释里明确**排除 date**——
  指纹的用途是感知「正文/标题被编辑」，所以任何时间戳都不能进指纹。

于是拆成两列：

- `link_key = sha256(canonical_url(url))` → 幂等主键，对标题改写与追踪参数免疫
- `content_fp = sha256(title + 正文)` → 内容指纹，排除一切时间戳

同 link_key 而 content_fp 变化 = 该条被编辑 → 更新原行并留痕，**不产生新条目**。
"""
from __future__ import annotations

import hashlib
import urllib.parse

#: 需要剥离的追踪/会话参数（前缀式 utm_* + 各家 click id）。
#: 只收「删掉不影响指向」的参数——ref/from/source 这类语义参数一律不动，
#: 删错了会把两条不同的公告合并成一条（宁可漏合并，不可错合并）。
TRACKING_PREFIXES = ("utm_",)
TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "igshid", "igsh",
    "spm", "scm", "share_source", "share_medium", "share_plat", "share_tag",
    "_hsenc", "_hsmi", "mc_cid", "mc_eid", "mkt_tok", "vero_id", "oly_enc_id",
})

#: 无 host 的 URL（相对路径）不参与规范化，避免把两个不同相对路径误并。
_CANONICAL_SCHEMES = ("http", "https")


def canonical_url(url: str | None) -> str:
    """规范化 URL：统一 scheme/host 大小写、剥追踪参数、去尾斜杠。

    刻意保守的四条边界（宁可漏合并，不可错合并）：
    - 只对带 http/https host 的绝对 URL 生效，相对路径原样返回；
    - **不排序 query 参数**（部分站点参数顺序有语义，如签名 URL）；
    - 不解析/跟踪任何短链重定向（那需要发网络请求，本模块是纯函数）；
    - **保留 fragment**（实测踩过：论坛 `.../t/topic/112199#post_5` 与
      `#post_6` 是两条不同楼层消息，去掉 fragment 会让后一条被当成前一条的
      「编辑」而覆盖原行——宁可留一条 junk 行交给话题层聚类，也不能改写已有内容）。

    **不做**的事：不剥 fragment、不合并不同 anchor（TOC 爬虫把同一站点名按
    31 个锚点抓成 31 行，那是采集适配器的缺陷，属于该修 adapter 而不是该
    在去重层掩盖）。
    """
    if not url:
        return ""
    raw = url.strip()
    try:
        p = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if p.scheme.lower() not in _CANONICAL_SCHEMES or not p.netloc:
        return raw

    scheme = p.scheme.lower()
    netloc = p.netloc.lower()
    # 默认端口与结尾斜杠不承载指向
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    path = p.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    kept = []
    for part in p.query.split("&"):
        if not part:
            continue
        key = part.split("=", 1)[0]
        low = key.lower()
        if low in TRACKING_PARAMS or low.startswith(TRACKING_PREFIXES):
            continue
        kept.append(part)
    query = "&".join(kept)

    # fragment 原样保留（见上方边界说明）
    return urllib.parse.urlunsplit((scheme, netloc, path, query, p.fragment))


def link_key(url: str | None) -> str | None:
    """幂等主键：规范化 URL 的 sha256。无可用 URL 时返 None（交回旧路径）。"""
    canon = canonical_url(url)
    if not canon:
        return None
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def content_fp(title: str | None, body: str | None) -> str:
    """内容指纹：标题 + 正文，**排除一切时间戳**（FreshRSS 同款纪律）。

    指纹变化 = 这条信息被编辑过（改金额/改截止/补领取步骤），
    是「更新原行并重新过闸」的触发条件。
    """
    t = (title or "").strip()
    b = (body or "").strip()
    return hashlib.sha256(f"{t}\n{b}".encode("utf-8")).hexdigest()