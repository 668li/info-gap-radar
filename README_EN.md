# 🐑 AI Wool Radar · info-gap-radar

[中文](README.md) | English

> **A self-running radar that digs today's AI freebies out of the whole web for you — free tokens, free credits, limited-time offers, beta slots. It answers exactly one question: "What AI freebie is worth 5 minutes of my time today?"**

**Zero third-party Python dependencies** (stdlib + SQLite) · Local-first · Your data never leaves your machine · Delivered as one markdown file

|[Sample output](docs/examples/sample-digest.md)|[How it works](#-how-it-works)|[Quick start](#-quick-start)|[Why not just follow lists?](#-why-not-just-follow-lists)|[Scraping & compliance](#-scraping--compliance)|
|---|---|---|---|---|

> ⚠️ **Honesty first**: this project was built for a Chinese-market information environment (linux.do, Telegram deal channels, V2EX, Chinese cloud vendors' free-tier pages). The pipeline itself is language-agnostic (Chinese/English wool is treated equally — a silent-drops-English bug is exactly what the shadow layer was built to prevent), but out of the box its sources, wordlists and digest rendering are Chinese-facing. If you want an English-market version, the extension point is `references/sources.json` + `scripts/guards.py` wordlists.

## What it is

An **autonomous information-gap radar**: multi-source collection (Telegram deal channels / linux.do wool board / V2EX / Reddit / GitHub awesome repos / official promo-page watch / optional AI searcher) → wool-purity gate → value estimation → a **daily wool digest** reporting only what appeared today (honest empty-day notice) plus an on-demand **cumulative wool board**. Every entry carries a tri-state status (✅ claimable / ⏳ unverified / 💀 expired), a ¥ estimated value, the claim path, and a deadline.

The difference from the deal channels in your reader is one sentence: **every entry answers "claimable right now? how? worth how much?" — and you can falsify it.**

```markdown
## 🔥 Today's best
1. #176 [SiliconFlow: sub-9B models free forever + ¥50 for student verification] — est ¥500 · ends 2026/9/30
   Claim: activity center → claim page · Got it? `python scripts/radar.py digest --did 176`
```

**Four things nobody else does** (the reason this repo exists):

| Mechanism | In one sentence | Why it matters |
|---|---|---|
| **Truth anchors** | Every wool entry carries `last_verified_at`; re-verification is a **diff** against stored facts — only changes get written | List-rot (free-for.dev needs 1,600+ human PRs to fight it) becomes a data-model property, not a manpower problem |
| **Action-level feedback loop** | `digest --did N` records freebies you **actually claimed**; negative feedback sinks the entry, downweights the source, cools down repeat offenders | Every freebie tool on earth stops at "pushing". None of them knows whether you claimed it |
| **Shadow screening layer** | New ranking rules run in shadow (record-only, no delivery) for a ≥7-day observation window with diff reports; a human promotes them | "Silently dropped every English wool for half a year" is structurally impossible to repeat |
| **Anti-self-deception engineering** | Every "verified" claim requires external evidence (live-DB numbers / fetched pages / test assertions); every mutation lands in an audit log | The mortal enemy of a scraper is *looking alive*. Here every row of data can answer "where did you come from" |

## 🚀 Quick start

```bash
git clone https://github.com/<user>/info-gap-radar.git
cd info-gap-radar
python scripts/radar.py init          # create the full SQLite schema
python scripts/radar.py seed-sources  # seed public sources from references/sources.json
python scripts/radar.py pipeline      # collect → entity-merge → score → quality gates
python scripts/radar.py digest        # 🐑 today's wool digest — today-only (markdown under reports/); `radar.py board` = cumulative board
```

Requires **Python ≥ 3.10, no pip dependencies**. Blocked sources (Telegram/Reddit) need your own proxy via `RADAR_PROXY=http://127.0.0.1:7897`.

**Optional add-ons** (off by default, documented honestly):

- **Browser channel** (linux.do logged-in wool board, X read-only search): Node.js + `npm i playwright` + `node scripts/browser_probe.js xlogin` (one manual login). Skip it and the radar still works — most entries come from public sources.
- **Heartbeat automation**: put `pipeline → digest` on crontab (this deployment runs a 3-hour heartbeat with an AI agent on watch; a plain crontab drives the main chain just fine).
- **AI searcher** (prospect/frontier self-growing search space): needs an AI agent to execute; ships as engine + contract only.

## ⚙️ How it works

```mermaid
flowchart LR
    subgraph SOURCES[Multi-source collection]
        TG[Telegram deals<br/>public web preview]
        LD[linux.do wool board<br/>logged-in read-only]
        GH[GitHub awesome<br/>commit watch]
        RD[Reddit / V2EX<br/>public JSON]
        WP[Official promo pages<br/>baseline fingerprints]
        AS[AI searcher<br/>optional]
    end
    SOURCES --> RAW[(t_raw_item<br/>content-hash dedup)]
    RAW --> ENT[Entity merge<br/>same-event multi-source]
    ENT --> GATE{Wool purity gate}
    GATE -->|hard-drop| X[games / courses / risk / noise]
    GATE -->|keep| SHADOW[Shadow screening<br/>BM25 3-band routing<br/>record-only]
    SHADOW --> SCORE[Wool value score<br/>¥ anchor: references/value_anchor.json]
    SCORE --> ENRICH[Body enrichment<br/>how-to / deadline / status]
    ENRICH --> VERIFY[Truth verification<br/>diff write-back last_verified_at]
    VERIFY --> DIGEST[🐑 Daily digest + board<br/>tri-state labels]
    DIGEST --> FB[Action feedback --did / feedback]
    FB -->|sink entry / downweight / cooldown| GATE
    DIGEST --> DOC[(reports/ daily markdown)]
```

Everything lands in a local SQLite file (`data/` is git-ignored); the digest is plain markdown.

## 🆚 Why not just follow lists?

| Approach | Freshness | Truth check | Claim path | Your actions | Coverage |
|---|---|---|---|---|---|
| free-for.dev (138k★) | ❌ 1,600+ human PRs | ❌ | partial | ❌ | generic free resources |
| awesome-freellm-apis (3.3k★) | ⚠️ metadata only | ❌ | ❌ | ❌ | LLM APIs |
| epicgames-freegames (1.9k★) | ✅ single-site | ✅ official API | ✅ | ❌ | Epic store only |
| **info-gap-radar** | ✅ full-window + auto-expiry | ✅ diff verify + truth anchors | ✅ enriched how-to | ✅ **--did action flywheel** | AI freebies end-to-end |

Information gap, defined: **a gap in claim-time and claim-path, not in searchability**. A public promo is still good wool (everyone could search it, but missing it costs money); a news story wearing freebie words is not wool (there is no claim path).

## 📖 Project discipline (the constitution, condensed)

This repo is iterated autonomously by an AI agent, so it carries a written constitution against drift, self-deception and feature bloat (full text in the [Chinese README](README.md#项目章程权威定义--原文保留)):

1. **One mission, one metric**: AI freebies only; a real `--did` action is the only success signal; days of zero output = CRIT
2. **No volatile numbers in docs**: thresholds and price anchors live in config and the DB only
3. **Anti-hallucination gates**: A-tier entries need a source · every ¥ is an estimate with a dated anchor · heartbeats must attach output evidence
4. **New features denied by default**: first answer "does this catch one more freebie?"
5. **Minimal-disclosure red line**: personal data / login states / secrets never enter git history

Engineering discipline: a **green** `python -m unittest discover -s tests` is the finish line of every change (count whatever the command reports); architecture decisions land in [docs/adr/](docs/adr/); every iteration ends with a mandatory retrospective.

## 📦 Scraping & compliance

Only **publicly accessible** or **own-logged-in-account** content is fetched; all data stays local, never redistributed:

- **linux.do**: own account's login state (git-ignored) reading the wool board, read-only — equivalent to a human browsing; no paywall bypass, interval-throttled
- **X (Twitter)**: own account's persistent browser profile (git-ignored), **read-only search** only, ≥12h cadence, never posts/likes/follows
- **Telegram**: public `t.me/s/` web previews
- **Official promo pages**: low-frequency baseline fingerprint diffing (a script doing what a human watching the page would)
- Nothing behind paywalls, nothing that requires cracking, anything a source asks to stop → stops

## 🗺 Roadmap

- [x] Multi-source collection + wool purity gate + daily digest & cumulative board (2026-09-25 board, 2026-09-30 daily standard)
- [x] Shadow screening layer + diff-based truth verification (2026-09-26)
- [x] Truth verification in the automated pipeline (2026-09-28, ADR 0005)
- [x] TG/X source expansion (2026-09-25/26; +21 sources on 09-29)
- [x] Act break-zero tooling + verification feedback (2026-09-29)
- [x] Four-state receipts + behavior ledger loop (2026-09-29, ADR 0009)
- [x] Source structural death breaker (2026-09-29, ADR 0009)
- [x] Scoring re-ruler — layered admission: LLM four-element judge takes over main-list admission, machine-verify feedback out of gold labels (2026-09-30, ADR 0010)
- [x] Two-tier output: daily delta report + cumulative wool board (2026-09-30, ADR 0011)
- [x] Source-scheduling de-noising + marginal-value metric + structural expansion (2026-09-30, ADR 0012): revive path (PAUSE had **no** inverse before); rent demoted to advisory — its input timestamp was never refreshed in automation and it killed the 5 highest-novelty sources in one run, all since revived; compounding-interval bug fixed (99 sources had been starved exponentially, worst case one crawl per 5.25 years); `sources` report ranks by exclusive-topic rate instead of item count; free-model registry diff turns "is it free" from a semantic judgement into a suffix assertion)
- [x] CI + English docs (CI live since 2026-09-26: stdlib-only unit tests + table smoke check, Python 3.10/3.12)

## 📄 License

MIT. See [LICENSE](LICENSE).
