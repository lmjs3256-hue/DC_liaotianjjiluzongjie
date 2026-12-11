/**
 * dtt 取数后端（CDP 模式）：连接到用户已登录的「真人 Edge」浏览器，
 * 在其页面上下文里 fetch dtt API。Cloudflare 看到的是真人浏览器，不放行问题消失。
 *
 * 用法：
 *   node dtt_cdp.js probe                    # 探测连接/登录态/API
 *   node dtt_cdp.js fetch <start> <end>      # 取指定日期范围的 events + keywords + platforms
 *   node dtt_cdp.js realtime '<cursorJson>'  # v1.30.64：只读增量事件+完整关键词，不登录不导航
 *
 * 依赖：playwright-core（浏览器技能自带），Edge 需以 --remote-debugging-port=9222 启动。
 */
const path = require('path');
const fs = require('fs');

const SKILL_DIR = path.join(process.env.USERPROFILE || process.env.HOME || '', '.workbuddy', 'skills', 'playwright-browser-use');
let chromium;
try {
  ({ chromium } = require(path.join(SKILL_DIR, 'node_modules', 'playwright-core')));
} catch (e) {
  console.error(JSON.stringify({ ok: false, error: 'no playwright-core: ' + e.message }));
  process.exit(2);
}

const CDP = process.env.DTT_CDP_ENDPOINT || 'http://127.0.0.1:' + (process.env.DTT_CDP_PORT || '9444');
const ORIGIN = 'https://dtt.bigcatking.cc';

// 同步写 stdout：process.stdout.write 对管道是异步的，后面紧跟 process.exit(0) 会
// 截断大输出（912 关键词 ~54KB），导致 Python capture_output 拿到空 stdout。
// writeSync(1,...) 在 exit 前保证刷完（v1.30.66 修高频下"无输出"问题）。
function out(obj) {
  const s = JSON.stringify(obj);
  // 分块同步写：单次写入近 1MB 在常驻 pythonw 父进程下会 EPIPE/rc=5，
  // 拆成 64KB 块稳定。writeSync 保证 process.exit 前全部刷完。
  const CHUNK = 64 * 1024;
  try {
    for (let i = 0; i < s.length; i += CHUNK) {
      fs.writeSync(1, s.slice(i, i + CHUNK));
    }
  } catch (_) { process.stdout.write(s); }
}

async function connectPage() {
  const browser = await chromium.connectOverCDP(CDP);
  const ctx = browser.contexts()[0];
  if (!ctx) throw new Error('CDP 无浏览器上下文');
  // CDP 连接的 context 不支持 newPage(Target.createTarget)，必须复用现有页面。
  // 优先用已打开的 dtt 页面；否则取第一个页面 goto 到 dtt。
  let page = ctx.pages().find(p => { try { return p.url().includes('dtt.bigcatking.cc'); } catch (_) { return false; } });
  if (!page) page = ctx.pages()[0];
  if (!page) throw new Error('CDP 无可用页面（真人 Edge 未打开任何标签）');
  return { browser, ctx, page };
}

// v1.30.38：取数时注入的 session 只写 localStorage，页面若停在 /login 不会自动跳转，
// 用户看到的就是「dtt 登录窗口一直弹出」。会话有效时把页面切回站点首页（仪表盘）。
async function leaveLoginPage(page) {
  try {
    const u = new URL(page.url());
    if (u.pathname !== '/login') return;
    const valid = await page.evaluate(() => {
      const s = JSON.parse(localStorage.getItem('session') || 'null');
      return !!(s && s.token && !(s.expiresAt && Date.now() > s.expiresAt));
    });
    if (valid) await page.goto(ORIGIN, { waitUntil: 'domcontentloaded', timeout: 60000 });
  } catch (_) {}
}

// v1.30.43：页面自愈——把落盘凭证注入当前Edge、并在会话有效时离开 /login。
// 供 guard 在拉起 Edge 后调用，避免新窗口停在登录页露给用户（弹窗观感）。
// 只读 localStorage、不抓数据；当前会话有效则不覆盖（尊重真人Edge里更新的登录态）。
async function heal() {
  const { page } = await connectPage();
  try {
    if (!page.url().includes('dtt.bigcatking.cc')) {
      await page.goto(ORIGIN, { waitUntil: 'domcontentloaded', timeout: 60000 });
    }
    let inject = null;
    try {
      const f = path.join(process.env.USERPROFILE || '', '.pw-browser', 'dtt_session_localStorage.json');
      if (fs.existsSync(f)) inject = JSON.parse(fs.readFileSync(f, 'utf8'));
    } catch (_) {}
    const st = await page.evaluate(async (args) => {
      const cur = JSON.parse(localStorage.getItem('session') || 'null');
      const curValid = cur && cur.token && !(cur.expiresAt && Date.now() > cur.expiresAt);
      if (!curValid && args.inject && args.inject.session) {
        try {
          const s = JSON.parse(args.inject.session);
          if (s && s.token && !(s.expiresAt && Date.now() > s.expiresAt)) {
            localStorage.setItem('session', args.inject.session);
            if (args.inject.user) localStorage.setItem('user', args.inject.user);
          }
        } catch (_) {}
      }
      const sess = JSON.parse(localStorage.getItem('session') || 'null');
      return { ok: !!(sess && sess.token && !(sess.expiresAt && Date.now() > sess.expiresAt)),
               href: location.href };
    }, { inject });
    if (st.ok) await leaveLoginPage(page);
    out({ ok: true, sessionValid: !!st.ok, href: page.url() });
  } catch (e) {
    out({ ok: false, error: String(e && e.message || e) });
  }
}

async function probe() {
  const { browser, page } = await connectPage();
  try {
    // 不主动 goto：真人 Edge 已停在登录后的 dtt 页面，刷新会触发校验跳 /login。
    if (!page.url().includes('dtt.bigcatking.cc')) {
      out({ ok: false, error: '当前页面非 dtt，请在真人 Edge 打开 dtt 登录页' });
      return;
    }
    const info = await page.evaluate(async () => {
      const sess = JSON.parse(localStorage.getItem('session') || 'null');
      const o = {
        href: location.href,
        title: document.title,
        hasSession: !!(sess && sess.token),
        webdriver: navigator.webdriver,
      };
      o.bodyHead = (document.body && document.body.innerText || '').slice(0, 120);
      if (sess && sess.token) {
        try {
          const r = await fetch('/api/events/list?limit=2&sortBy=ingested_at&sortOrder=DESC&startDate=2026-11-24&endDate=2026-11-25&useCursor=true', {
            headers: { Authorization: 'Bearer ' + sess.token }
          });
          o.apiStatus = r.status;
          o.contentType = r.headers.get('content-type') || '';
          // 只报结构信息，不打印响应正文（避免 token/敏感内容外泄）
          if (o.contentType.includes('json')) {
            const j = await r.json();
            o.apiJsonKeys = Object.keys(j || {});
            o.apiItems = ((j && j.data && j.data.items) || []).length;
          } else {
            o.nonJson = true;
          }
        } catch (e) { o.fetchErr = String(e); }
      }
      return o;
    });
    out({ ok: true, ...info });
  } finally {
    // CDP 连接是 attaches，不 close browser（否则会关掉用户的 Edge）
  }
}

async function fetchRange(start, end) {
  const { page } = await connectPage();
  if (!page.url().includes('dtt.bigcatking.cc')) {
    out({ ok: false, error: '当前页面非 dtt，请在真人 Edge 打开 dtt 并保持登录' });
    return;
  }
  // 从落盘凭证注入 session（不导航/不刷新，避免触发校验跳 /login）。
  // v1.30.24：只在「当前 Edge 会话无效」且「存档未过期」时注入，
  // 否则过期的旧存档会覆盖真人 Edge 里仍然有效的登录态。
  let inject = null;
  try {
    const f = path.join(process.env.USERPROFILE || '', '.pw-browser', 'dtt_session_localStorage.json');
    if (fs.existsSync(f)) inject = JSON.parse(fs.readFileSync(f, 'utf8'));
  } catch (_) {}
  const result = await page.evaluate(async (args) => {
    const S = args.start, E = args.end;
    const cur = JSON.parse(localStorage.getItem('session') || 'null');
    const curValid = cur && cur.token && !(cur.expiresAt && Date.now() > cur.expiresAt);
    let injValid = false;
    if (args.inject && args.inject.session) {
      try {
        const s = JSON.parse(args.inject.session);
        injValid = !!(s && s.token && !(s.expiresAt && Date.now() > s.expiresAt));
      } catch (_) {}
    }
    if (!curValid && injValid) {
      localStorage.setItem('session', args.inject.session);
      if (args.inject.user) localStorage.setItem('user', args.inject.user);
    }
    const sess = JSON.parse(localStorage.getItem('session') || 'null');
    if (!sess || !sess.token || (sess.expiresAt && Date.now() > sess.expiresAt)) {
      return { authExpired: true };
    }
    const H = { Authorization: 'Bearer ' + sess.token };
    const all = [];
    let ts = null, id = null, pages = 0, apiError = null;
    while (pages < 60) {
      let u = '/api/events/list?limit=100&sortBy=ingested_at&sortOrder=DESC' +
              '&startDate=' + S + '&endDate=' + E + '&useCursor=true';
      if (ts != null) {
        u += '&cursorTimestamp=' + ts + '&cursorId=' + encodeURIComponent(id);
      }
      let res;
      try { res = await fetch(u, { headers: H }); }
      catch (e) { apiError = 'network: ' + String(e); break; }
      if (res.status === 401) return { authExpired: true };
      const ct = res.headers.get('content-type') || '';
      if (!res.ok || ct.includes('text/html')) { apiError = 'HTTP ' + res.status + ' (' + ct + ')'; break; }
      const d = (await res.json()).data || {};
      const items = d.items || [];
      all.push(...items);
      pages++;
      if (!d.hasMore || !d.nextCursor || items.length === 0) break;
      ts = d.nextCursor.timestamp;
      id = d.nextCursor.id;
    }
    let kmap = {};
    let keywords = [];   // v1.30.22：保留关键词原文+分组，用于反查「dtt 监控的重要人物」
    try {
      const kwRes = await fetch('/api/keywords?limit=99999&offset=0', { headers: H });
      const kwCT = kwRes.headers.get('content-type') || '';
      if (kwCT.includes('json')) {
        const kwD = (await kwRes.json()).data || {};
        (kwD.items || []).forEach(k => {
          const sns = (k.groups || []).map(g => String(g.name || ''))
            .filter(n => /^sn\d+$/i.test(n)).map(n => parseInt(n.slice(2), 10))
            .filter(n => n >= 1 && n <= 512);
          if (sns.length) kmap[k.id] = Array.from(new Set(sns));
          keywords.push({ id: k.id, name: k.name || k.keyword || '', groups: (k.groups || []).map(g => g.name || '') });
        });
      }
    } catch (_) {}
    let plats = [];
    try {
      const platRes = await fetch('/api/platforms', { headers: H });
      const pCT = platRes.headers.get('content-type') || '';
      if (pCT.includes('json')) plats = (await platRes.json()).data || [];
    } catch (_) {}
    return { ok: true, events: all, keywordSN: kmap, keywords, platforms: plats, pages, apiError };
  }, { start, end, inject });
  if (result && result.ok) await leaveLoginPage(page);
  out(result);
}

async function snChannel(argsJson) {
  const { page } = await connectPage();
  if (!page.url().includes('dtt.bigcatking.cc')) {
    out({ ok: false, error: '当前页面非 dtt，请在真人 Edge 打开 dtt 并保持登录' });
    return;
  }
  let inject = null;
  try {
    const f = path.join(process.env.USERPROFILE || '', '.pw-browser', 'dtt_session_localStorage.json');
    if (fs.existsSync(f)) inject = JSON.parse(fs.readFileSync(f, 'utf8'));
  } catch (_) {}
  const args = JSON.parse(argsJson);
  args.inject = inject;
  const result = await page.evaluate(async (args) => {
    if (args.inject) {
      localStorage.setItem('session', args.inject.session);
      if (args.inject.user) localStorage.setItem('user', args.inject.user);
    }
    const sess = JSON.parse(localStorage.getItem('session') || 'null');
    if (!sess || !sess.token || (sess.expiresAt && Date.now() > sess.expiresAt)) return { authExpired: true };
    const H = { Authorization: 'Bearer ' + sess.token };
    const out = { sn: args.sn };
    let kwIds = [];
    try {
      const kwRes = await fetch('/api/keywords?limit=99999&offset=0', { headers: H });
      const ct = kwRes.headers.get('content-type') || '';
      if (!ct.includes('json')) return { err: 'keywords HTTP ' + kwRes.status + ' (' + ct + ')' };
      const kwD = (await kwRes.json()).data || {};
      kwIds = (kwD.items || [])
        .filter(k => (k.groups || []).some(g => String(g.name || '').toLowerCase() === 'sn' + args.sn))
        .map(k => k.id);
    } catch (e) { return { err: 'keywords: ' + String(e) }; }
    out.keywordIds = kwIds;
    if (!kwIds.length) return { ok: true, events: [], keywordIds: [] };
    const all = [];
    const seen = new Set();
    for (const win of args.windows) {
      for (const kw of kwIds) {
        let ts = null, id = null, pages = 0;
        while (pages < 6) {
          let u = '/api/events/list?limit=100&sortBy=ingested_at&sortOrder=DESC&useCursor=true' +
                  '&keywordId=' + encodeURIComponent(kw) +
                  '&startDate=' + win.start + '&endDate=' + win.end +
                  '&platformId=' + args.platformId;
          if (ts != null) u += '&cursorTimestamp=' + ts + '&cursorId=' + encodeURIComponent(id);
          let res;
          try { res = await fetch(u, { headers: H }); }
          catch (e) { out.netErr = String(e); break; }
          if (res.status === 401) return { authExpired: true };
          const ct = res.headers.get('content-type') || '';
          if (!res.ok || !ct.includes('json')) { out.apiErr = 'HTTP ' + res.status + ' (' + ct + ')'; break; }
          const d = (await res.json()).data || {};
          const items = d.items || [];
          for (const e of items) {
            if (seen.has(e.id)) continue;
            seen.add(e.id); e._kw = kw; e._win = win.label; all.push(e);
          }
          pages++;
          if (!d.hasMore || !d.nextCursor || !items.length) break;
          ts = d.nextCursor.timestamp; id = d.nextCursor.id;
        }
      }
    }
    let platName = {};
    try {
      const pr = await fetch('/api/platforms', { headers: H });
      const pct = pr.headers.get('content-type') || '';
      if (pct.includes('json')) ((await pr.json()).data || []).forEach(p => { platName[p.id] = p.code; });
    } catch (e) {}
    all.forEach(e => { e.platform = platName[e.platformId] || e.platformId; });
    all.sort((a, b) => (b.occurredAt || 0) - (a.occurredAt || 0));
    return { ok: true, events: all, keywordIds: kwIds, platformName: args.platformId,
             platformId: args.platformId };
  }, args);
  if (result && result.ok) await leaveLoginPage(page);
  out(result);
}

async function groupMessages(argsJson) {
  const { page } = await connectPage();
  if (!page.url().includes('dtt.bigcatking.cc')) {
    out({ ok: false, error: '当前页面非 dtt，请在真人 Edge 打开 dtt 并保持登录' });
    return;
  }
  let inject = null;
  try {
    const f = path.join(process.env.USERPROFILE || '', '.pw-browser', 'dtt_session_localStorage.json');
    if (fs.existsSync(f)) inject = JSON.parse(fs.readFileSync(f, 'utf8'));
  } catch (_) {}
  const args = JSON.parse(argsJson);
  args.inject = inject;
  const result = await page.evaluate(async (args) => {
    if (args.inject) {
      localStorage.setItem('session', args.inject.session);
      if (args.inject.user) localStorage.setItem('user', args.inject.user);
    }
    const sess = JSON.parse(localStorage.getItem('session') || 'null');
    if (!sess || !sess.token || (sess.expiresAt && Date.now() > sess.expiresAt)) {
      return { authExpired: true };
    }
    const H = { Authorization: 'Bearer ' + sess.token };
    const all = [];
    let apiError = null;
    for (const gid of args.groupIds) {
      let ts = null, id = null, pages = 0;
      const cap = Math.min(Number(args.maxPages) || 60, 60);
      while (pages < cap) {
        let u = '/api/group-messages?limit=' + args.limit +
                '&groupId=' + encodeURIComponent(gid) +
                '&startDate=' + args.start + '&endDate=' + args.end +
                '&sortBy=occurredAt&sortOrder=DESC&useCursor=true';
        if (ts != null) {
          u += '&cursorTimestamp=' + ts + '&cursorId=' + encodeURIComponent(id);
        }
        let res;
        try { res = await fetch(u, { headers: H }); }
        catch (e) { apiError = 'network gid=' + gid + ': ' + String(e); break; }
        if (res.status === 401) return { authExpired: true };
        const ct = res.headers.get('content-type') || '';
        if (!res.ok || !ct.includes('json')) {
          apiError = 'HTTP ' + res.status + ' (' + ct + ') gid=' + gid; break;
        }
        const d = (await res.json()).data || {};
        const items = d.items || [];
        all.push(...items);
        pages++;
        if (!d.hasMore || !d.nextCursor || !items.length) break;
        ts = d.nextCursor.timestamp;
        id = d.nextCursor.id;
      }
    }
    // 顺带取群库水位（lastOccurredAt）：0 条时必须能区分「当日真没消息」与「上游停更」
    let groups = [];
    try {
      const gr = await fetch('/api/group-messages/groups', { headers: H });
      const gct = gr.headers.get('content-type') || '';
      if (gr.ok && gct.includes('json')) groups = ((await gr.json()).data || {}).groups || [];
    } catch (e) {}
    return { ok: true, events: all, pages: args.groupIds.length, apiError, groups };
  }, args);
  if (result && result.ok) await leaveLoginPage(page);
  out(result);
}

// v1.30.64：实时推送专用只读取数。
// 硬性边界（用户明确要求）：沿用现有登录与已打开的 dtt 页面；不 login、不注入凭证、
// 不写 localStorage、不 heal、不 leaveLoginPage、不 page.goto、不 hide_dtt_window、
// 不启动 Edge、不主动关闭浏览器。只 fetch /api/events/list（增量）与 /api/keywords。
async function realtime(cursorJson) {
  let cursor = null;
  try { cursor = cursorJson ? JSON.parse(cursorJson) : null; } catch (_) {}
  const browser = await chromium.connectOverCDP(CDP);
  try {
    const ctx = browser.contexts()[0];
    if (!ctx) return out({ ok: false, not_dtt: true, error: 'CDP 无浏览器上下文' });
    const page = ctx.pages().find(p => {
      try { return p.url().includes('dtt.bigcatking.cc'); } catch (_) { return false; }
    });
    if (!page) return out({ ok: false, not_dtt: true, error: '没有已打开的 dtt 页面（实时推送不导航）' });

    const result = await page.evaluate(async (cur) => {
      const sess = JSON.parse(localStorage.getItem('session') || 'null');
      if (!sess || !sess.token || (sess.expiresAt && Date.now() > sess.expiresAt)) {
        return { ok: false, authExpired: true, error: 'DDT 未登录' };
      }
      const H = { Authorization: 'Bearer ' + sess.token };
      const getJson = async (u) => {
        try {
          const r = await fetch(u, { headers: H });
          const ct = r.headers.get('content-type') || '';
          if (r.status === 401) return { authExpired: true };
          if (!r.ok || !ct.includes('json')) return { error: 'HTTP ' + r.status + ' (' + ct + ')' };
          return { data: (await r.json()).data || {} };
        } catch (e) { return { error: String(e && e.message || e) }; }
      };

      // 完整关键词名单（每轮都取全量，供控制台覆盖）
      let keywords = [];
      const kw = await getJson('/api/keywords?limit=99999&offset=0');
      if (kw.authExpired) return { ok: false, authExpired: true, error: 'DDT 未登录' };
      if (kw.error) return { ok: false, error: 'keywords: ' + kw.error };
      keywords = (kw.data.items || []).map(k => ({
        id: k.id, name: k.name || k.keyword || '', groups: (k.groups || []).map(g => g.name || '')
      }));

      // 平台 code 映射（twitter / x / discord）
      let platforms = [];
      const pf = await getJson('/api/platforms');
      if (pf && pf.data) platforms = Array.isArray(pf.data) ? pf.data : (pf.data.items || []);

      // 事件：DESC 从最新往回取，直到碰到本地游标；不依赖服务端 ASC（DDT 只稳支持 DESC 游标）
      let all = [], pages = 0, apiError = null;
      let ts = null, id = null;
      const floor = cur && cur.timestamp != null ? Number(cur.timestamp) : null;
      while (pages < 20) {
        let u = '/api/events/list?limit=100&sortBy=ingested_at&sortOrder=DESC&useCursor=true';
        if (ts != null) u += '&cursorTimestamp=' + ts + '&cursorId=' + encodeURIComponent(id);
        const ev = await getJson(u);
        if (ev.authExpired) return { ok: false, authExpired: true, error: 'DDT 未登录' };
        if (ev.error) { apiError = ev.error; break; }
        const d = ev.data || {};
        const items = d.items || [];
        let reached = false;
        for (const it of items) {
          const t = Number(it.ingestedAt) || 0;
          if (floor != null && t < floor) { reached = true; break; }
          all.push(it);
        }
        pages++;
        if (reached || !d.hasMore || !d.nextCursor || !items.length) break;
        ts = d.nextCursor.timestamp;
        id = d.nextCursor.id;
      }
      const newest = all.length ? all.reduce((a, b) =>
        (Number(b.ingestedAt) || 0) > (Number(a.ingestedAt) || 0) ? b : a, all[0]) : null;
      return {
        ok: true,
        events: all,
        keywords,
        platforms,
        pages,
        apiError,
        cursor: newest ? { timestamp: Number(newest.ingestedAt) || 0, id: String(newest.id) } : null
      };
    }, cursor);
    // 不调用 leaveLoginPage / heal / goto；一轮读完即断开 CDP（process.exit 由入口统一处理）
    out(result);
  } catch (e) {
    out({ ok: false, error: String(e && e.message || e) });
  }
}

// v1.30.25：用真人 Edge CDP 自动登录 dtt（账号密码从环境变量读，不落盘到脚本）。
// 自动化守护浏览器会被 Cloudflare 判 webdriver=true / 页面结构加载不全，导致
// 「找不到登录输入框」；真人 Edge 无此问题，登录页结构也已实测正常。
async function cdpLogin() {
  const email = process.env.DTT_LOGIN_EMAIL || '';
  const password = process.env.DTT_LOGIN_PASSWORD || '';
  if (!email || !password) return out({ ok: false, error: '未传入 DTT_LOGIN_EMAIL/DTT_LOGIN_PASSWORD' });
  const { page } = await connectPage();
  try {
    if (!page.url().includes('dtt.bigcatking.cc')) {
      await page.goto(ORIGIN, { waitUntil: 'domcontentloaded', timeout: 60000 });
    }
    // 过期 token 先清掉，避免前端按已登录态渲染导致看不到登录框。
    await page.evaluate(() => {
      localStorage.removeItem('session');
      localStorage.removeItem('user');
    });
    await page.goto(ORIGIN + '/login', { waitUntil: 'domcontentloaded', timeout: 60000 });
    try { await page.waitForSelector('input[type=email]', { timeout: 20000 }); }
    catch (_) { return out({ ok: false, error: '登录页未渲染出邮箱输入框（可能被 Cloudflare 拦截）' }); }
    const fill = await page.evaluate((args) => {
      const setVal = (el, v) => {
        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      };
      const u = document.querySelector('input[type=email], input[name=email], input[autocomplete=email]');
      const p = document.querySelector('input[type=password], input[name=password]');
      if (!u || !p) return { ok: false, error: '找不到登录输入框' };
      setVal(u, args.email);
      setVal(p, args.password);
      const rm = document.querySelector('input[type=checkbox]');
      if (rm && !rm.checked) rm.click();
      const btn = Array.from(document.querySelectorAll('button'))
        .find(b => /登录|sign in|login/i.test((b.innerText || b.textContent || '')));
      if (!btn) return { ok: false, error: '找不到登录按钮' };
      btn.click();
      return { ok: true };
    }, { email, password });
    if (!fill.ok) return out(fill);
    // 等 session 落 localStorage
    let sess = null;
    for (let i = 0; i < 40; i++) {
      await new Promise(r => setTimeout(r, 500));
      sess = await page.evaluate(() => JSON.parse(localStorage.getItem('session') || 'null'));
      if (sess && sess.token) break;
    }
    if (!sess || !sess.token) {
      const body = await page.evaluate(() => (document.body.innerText || '').slice(0, 300));
      return out({ ok: false, error: '登录后未见 session；页面提示：' + body });
    }
    // 服务端校验（本地 expiresAt 可能不准）
    const verified = await page.evaluate(async () => {
      const s = JSON.parse(localStorage.getItem('session') || 'null');
      if (!s || !s.token) return false;
      try {
        const r = await fetch('/api/events/list?limit=1&sortBy=ingested_at&sortOrder=DESC', {
          headers: { Authorization: 'Bearer ' + s.token }
        });
        return r.status === 200;
      } catch (_) { return false; }
    });
    if (!verified) return out({ ok: false, error: '登录后 API 校验失败（token 未被服务端接受）' });
    // 新会话立刻落盘，供自动化通道/守护重启恢复使用（不打印 token）
    const storage = await page.evaluate(() => {
      const o = {};
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        o[k] = localStorage.getItem(k);
      }
      return o;
    });
    try {
      const f = path.join(process.env.USERPROFILE || '', '.pw-browser', 'dtt_session_localStorage.json');
      fs.mkdirSync(path.dirname(f), { recursive: true });
      fs.writeFileSync(f, JSON.stringify(storage), { mode: 0o600 });
    } catch (e) {
      return out({ ok: false, error: '登录成功但保存会话失败：' + String(e) });
    }
    const user = await page.evaluate(() => JSON.parse(localStorage.getItem('user') || '{}'));
    await leaveLoginPage(page);
    out({ ok: true, renewed: true, email: user.email || '', expiresAt: sess.expiresAt || null });
  } catch (e) {
    out({ ok: false, error: String(e && e.message || e) });
  }
}

// 抓推文评论（v1.30.17）：用 CDP 开一个临时标签访问 x.com 推文页，
// 从 article 列表提取可见回复（第 1 条为原推、其后为评论），抓完立即关闭临时标签，
// 不影响已登录的 dtt 页面。X 改版后 data-testid 不可靠，改用 article.innerText。
async function tweetReplies(tweetId) {
  let targetId = null;
  const maxReplies = 5;
  try {
    const newUrl = 'https://x.com/i/web/status/' + encodeURIComponent(tweetId);
    // CDP 的 context.newPage 在 attach 模式下可能被拒，改走 HTTP /json/new 建标签。
    const nr = await fetch(CDP + '/json/new?' + encodeURI(newUrl), { method: 'PUT' });
    const nt = await nr.json();
    targetId = nt.id || null;
    if (!targetId) return out({ ok: false, error: '创建临时标签失败' });

    const browser = await chromium.connectOverCDP(CDP);
    let page = null;
    // 新建标签要一点时间才出现在 attach 的 context 里，轮询等待（最多 ~6s）
    for (let attempt = 0; attempt < 12 && !page; attempt++) {
      await new Promise(r => setTimeout(r, 500));
      for (const c of browser.contexts()) {
        for (const p of c.pages()) {
          try { if (p.url().includes('x.com') || p.url().includes('/status/' + tweetId)) { page = p; break; } } catch (_) {}
        }
        if (page) break;
      }
    }
    if (!page) return out({ ok: false, error: '未找到推文页标签' });

    // 等评论 article 渲染（最多 ~8s）
    try { await page.waitForSelector('article', { timeout: 8000 }); } catch (_) {}
    await new Promise(r => setTimeout(r, 2500));

    const data = await page.evaluate((limit) => {
      const arts = Array.from(document.querySelectorAll('article'));
      const text = (document.body.innerText || '').slice(0, 4000);
      const isUi = (s) => /^(显示翻译|翻译|显示更多|回复|转帖|点赞|浏览| bookmark|分享)/i.test(s) ||
                            /^[\d,]+$/.test(s) || /^\d+(秒|分钟|小时|天|周|月|年)/.test(s) ||
                            /^(秒|分钟|小时|天|周|月|年)$/.test(s);
      const replies = [];
      // 第 0 条 article 是原推；其后为回复
      for (const art of arts.slice(1)) {
        if (replies.length >= limit) break;
        const lines = (art.innerText || '').split('\n').map(x => x.trim()).filter(Boolean);
        if (lines.length < 3) continue;
        const author = lines[0];
        const handle = (lines[1].match(/@([A-Za-z0-9_]{1,20})/) || [])[1] || '';
        const bodyLines = lines.slice(2).filter(x => !isUi(x));
        const body = bodyLines.join(' ').replace(/\s+/g, ' ').trim().slice(0, 400);
        if (!body) continue;
        replies.push({ author, handle, text: body });
      }
      return { ok: true, replies, articles: arts.length, bodyHead: text };
    }, maxReplies);

    // 关闭临时标签，恢复用户原本的页面
    try { await fetch(CDP + '/json/close/' + targetId); } catch (_) {}
    out(data);
  } catch (e) {
    if (targetId) { try { await fetch(CDP + '/json/close/' + targetId); } catch (_) {} }
    out({ ok: false, error: String(e && e.message || e) });
  }
  process.exit(0);
}

(async () => {
  const cmd = process.argv[2] || 'probe';
  try {
    if (cmd === 'probe') await probe();
    else if (cmd === 'heal') await heal();
    else if (cmd === 'fetch') await fetchRange(process.argv[3], process.argv[4]);
    else if (cmd === 'snchannel') await snChannel(process.argv[3]);
    else if (cmd === 'groupmessages') await groupMessages(process.argv[3]);
    else if (cmd === 'tweetreplies') await tweetReplies(process.argv[3]);
    else if (cmd === 'realtime') await realtime(process.argv[3]);
    else if (cmd === 'login') await cdpLogin();
    else out({ ok: false, error: 'unknown cmd: ' + cmd });
  } catch (e) {
    out({ ok: false, error: String(e && e.message || e) });
  }
  // connectOverCDP 的 WebSocket 会保持事件循环活跃，必须显式退出，否则进程挂住。
  process.exit(0);
})();
