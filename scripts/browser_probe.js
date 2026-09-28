// browser_probe.js — 浏览器深度抓取通道（突破 Cloudflare/动态渲染，WebSearch 抓不到的层）
// 依赖: 本机 playwright（NODE_PATH 指向其 node_modules；fetcher._node_modules_default 会自动寻找
//       %USERPROFILE%\.workbuddy\binaries\node\workspace 下的安装，或设 NODE_PATH 环境变量）
// ⚠️ 浏览器二进制不在 npm 包里，需单独装；报 "Executable doesn't exist" 时执行（约 115MB，2 分钟）:
//    cd <playwright 所在目录> && node node_modules/playwright/cli.js install chromium
// 用法:
//   node browser_probe.js login                                        — 【一次性】开屏幕内窗口手动登录 linux.do，
//                                                                        成功后 storageState 存 data/browser_state.json（L3 登录态）
//   node browser_probe.js list <板块路径如 c/welfare/36> [n] [scroll轮数]  — 抓板块话题列表（默认滚动2轮≈2页+，福利双规则要求翻全≥2页）
//   node browser_probe.js post <topic_id>                        — 抓单帖正文
//   node browser_probe.js page <url> [selector] [max]            — 通用页面抓取
//   node browser_probe.js xlogin                                 — 【一次性】开屏幕内窗口手动登录 x.com，
//                                                                        登录态持久化在 data/x_profile/（ADR 0003）
//   node browser_probe.js xsearch "<query>" [n]                  — X 登录态搜索（f=live 最新流），只读不互动
// 输出: JSON（stdout）
//
// 登录态：data/browser_state.json 存在时 list/post/page 自动携带（L3 登录态抓取，
// 可见登录专属板块+更高浏览配额）；文件由 `login` 模式生成，登录失效就重跑一次 login。
//
// ⚠️ 节奏红线: 连发请求会 429/挑战。每次导航后必须等挑战放行（passChallenge），
//    批量抓取每帖间隔 ≥3s。有头模式可过 linux.do 的 Cloudflare，但别贪快。
const { chromium } = require('playwright');
const fs = require('fs');
const nodePath = require('path'); // 别名：list 模式内有局部 const path（板块路径），避免遮蔽
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const log = (m) => console.error('[probe] ' + m);

// 登录态持久化文件（相对仓库 data/，绝不进 git）
const STATE_FILE = nodePath.join(__dirname, '..', 'data', 'browser_state.json');

// 全局看门狗：任何一步挂死也不会无限占用 fetcher 的子进程槽
// login 模式要等用户手动登录，默认放宽到 6 分钟（可用 PROBE_WATCHDOG_MS 覆盖）
const IS_LOGIN = process.argv[2] === 'login' || process.argv[2] === 'xlogin';
const WATCHDOG_MS = parseInt(process.env.PROBE_WATCHDOG_MS || (IS_LOGIN ? '360000' : '180000'), 10);
setTimeout(() => {
  console.error('[probe] watchdog fired after ' + WATCHDOG_MS + 'ms');
  console.log(JSON.stringify({ ok: false, error: 'watchdog timeout ' + WATCHDOG_MS + 'ms' }));
  process.exit(2);
}, WATCHDOG_MS).unref();

// 带挑战重试的导航：挑战没过就 reload 再试（Cloudflare 有时首航不放行）
async function gotoWithChallenge(page, url, attempts = 2, tag = '') {
  for (let i = 1; i <= attempts; i++) {
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 40000 });
    const ok = await passChallenge(page);
    log(`${tag} attempt ${i}/${attempts} challenge pass=${ok}`);
    if (ok) return true;
    if (i < attempts) await sleep(5000);
  }
  return false;
}

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36';
const BASE = 'https://linux.do';

// ===== X (Twitter) 登录态通道（2026-09-26 ADR 0003，用户批准立项）=====
// 持久化 profile：data/x_profile/（cookie+指纹固定同目录，绝不进 git）。
// 只读红线：只搜索+滚动，绝不关注/点赞/发帖/转推。
// 频率红线：调用方 crawl_interval ≥720min；连发必触发风控限流。
// X_CDP_ENDPOINT 设了走 connect_over_cdp 接管外部指纹浏览器（AdsPower/比特），
// 指纹升级零改动钩子；未设则 Playwright 持久化 profile。
const X_BASE = 'https://x.com';
const X_PROFILE_DIR = nodePath.join(__dirname, '..', 'data', 'x_profile');
const X_PROXY = process.env.HTTPS_PROXY || process.env.HTTP_PROXY || '';

async function xLaunch(onScreen) {
  if (process.env.X_CDP_ENDPOINT) {
    const b = await chromium.connectOverCDP(process.env.X_CDP_ENDPOINT);
    const ctx = b.contexts()[0] || (await b.newContext());
    return { b, ctx };
  }
  const ctx = await chromium.launchPersistentContext(X_PROFILE_DIR, {
    headless: false,
    locale: 'zh-CN',
    viewport: { width: 1440, height: 900 },
    args: [
      '--no-sandbox',
      '--disable-blink-features=AutomationControlled',
      onScreen ? '--window-position=40,40' : '--window-position=-32000,-32000',
      '--window-size=1440,900',
    ],
    ...(X_PROXY ? { proxy: { server: X_PROXY } } : {}),
  });
  return { b: null, ctx }; // persistent context 自带默认页，无独立 browser 句柄
}

async function newXPage(ctx) {
  const p = ctx.pages()[0] || (await ctx.newPage());
  await p.addInitScript(() => { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); });
  return p;
}

async function xLogin() {
  const { ctx } = await xLaunch(true); // 登录窗口必须在屏幕内，用户要亲手操作
  try {
    const p = await newXPage(ctx);
    log('请在弹出的窗口里登录 x.com（最长等 5 分钟）…');
    await p.goto(X_BASE + '/home', { waitUntil: 'domcontentloaded', timeout: 40000 });
    let loggedIn = false;
    for (let i = 0; i < 150; i++) { // 150×2s = 5 分钟
      loggedIn = await p.evaluate(() => !!document.querySelector(
        '[data-testid="SideNav_AccountSwitcher_Button"], [data-testid="AppTabBar_Home_Link"]'));
      if (loggedIn) break;
      await sleep(2000);
    }
    if (!loggedIn) {
      console.log(JSON.stringify({ ok: false, error: 'x login not detected within 5min' }));
      process.exitCode = 1;
      return;
    }
    log('x login state kept in profile: ' + X_PROFILE_DIR);
    console.log(JSON.stringify({ ok: true, saved: X_PROFILE_DIR }, null, 1));
  } finally {
    await Promise.race([ctx.close().catch(() => {}), sleep(5000)]);
  }
}

async function xSearch(query, n) {
  const { b, ctx } = await xLaunch(false);
  try {
    const p = await newXPage(ctx);
    await p.goto(`${X_BASE}/search?q=${encodeURIComponent(query)}&f=live`,
      { waitUntil: 'domcontentloaded', timeout: 40000 });
    await sleep(3000);
    const wall = await p.evaluate(() => ({
      atLogin: location.pathname.startsWith('/login'),
      rateLimited: /Rate limit|超出限速|稍后再试|Try again later/i.test(document.body?.innerText || ''),
    }));
    if (wall.atLogin) {
      console.log(JSON.stringify({ ok: false, error: 'x 登录态失效（跳转 /login），重跑 xlogin' }));
      process.exitCode = 1;
      return;
    }
    if (wall.rateLimited) {
      console.log(JSON.stringify({ ok: false, error: 'x 风控限流（Rate limit），降低抓取频率' }));
      process.exitCode = 1;
      return;
    }
    let got = false;
    for (let i = 0; i < 10; i++) {
      got = await p.evaluate(() => document.querySelectorAll('article[data-testid="tweet"]').length > 0);
      if (got) break;
      await sleep(2000);
    }
    if (!got) {
      console.log(JSON.stringify({ ok: false, error: 'x 搜索无结果（未登录/风控/无命中）' }));
      process.exitCode = 1;
      return;
    }
    for (let r = 1; r <= 1; r++) { // 滚 1 轮≈多取一屏，别贪（频率红线）
      await p.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      log('xsearch scroll round ' + r);
      await sleep(3000);
    }
    const items = await p.evaluate(() => {
      const out = [];
      const seen = new Set();
      document.querySelectorAll('article[data-testid="tweet"]').forEach(a => {
        if (out.length >= 60) return;
        const text = (a.querySelector('[data-testid="tweetText"]')?.innerText || '')
          .trim().replace(/\s+/g, ' ').slice(0, 200);
        const link = (a.querySelector('a[href*="/status/"]') || {}).href || '';
        const m = link.match(/https:\/\/(?:x|twitter)\.com\/([^/]+)\/status\/(\d+)/);
        if (!m || !text) return;
        const href = `https://x.com/${m[1]}/status/${m[2]}`;
        if (seen.has(href)) return;
        seen.add(href);
        const dt = (a.querySelector('time') || {}).getAttribute?.('datetime') || '';
        out.push({ title: text, href, author: m[1], dt });
      });
      return out;
    });
    const uniq = items.slice(0, parseInt(n || '20', 10));
    log('xsearch scraped ' + uniq.length + ' items');
    console.log(JSON.stringify({ ok: true, query, items: uniq }, null, 1));
  } finally {
    if (b) await Promise.race([b.close().catch(() => {}), sleep(5000)]);
    else await Promise.race([ctx.close().catch(() => {}), sleep(5000)]);
  }
}

async function passChallenge(page) {
  for (let i = 0; i < 15; i++) {
    const title = await page.title();
    if (title !== '请稍候…' && !title.includes('Just a moment')) return true;
    await sleep(2500);
  }
  return false;
}

(async () => {
  const [mode, arg1, arg2, arg3] = process.argv.slice(2);
  if (!mode) { console.log(JSON.stringify({ ok: false, error: 'usage: login|list|post|page|xlogin|xsearch ...' })); process.exit(1); }

  // X 通道分流：独立持久化 profile，不与 linux.do 的 storageState 流程混用
  if (mode === 'xlogin' || mode === 'xsearch') {
    try {
      if (mode === 'xlogin') await xLogin();
      else await xSearch(arg1, arg2);
    } catch (e) {
      console.log(JSON.stringify({ ok: false, error: String(e).slice(0, 300) }));
      process.exitCode = 1;
    } finally {
      setTimeout(() => process.exit(0), 300).unref();
    }
    return;
  }

  // 有头模式 + 窗口移出屏幕外：Cloudflare 对无头指纹拦截收紧（2026-09-03 实测
  // 无头过不了福利板挑战），有头指纹与真浏览器一致；移出屏幕避免打扰用户桌面。
  // login 模式例外：窗口放屏幕内（40,40），用户要亲手操作登录。
  // 代理：Chromium 不读 HTTP_PROXY 环境变量，显式传 proxy 才稳（本机 Clash 走 127.0.0.1:7897）。
  // 若网络环境无代理，env 为空则不传，退回系统默认。
  const PROXY = process.env.HTTPS_PROXY || process.env.HTTP_PROXY || '';
  const launchOpts = {
    headless: false,
    args: IS_LOGIN
      ? ['--no-sandbox', '--disable-blink-features=AutomationControlled', '--window-position=40,40', '--window-size=1280,860']
      : ['--no-sandbox', '--disable-blink-features=AutomationControlled', '--window-position=-32000,-32000', '--window-size=1440,900'],
  };
  if (PROXY) launchOpts.proxy = { server: PROXY };
  log('proxy=' + (PROXY || '(system default)'));
  // L3 登录态：data/browser_state.json 存在则携带（login 模式本身从干净状态开始）
  let storageState;
  if (!IS_LOGIN && fs.existsSync(STATE_FILE)) {
    try {
      JSON.parse(fs.readFileSync(STATE_FILE, 'utf-8'));
      storageState = STATE_FILE;
      log('storage state loaded: ' + STATE_FILE);
    } catch (e) {
      log('storage state corrupt, fallback fresh: ' + e.message);
    }
  }
  const b = await chromium.launch(launchOpts);
  log('chromium launched');
  const ctx = await b.newContext({ userAgent: UA, locale: 'zh-CN', viewport: { width: 1440, height: 900 }, storageState });
  const p = await ctx.newPage();
  await p.addInitScript(() => { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); });

  try {
    if (mode === 'login') {
      // L3 登录态采集：用户在屏幕内窗口手动登录（含 2FA），成功判定 = Discourse 头像按钮 #current-user 出现
      log('请在弹出的窗口里登录 linux.do（最长等 5 分钟）…');
      await p.goto(BASE + '/', { waitUntil: 'domcontentloaded', timeout: 40000 });
      await passChallenge(p);
      let loggedIn = false;
      for (let i = 0; i < 150; i++) { // 150×2s = 5 分钟
        loggedIn = await p.evaluate(() => !!document.querySelector('#current-user, .current-user'));
        if (loggedIn) break;
        await sleep(2000);
      }
      if (!loggedIn) {
        console.log(JSON.stringify({ ok: false, error: 'login not detected within 5min' }));
        process.exitCode = 1;
        return;
      }
      fs.mkdirSync(nodePath.dirname(STATE_FILE), { recursive: true });
      await ctx.storageState({ path: STATE_FILE });
      const user = await p.evaluate(() => (document.querySelector('#current-user button') || {}).ariaLabel || 'logged-in');
      log('login state saved: ' + STATE_FILE);
      console.log(JSON.stringify({ ok: true, saved: STATE_FILE, user }, null, 1));
      return;
    }
    // 先过首页挑战拿 cookie
    await p.goto(BASE + '/', { waitUntil: 'domcontentloaded', timeout: 40000 });
    log('home loaded');
    log('home challenge pass=' + (await passChallenge(p)));
    await sleep(2000);

    if (mode === 'list') {
      const path = arg1 || 'c/welfare/36';
      const n = parseInt(arg2 || '30', 10);
      const scrollRounds = parseInt(arg3 || '2', 10); // 每轮滚到底触发无限加载，1轮≈1页
      await gotoWithChallenge(p, `${BASE}/${path}`, 2, 'board');
      await sleep(4000);
      for (let r = 1; r < scrollRounds; r++) {
        await p.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
        log('scroll round ' + r + '/' + (scrollRounds - 1));
        await sleep(3000); // 节奏红线：等加载完再滚下一轮，别触发 429
      }
      const items = await p.evaluate(() =>
        Array.from(document.querySelectorAll('a[href*="/t/topic/"]'))
          .map(a => ({ title: a.textContent.trim().replace(/\s+/g, ' ').slice(0, 120), href: a.href }))
          .filter(x => x.title.length > 4 && x.href.includes('/t/topic/') && !/\/t\/topic\/\d+\/\d+/.test(x.href))
      );
      const seen = new Set();
      const uniq = items.filter(t => { if (seen.has(t.href)) return false; seen.add(t.href); return true; }).slice(0, n);
      log('scraped ' + uniq.length + ' items');
      console.log(JSON.stringify({ ok: true, items: uniq }, null, 1));
    } else if (mode === 'post') {
      const id = arg1;
      await p.goto(`${BASE}/t/topic/${id}`, { waitUntil: 'domcontentloaded', timeout: 40000 });
      await passChallenge(p);
      await sleep(3000);
      const d = await p.evaluate(() => {
        const title = document.querySelector('.fancy-title, h1[itemprop=headline]')?.textContent?.trim() || '';
        const post = document.querySelector('.post-stream .cooked');
        const body = (post?.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 700);
        return { title, body };
      });
      console.log(JSON.stringify({ ok: true, id, ...d }, null, 1));
    } else if (mode === 'postbatch') {
      // 批量抓正文（2026-09-25）：一次会话顺序抓多帖，复用挑战通过状态，
      // 省掉每帖冷启动浏览器。调用方须设 PROBE_WATCHDOG_MS 覆盖默认看门狗。
      const ids = String(arg1 || '').split(',').map(s => s.trim()).filter(Boolean);
      const results = [];
      for (let i = 0; i < ids.length; i++) {
        const id = ids[i];
        try {
          await gotoWithChallenge(p, `${BASE}/t/topic/${id}`, 2, `post ${id}`);
          await sleep(3000);
          const d = await p.evaluate(() => {
            const title = document.querySelector('.fancy-title, h1[itemprop=headline]')?.textContent?.trim() || '';
            const post = document.querySelector('.post-stream .cooked');
            const body = (post?.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 700);
            return { title, body };
          });
          results.push({ id, ...d });
          log(`post ${id} ok (${i + 1}/${ids.length})`);
        } catch (e) {
          results.push({ id, error: String(e).slice(0, 200) });
          log(`post ${id} fail: ${String(e).slice(0, 120)}`);
        }
        if (i < ids.length - 1) await sleep(3500); // 节奏红线
      }
      console.log(JSON.stringify({ ok: true, results }, null, 1));
    } else { // page
      await p.goto(arg1, { waitUntil: 'domcontentloaded', timeout: 40000 });
      await passChallenge(p);
      await sleep(4000);
      // text 子模式（page-watch 用）：返回整页 innerText 供内容指纹比对
      if (arg2 === 'text') {
        const text = await p.evaluate(() => (document.body?.innerText || '').slice(0, 20000));
        console.log(JSON.stringify({ ok: true, title: await p.title(), text }, null, 1));
      } else {
      const sel = arg2 || 'a';
      const max = parseInt(arg3 || '50', 10);
      const items = await p.evaluate(({ sel, max }) => {
        const seen = new Set(); const out = [];
        document.querySelectorAll(sel).forEach(a => {
          if (out.length >= max) return;
          const t = (a.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 200);
          const href = a.href || '';
          if (t && href && !seen.has(t)) { seen.add(t); out.push({ title: t, link: href }); }
        });
        return out;
      }, { sel, max });
      console.log(JSON.stringify({ ok: true, title: await p.title(), items }, null, 1));
      }
    }
  } catch (e) {
    console.log(JSON.stringify({ ok: false, error: String(e).slice(0, 300) }));
  } finally {
    // b.close() 可能被卡死的挑战页连接吊住 → 限时兜底 + 强制退出（stdout 已输出完毕）
    await Promise.race([b.close().catch(() => {}), sleep(5000)]);
    setTimeout(() => process.exit(0), 300).unref();
  }
})();
