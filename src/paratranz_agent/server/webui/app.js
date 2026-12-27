/* paratranz-agent WebUI —— 原生 JS，零构建，零依赖 */
'use strict';

const $ = (s, root) => (root || document).querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

// 渲染代次：每次 render() 递增。异步渲染器在 await 之后比对它，
// 不一致说明用户已经切了视图，不能再往 #main 写（否则会把新视图顶掉）。
let renderEpoch = 0;

const state = {
  view: 'overview',
  settings: null,
  project: null,
  files: [],
  dirs: [],
  jobs: [],
  tools: [],
  openJobs: new Set(),
  logCount: 0,
  health: null,
  wbSel: '',        // 「回写」页当前选中的提取记录
  _wbStop: null,    // 回写参数区的停止钩子（换记录 / 切页前先掐掉轮询）
  agentReplyHtml: '',   // 最近一次 Agent 回复的 HTML（含 needs_confirm 提示，切页重绘不丢）
  /* 词条级实时进度：id → {original, translation, status, reason, ts}。
     来自 SSE 的 `item` 事件；只做展示，成败一律以任务结果里的计数为准。 */
  live: new Map(),
  liveJob: '',
  /* 「词条」页的筛选与游标。平台没有服务端搜索（实测 `search`/`q` 参数被忽略），
     所以只有阶段/文件两个服务端条件 + 本地过滤，不假装能全库搜。
     `loadedKey` 记录"当前这批数据是哪个查询条件拉回来的"——用它判断要不要发请求，
     而不是拿 `items.length===0` 当"没加载过"：后者在"查无结果"时会无限重拉（自激）。 */
  str: { file: '', stage: '0', page: 1, size: 50, q: '', serverQ: '',
         localOnly: false, localHours: '', localTotal: 0, missing: 0, err: '',
         scanned: 0, truncated: false, searchMode: '',
         items: [], total: 0, pages: 0,
         sel: null, detail: null, loading: false, loadedKey: '',
         // 非空 = 任务下钻模式：items 来自 /api/jobs/{id}/strings 或 /api/ledger/strings，
         // 不再按页向服务端取数（筛查只看这 N 条）
         jobId: '' },
  /* 「文件」页展开的文件与其词条列表。和 state.str 分开：两页各有自己的
     筛选与游标，混用会出现"在文件页翻页，词条页的页码也跟着变"。 */
  fileView: { fid: '', page: 1, size: 50, stage: '', q: '', items: [], total: 0, pages: 0,
              loadedKey: '', loading: false },
  /* 词条详情是**全局**的：词条页与文件页都能打开同一条，且共用同一份
     「原文 / 译文 / 两份记录」。放在某一页的状态里，另一页就看不到它。 */
  detail: null,
  detailId: null,
  /* 批量选择：词条页与文件页共用一份（两页都能选，操作按钮只有一处实现） */
  batch: new Set(),
  /* 「待复核」页：被占位符/规则拦截的译文队列 */
  blocked: { status: 'pending', q: '', kind: 'all', kind_counts: {}, reviewCount: '', page: 1, size: 50, items: [], total: 0, pending_count: 0, loading: false, sel: new Set() },
};

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/* 双语字段取值：后端把 `xxx` 与 `xxx_en` 两份一起给（工具清单、提取器元信息、
 * 任务名），界面按当前语言挑一个。中文优先原字段，英文缺 `_en` 就回落中文——
 * 第三方导入的提取器只有中文描述，回落比显示空白更接近真实。
 * 与 `t()` 的分工：`t()` 管**前端模板里的固定文案**（走字典），
 * `L()` 管**后端数据里的动态文案**（后端本来就两端都给了，不必进字典）。 */
function L(obj, key) {
  if (!obj) return '';
  const base = obj[key] || '';
  if (typeof isEn !== 'function' || !isEn()) return base;
  return obj[key + '_en'] || base;
}

/* ------------------------------------------------------------------ API */
async function api(method, path, body, opts) {
  const opt = { method, headers: {} };
  if (opts && opts.signal) opt.signal = opts.signal;
  if (body !== undefined) {
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const res = await fetch(path, opt);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { error: text }; }
  if (!res.ok) {
    const msg = (data && (data.error || data.detail)) || res.statusText;
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }
  return data;
}

/* ----------------------------------------------------------- 系统目录/文件选择器 */
function browseBtnHtml(targetSelector, opts) {
  const o = opts || {};
  const kind = o.kind === 'file' ? 'file' : 'dir';
  const label = o.label || (kind === 'file' ? '选择文件…' : '浏览…');
  const title = o.title || (kind === 'file' ? '选择文件' : '选择目录');
  const exts = o.exts || '';
  return `<button type="button" class="btn btn-browse" data-pick-target="${esc(targetSelector)}"
    data-pick-kind="${esc(kind)}" data-pick-title="${esc(title)}"
    ${exts ? `data-pick-exts="${esc(exts)}"` : ''}
    title="${esc(t(title))}">${esc(t(label))}</button>`;
}

async function pickLocalPath(inputEl, opts) {
  const o = opts || {};
  const kind = o.kind === 'file' ? 'file' : 'dir';
  const btn = o.btn || null;
  const origText = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = t('等待选择…');
  }
  try {
    const initialDir = (inputEl && inputEl.value ? String(inputEl.value).trim() : '')
      || String(o.initialDir || '').trim();
    const res = await api('POST', '/api/fs/pick', {
      kind,
      title: o.title || '',
      initial_dir: initialDir,
      exts: o.exts || '',
    });
    if (res && res.path && inputEl) {
      inputEl.value = res.path;
      if (typeof inputEl.dispatchEvent === 'function' && typeof Event === 'function') {
        inputEl.dispatchEvent(new Event('input', { bubbles: true }));
        inputEl.dispatchEvent(new Event('change', { bubbles: true }));
      } else {
        if (typeof inputEl.oninput === 'function') inputEl.oninput();
        if (typeof inputEl.onchange === 'function') inputEl.onchange();
      }
      return res.path;
    }
    return '';
  } catch (e) {
    toast(e.message, true);
    return '';
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }
}

function wireBrowseButtons(scope) {
  const root = scope || document;
  if (!root || typeof root.querySelectorAll !== 'function') return;
  root.querySelectorAll('[data-pick-target]').forEach((btn) => {
    btn.onclick = () => {
      const sel = btn.dataset.pickTarget;
      const input = $(sel, root) || $(sel);
      if (!input) return;
      pickLocalPath(input, {
        kind: btn.dataset.pickKind || 'dir',
        title: btn.dataset.pickTitle || '',
        exts: btn.dataset.pickExts || '',
        btn,
      });
    };
  });
}

/* ------------------------------------------------------------------ 视图元信息 */
const VIEWS = {
  overview:   { group: '工作台', name: '概览' },
  hub:        { group: '工作台', name: 'Agent 中台' },
  jobs:       { group: '工作台', name: '任务' },
  strings:    { group: '工作台', name: '词条' },
  blocked:    { group: '工作台', name: '待复核' },
  files:      { group: '工作台', name: '文件' },
  extract:    { group: '工作台', name: '提取' },
  writeback:  { group: '工作台', name: '回写' },
  tools:      { group: '工作台', name: '工具' },
  models:     { group: '配置',   name: '模型' },
  prompts:    { group: '配置',   name: '提示词' },
  settings:   { group: '配置',   name: '项目' },
  data:       { group: '观测',   name: '数据' },
  logs:       { group: '观测',   name: '日志' },
  usage:      { group: '观测',   name: '开销' },
  extensions: { group: '扩展',   name: '插件与技能' },
  prefs:      { group: '系统',   name: '设置' },
};

function setCrumb(view) {
  const v = VIEWS[view] || { group: '', name: view };
  $('#crumb').innerHTML = `${esc(v.group)} / <b>${esc(v.name)}</b>`;
}

function pageHead(title, sub, acts) {
  return `<div class="pagehead">
    <div><h1>${esc(title)}</h1>${sub ? `<div class="sub">${sub}</div>` : ''}</div>
    <div class="acts">${acts || ''}</div>
  </div>`;
}

function metric(k, v, opts) {
  const o = opts || {};
  return `<div class="metric${o.cls ? ' ' + o.cls : ''}">
    <div class="k">${esc(k)}</div>
    <div class="v">${v}${o.unit ? `<small>${esc(o.unit)}</small>` : ''}</div>
    ${o.ico ? `<div class="ico">${o.ico}</div>` : ''}
  </div>`;
}

/* 后端特意把「读不到」和「0」分成两个字段（tasks_error / terms_error），
   前端以前只读数字，token 过期时显示「术语 0 条」，与真空库一模一样 ——
   用户会去补术语，实际是读失败。这里把失败显示出来。 */
function renderMetricOrError(k, v, err, opts) {
  if (!err) return metric(k, v, opts);
  const o = opts || {};
  return `<div class="metric${o.cls ? ' ' + o.cls : ''}" title="${esc(err)}">
    <div class="k">${esc(k)}</div>
    <div class="v" style="color:var(--err);font-size:15px">读取失败</div>
    ${o.ico ? `<div class="ico">${o.ico}</div>` : ''}
  </div>`;
}

/* ------------------------------------------------------------------ UI 基础 */
let toastTimer = null;
function toast(msg, isErr = false) {
  const el = $('#toast');
  // toast 是渲染后动态生成的，不经过 render()，这里单独过一遍翻译
  el.textContent = typeof trText === 'function' ? trText(String(msg)) : msg;
  el.className = 'toast show' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 3200);
}

function fmtNum(n) {
  n = Number(n) || 0;
  if (n >= 1e9) return (n / 1e9).toFixed(2) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n);
}

function fmtBytes(n) {
  const b = Number(n) || 0;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function setConn(ok, text) {
  const el = $('#connState');
  el.className = 'pill ' + (ok ? 'ok' : 'err');
  el.textContent = text;
}

function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

/* ------------------------------------------------------------------ 主题 */
// 首帧的主题由 index.html 里的内联脚本先定好（避免闪一下深色）。
// 三态：system（跟随系统）/ dark / light —— 存在 localStorage 的 ptz-theme。
const THEME_KEY = 'ptz-theme';

function themePref() {
  let v = null;
  try { v = localStorage.getItem(THEME_KEY); } catch { v = null; }
  return v === 'light' || v === 'dark' || v === 'system' ? v : 'system';
}

function systemTheme() {
  return window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches
    ? 'light' : 'dark';
}

// 实际生效的主题（system 时解析成当前系统主题）
function themeCurrent() {
  const p = themePref();
  return p === 'system' ? systemTheme() : p;
}

// persist=false：启动时只同步，不把「跟系统」写死成用户选择
function applyTheme(pref, persist) {
  const next = pref === 'light' || pref === 'dark' ? pref : 'system';
  const root = document.documentElement;
  if (root && root.dataset) {
    root.dataset.theme = next === 'system' ? systemTheme() : next;
    root.dataset.themePref = next;
  }
  if (persist !== false) {
    try { localStorage.setItem(THEME_KEY, next); } catch { /* 无痕模式写不了，不影响观感 */ }
  }
  return next;
}

function toggleTheme() {
  return applyTheme(themeCurrent() === 'light' ? 'dark' : 'light');
}

// 跟随系统时，操作系统切深浅色要立刻反映出来
if (window.matchMedia) {
  const mq = window.matchMedia('(prefers-color-scheme: light)');
  const onChange = () => { if (themePref() === 'system') applyTheme('system', false); };
  if (mq.addEventListener) mq.addEventListener('change', onChange);
  else if (mq.addListener) mq.addListener(onChange);
}

/* ------------------------------------------------------ 语言（i18n 外壳） */
// 静态区（侧栏 / 顶栏 / 日志面板）不经过 render()，单独翻一次；
// 切换语言用整页重载：状态最少、不可能出现半中半英的残留。
function applyChromeLang() {
  if (typeof translateDom !== 'function') return;
  const nav = $('#nav');
  const top = $('.topbar');
  const logp = $('#logPanel');
  if (nav) translateDom(nav);
  if (top) translateDom(top);
  if (logp) translateDom(logp);
  // 启动时就按当前语言标好 <html lang>：只在切换语言时设会让英文界面
  // 顶着 lang="zh-CN"（影响读屏与拼写检查，也误导任何按 lang 判断的逻辑）
  const root = document.documentElement;
  if (root) {
    const en = isEn();
    root.setAttribute('lang', en ? 'en' : 'zh-CN');
    root.dataset.lang = en ? 'en' : 'zh';
  }
  if (isEn()) document.title = 'Paratranz Agent · Console';
}

function setLang(lang) {
  applyLang(lang, () => { window.location.reload(); });
}

/* ------------------------------------------------------------------ 日志 */
function pushLog(entry) {
  const box = $('#logBody');
  const div = document.createElement('div');
  div.className = 'l ' + (entry.level || 'info');
  const t = document.createElement('span');
  t.className = 't';
  t.textContent = fmtTime(entry.ts || Date.now() / 1000);
  div.appendChild(t);
  div.appendChild(document.createTextNode(entry.msg || ''));
  box.appendChild(div);
  state.logCount++;
  $('#logCount').textContent = `(${state.logCount})`;
  while (box.childElementCount > 500) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

function connectSSE() {
  const es = new EventSource('/api/events');
  const dot = $('#sseDot');
  es.onopen = () => { dot.classList.add('on'); };
  es.onerror = () => { dot.classList.remove('on'); };
  es.onmessage = (ev) => {
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    if (data.type === 'log') {
      pushLog(data.entry);
      if (data.job_id && data.entry) appendJobLog(data.job_id, data.entry);
    } else if (data.type === 'job') {
      pushLog({ ts: data.ts, level: data.job.status === 'failed' ? 'error' : 'info',
                msg: `任务 ${data.job.tool} → ${data.job.status}` });
      const st = data.job.status;
      if (st && st !== 'running' && st !== 'queued') {
        if (!state.liveJob || data.job.id === state.liveJob) {
          settleLive(st);
        }
        scheduleProjectRefresh();     // 写完了就让概览的「待翻译」跟上
        refreshBlockedBadge();
        if (state.view === 'blocked' && (data.job.tool === 'blocked_review' || data.job.tool === 'translate')) {
          const hasDirty = !!(state._bkHasDirty && state._bkHasDirty());
          const editing = document.activeElement && document.activeElement.classList
            && document.activeElement.classList.contains('bk-tr');
          if (hasDirty || editing) {
            toast('后台任务已完成，保存当前修改后点「刷新」查看最新队列');
          } else {
            renderBlocked($('#main'));
          }
        }
      }
      refreshJobs();
    } else if (data.type === 'item') {
      pushItems(data.job_id, data.items, data.ts);
    } else if (data.type === 'settings') {
      state.settings = data.settings;
      $('#dryRun').checked = !!data.settings.dry_run;
    } else if (data.type && String(data.type).startsWith('hub_')) {
      if (typeof handleHubSSE === 'function') handleHubSSE(data);
    }
  };
}

/* ------------------------------------------------------------------ 导航 */
function switchView(v) {
  // 防抖定时器不清理的话，300ms 后会把插件页画到别的视图上
  clearTimeout(state._extTimer);
  // 回写页的轮询/倒计时要跟着切页一起停（页面被换掉后没人再写这块 DOM）
  if (state._wbStop) { state._wbStop(); state._wbStop = null; }
  // 离开词条/文件页时中止未完成的长列表请求，避免占满浏览器 6 个 HTTP/1.1 连接导致其他页面（如待复核）排队卡死
  if (v !== 'strings' && state._strAbort) {
    try { state._strAbort.abort(); } catch { /* 静默 */ }
    state._strAbort = null;
    if (state.str) state.str.loading = false;
  }
  if (v !== 'files' && state._fileAbort) {
    try { state._fileAbort.abort(); } catch { /* 静默 */ }
    state._fileAbort = null;
    if (state.fileView) state.fileView.loading = false;
  }
  // 换页就丢掉批量选择：否则在文件页勾的条目会跟着到词条页，
  // 而那一页根本看不到它们 —— 一次批量操作就打到"看不见的地方"。
  if (state.view !== v && state.batch && state.batch.size) state.batch.clear();
  state.view = v;
  $$('#nav button').forEach((b) => b.classList.toggle('active', b.dataset.view === v));
  setCrumb(v);
  render();
}

function render() {
  renderEpoch++;
  const main = $('#main');
  const v = state.view;
  if (v === 'overview') renderOverview(main);
  else if (v === 'hub') { if (typeof renderHub === 'function') renderHub(main); }
  else if (v === 'jobs') renderJobs(main);
  else if (v === 'strings') renderStrings(main);
  else if (v === 'blocked') renderBlocked(main);
  else if (v === 'files') renderFiles(main);
  else if (v === 'extract') renderExtract(main);
  else if (v === 'writeback') renderWriteback(main);
  else if (v === 'tools') renderTools(main);
  else if (v === 'models') renderModels(main);
  else if (v === 'prompts') renderPrompts(main);
  else if (v === 'settings') renderSettings(main);
  else if (v === 'data') renderData(main);
  else if (v === 'logs') renderLogs(main);
  else if (v === 'usage') renderUsage(main);
  else if (v === 'extensions') renderExtensions(main);
  else if (v === 'prefs') renderPrefs(main);
  // 统一在 DOM 边界做英文替换：所有渲染器都不必关心 i18n
  if (typeof translateDom === 'function') translateDom(main);
}

/* ------------------------------------------------------------------ 概览 */
function dirTable(dirs) {
  if (!dirs || !dirs.length) return '<div class="empty">还没有目录数据，点「刷新」</div>';
  return `<table>
    <thead><tr><th>目录</th><th class="num">待翻译</th><th class="num">已翻译</th>
      <th class="num">有疑问</th><th>进度</th></tr></thead>
    <tbody>${dirs.map((d) => `<tr>
      <td class="mono">${esc(d.dir)}</td>
      <td class="num" style="color:${d.pending ? 'var(--warn)' : 'inherit'}">${d.pending}</td>
      <td class="num">${d.translated}/${d.total}</td>
      <td class="num" style="color:${d.disputed ? 'var(--err)' : 'inherit'}">${d.disputed || '—'}</td>
      <td><span class="mini-bar"><i style="width:${d.percent}%"></i></span>
          <span class="dim" style="margin-left:6px">${d.percent}%</span></td>
    </tr>`).join('')}</tbody>
  </table>`;
}

function renderOverview(main) {
  const p = state.project;
  if (!p) {
    main.innerHTML = pageHead('概览', '尚未连接项目') + `
      <div class="card">
        <p class="muted">先去「项目」填 ParaTranz API Token 和项目编号，然后点「测试连接」。</p>
        <button class="btn primary" id="goSettings">去配置</button>
      </div>`;
    $('#goSettings').onclick = () => switchView('settings');
    return;
  }

  const g = p.progress;
  // 与目录表使用同一份 /api/project 快照（FileItem.pending 已扣除 hidden），杜绝跨时间戳口径打架
  const dirs = Array.isArray(p.dirs) ? p.dirs : (state.dirs || []);
  const pending = g.pending != null
    ? Number(g.pending)
    : Math.max(0, Number(g.total || 0) - Number(g.translated || 0) - Number(g.hidden || 0));
  const dirPendingSum = dirs.reduce((acc, d) => acc + Number(d.pending || 0), 0);
  const snapTs = p.snapshot_at ? Number(p.snapshot_at) : (state.projectAt ? state.projectAt / 1000 : 0);
  const pendingMismatch = dirs.length > 0 && dirPendingSum !== pending;
  // 任务口径：平台把任务长期挂在 status=0（未结项），其中可能已经没有任何待翻译。
  // 只报"进行中"会让用户以为有这么多任务正在被处理（实测 8 个里 1 个是 0 条待翻译）。
  const ts = p.task_summary || { open: (p.tasks || []).filter((t) => t.status === 0).length,
                                with_pending: 0, pending_strings: 0 };
  // 文案不带「平台任务」前缀：页头自己加，右侧 kv 的标签已经有了
  const taskText = ts.open
    ? `${ts.open} 个未结项` + (ts.with_pending
        ? ` · ${ts.with_pending} 个还有待翻译（${ts.pending_strings} 条）`
        : ' · 均无待翻译词条')
    : '0 个';

  main.innerHTML = `
    ${pageHead(
      p.project.name || ('项目 ' + p.project.id),
      `${esc(p.project.source)} → ${esc(p.project.dest)}
       ${p.project.game_version ? ` · 游戏 ${esc(p.project.game_version)}` : ''}
       ${p.project.project_version ? ` · 汉化 ${esc(p.project.project_version)}` : ''}
       · 任务功能${p.project.task_enabled ? '已开启' : '<b style="color:var(--warn)">未开启</b>'}
       · 校对等级 ${p.project.review_mode}
       · ${p.tasks_error
          ? '<b style="color:var(--err)" title="' + esc(p.tasks_error) + '">平台任务读取失败</b>'
          : `平台任务 ${esc(taskText)}`}${
          snapTs ? ` · 数据更新于 ${fmtTime(snapTs)}` : ''}${
          pendingMismatch ? ` · <b style="color:var(--warn)">目录汇总待翻译（${dirPendingSum}）与总览（${pending}）存在差异，请点刷新</b>` : ''}`,
      '<button class="btn" id="syncTmBtn" title="从 ParaTranz 拉取已检查/已审核的高质量译文预热本地 FTS5 模糊翻译记忆">同步 TM</button> <button class="btn" id="syncProjProg" title="触发 ParaTranz 重算所有文件的已翻译/已检查统计进度">修复进度</button> <button class="btn" id="editProjVer">版本号</button> <button class="btn" id="refreshProj">刷新</button>'
    )}

    ${state.llmReady ? '' : `
      <div class="notice warn">
        <b>还不能执行任务</b>：尚未配置模型 API。翻译、校对、术语、规范都要调用模型，
        请先到 <a href="#" data-goto="models">「模型」</a> 页填写 API 地址、模型名与 API Key。
      </div>`}

    <div class="metrics">
      ${metric('已翻译', `${g.translated}<small>/ ${g.total}</small>`, { ico: '▤' })}
      ${metric('进度', g.percent + '%', { cls: 'accent', ico: '◐' })}
      ${metric('待翻译', pending, { cls: pending ? 'warn' : '', ico: '◌' })}
      ${metric('已检查', g.checked, { ico: '✓' })}
      ${metric('已审核', g.reviewed, { ico: '◎' })}
      ${metric('有疑问', g.disputed, { cls: g.disputed ? 'err' : '', ico: '?' })}
      ${metric('文件', g.files, { ico: '▦' })}
      ${metric('词数', fmtNum(g.words), { ico: '#' })}
      ${renderMetricOrError('术语', p.terms, p.terms_error, { ico: '≡' })}
      ${metric('本地 TM', p.local_tm_stats ? `${p.local_tm_stats.total}<small>高质 ${p.local_tm_stats.verified}</small>` : p.local_tm, { ico: '⧉' })}
    </div>

    <div class="split">
      <div>
        <h3>目录进度 <span class="cnt">${dirs.length} 个目录</span></h3>
        <div class="card tight">${dirTable(dirs)}</div>

        <h3>最近任务 <span class="cnt">${state.jobs.length} 个</span></h3>
        <div id="recentJobs"></div>
      </div>

      <div>
        <div class="row" style="align-items:center;justify-content:space-between;margin-top:16px;margin-bottom:8px">
          <h3 style="margin:0">给 Agent 下指令</h3>
          <button class="btn sm" id="goAgentHub">打开 Agent 中台 →</button>
        </div>
        <div class="card">
          <div class="agent-box">
            <textarea class="field" id="agentText"
              placeholder="例如：把未翻译的翻完并校对 / 翻 100 条 / 整理术语 / 出汉化规范 / 全流程跑一遍"></textarea>
            <button class="btn primary" id="agentSend">执行</button>
          </div>
          <div class="hint">
            <button data-t="翻译 100 条">翻译 100 条</button>
            <button data-t="校对">校对</button>
            <button data-t="整理术语">整理术语</button>
            <button data-t="出汉化规范">出规范</button>
            <button data-t="分派任务">分派任务</button>
            <button data-t="全流程">全流程</button>
          </div>
          <div id="agentReply" class="dim" style="margin-top:8px;font-size:11.5px">${
            state.agentReplyHtml || ''}</div>
        </div>

        <h3>状态</h3>
        <div class="card">
          <div class="kv"><span class="k">演练模式</span>
            <span class="v" style="color:${state.settings && state.settings.dry_run ? 'var(--warn)' : 'var(--ok)'}">
              ${state.settings && state.settings.dry_run ? '开启（只预览不写）' : '关闭（真实写入）'}</span></div>
          <div class="kv"><span class="k">模型 API</span>
            <span class="v" style="color:${state.llmReady ? 'var(--ok)' : 'var(--err)'}">
              ${state.llmReady ? '已配置' : '未配置'}</span></div>
          <div class="kv"><span class="k">游戏版本</span><span class="v">${esc(p.project.game_version || '未设置')}</span></div>
          <div class="kv"><span class="k">项目版本</span><span class="v">${esc(p.project.project_version || '未设置')}</span></div>
          <div class="kv"><span class="k">平台任务</span><span class="v">${esc(taskText)}</span></div>
          <div class="kv"><span class="k">本地 TM</span><span class="v">${p.local_tm_stats ? `${p.local_tm_stats.total} 条（高质 ${p.local_tm_stats.verified} 条${p.local_tm_stats.fts_ready ? ' · FTS5' : ''}）` : `${p.local_tm} 条`}</span></div>
          <div class="kv"><span class="k">术语</span><span class="v">${p.terms} 条</span></div>
          <div class="kv"><span class="k">目录</span><span class="v">${dirs.length} 个</span></div>
        </div>
      </div>
    </div>
  `;

  $('#refreshProj').onclick = () => refreshAll();
  const tmBtn = $('#syncTmBtn');
  if (tmBtn) tmBtn.onclick = () => openSyncTmDialog(tmBtn);
  const spBtn = $('#syncProjProg');
  if (spBtn) spBtn.onclick = () => triggerSyncProgress(spBtn);
  const verBtn = $('#editProjVer');
  if (verBtn) verBtn.onclick = () => openProjectVersionDialog(p.project);
  const goHubBtn = $('#goAgentHub');
  if (goHubBtn) {
    goHubBtn.onclick = () => {
      const txt = ($('#agentText') && $('#agentText').value) || '';
      if (typeof openHubWithPrompt === 'function') openHubWithPrompt(txt);
      else switchView('hub');
    };
  }
  $('#agentSend').onclick = sendAgent;
  main.querySelectorAll('[data-goto]').forEach((a) => {
    a.onclick = (e) => { e.preventDefault(); switchView(a.dataset.goto); };
  });
  $$('.hint button').forEach((b) => {
    b.onclick = () => { $('#agentText').value = b.dataset.t; sendAgent(); };
  });
  $('#agentText').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) sendAgent();
  });
  if (!state.llmReady) {
    const ta = $('#agentText');
    if (ta) { ta.disabled = true; ta.placeholder = '请先在「模型」页配置 API 后再下指令'; }
    const btn = $('#agentSend');
    if (btn) btn.disabled = true;
  }
  renderRecentJobs();
}

function renderRecentJobs() {
  const box = $('#recentJobs');
  if (!box) return;
  const rows = state.jobs.slice(0, 5);
  box.innerHTML = rows.length
    ? rows.map(jobCard).join('')
    : '<div class="empty">还没有任务</div>';
  bindJobCards(box);
}

async function sendAgent() {
  const text = ($('#agentText').value || '').trim();
  if (!text) return;
  const btn = $('#agentSend');
  const ep = renderEpoch;      // 切页后 #agentReply 已经不在文档里了，别再往里写
  if (btn) btn.disabled = true;
  try {
    const res = await api('POST', '/api/agent', { text, execute: true });
    state.agentReplyHtml = agentReplyHtml(res);
    const box = ep === renderEpoch ? $('#agentReply') : null;
    if (box) box.innerHTML = state.agentReplyHtml;

    const jobs = res.job_ids || [];
    const needs = res.needs_confirm || [];
    if (jobs.length) {
      // 任务已经真的提交了：哪怕已经切页也要说清楚，免得用户以为没提交再点一次
      toast(`已提交 ${jobs.length} 个任务` + (box ? '' : '（页面已切换，去「任务」页看结果）'));
      await refreshJobs();
    } else if (needs.length) {
      toast(`${needs.length} 个动作需要你手动确认风险后再执行`, true);
    } else {
      toast('没有可执行的动作', true);
    }
  } catch (e) {
    toast(e.message, true);
  } finally {
    // 未配置模型时按钮本来就该是禁用的，别在这里无条件解禁
    if (btn) btn.disabled = !state.llmReady;
  }
}

/* Agent 回复区：把「动态调用的本机技能」与「需要人工确认的危险动作」明写出来，别静默丢弃 */
function agentReplyHtml(res) {
  const steps = res.steps || [];
  const needs = res.needs_confirm || [];
  const skills = res.used_skills || [];
  const skillLine = skills.length
    ? `<div class="row" style="gap:6px;margin-top:6px;flex-wrap:wrap">
         <span class="dim" style="font-size:11.5px">${t('已按需加载本机能力：')}</span>
         ${skills.map((s) => `<span class="tag ok" title="${esc(s.target_path || s.path || '')}">${esc(s.id)} · ${esc(s.source === 'discovered' ? t('动态链接') : t('已导入'))}</span>`).join('')}
       </div>`
    : '';
  const stepLine = steps.length
    ? `<div class="mono muted" style="margin-top:6px">${steps
        .map((s) => `${esc(s.tool)}(${esc(JSON.stringify(s.args || {}))})`).join(' → ')}</div>`
    : '';
  const needBox = needs.length ? `
    <div class="notice warn" style="margin-top:8px;font-size:12px">
      <b>以下动作会在本机执行代码，需到对应页面勾选风险确认后再执行：</b>
      <ul style="margin:6px 0 0 18px;padding:0;line-height:1.7">
        ${needs.map((n) => `<li><b class="mono">${esc(n.tool)}</b>
          <span class="mono dim" style="font-size:11px">${esc(JSON.stringify(n.args || {}))}</span>
          ${n.why ? `<div class="dim" style="font-size:11px">${esc(n.why)}</div>` : ''}</li>`).join('')}
      </ul>
      <div class="dim" style="font-size:11px;margin-top:4px">
        这些步骤<b>没有</b>被自动提交；去「提取」页选好提取器，点「开始提取」并阅读风险确认。
      </div>
    </div>` : '';
  return `${esc(res.reply || '')} <span class="tag">${esc(res.source || '')}</span>`
    + skillLine + stepLine + needBox;
}

/* ------------------------------------------------------------------ 任务 */
function jobCard(j) {
  const dur = j.duration != null ? `${j.duration}s` : '—';
  return `
  <div class="job ${state.openJobs.has(j.id) ? 'open' : ''}" data-job="${esc(j.id)}">
    <div class="hd">
      <span class="status ${esc(j.status)}">${esc(j.status)}</span>
      <span class="name">${esc(j.tool)}</span>
      <span class="meta">${esc(j.origin)} · ${fmtTime(j.created_at)} · ${dur}</span>
      <div class="spacer"></div>
      ${j.result && (j.result.written || j.result.would_write)
        ? `<button class="btn sm" data-jobstrings="${esc(j.id)}" style="margin-right:6px"
             title="查看这个任务写入/判定过的具体词条">本批 ${j.result.written || j.result.would_write} 条</button>`
        : ''}
      ${j.status === 'running' || j.status === 'queued'
        ? `<button class="btn danger" data-cancel="${esc(j.id)}" style="padding:3px 9px;font-size:12px">取消</button>`
        : ''}
    </div>
    <div class="bd">
      ${j.error ? `<div style="color:var(--err);font-size:12.5px">${esc(j.error)}</div>` : ''}
      ${(j.result && j.result.blocked_samples && j.result.blocked_samples.length) ? `
        <div class="notice warn" style="font-size:12px">
          <b>被拦 ${j.result.blocked || j.result.blocked_samples.length} 条</b>：占位符/控制符不一致或空译文，
          <b>未写回平台</b>（这几条在平台上仍是原状态，不要当成已翻译）。
          <ul style="margin:6px 0 0 18px;padding:0">
            ${j.result.blocked_samples.slice(0, 10).map((b) => `<li>
              <span class="mono">${esc(String(b.id))}</span>
              ${esc(clip(b.original || '', 60))}
              <span class="dim">— ${esc(b.reason || '')}</span></li>`).join('')}
          </ul>
        </div>` : ''}
      ${j.result ? `<pre class="result">${esc(JSON.stringify(j.result, null, 2))}</pre>` : ''}
      ${(() => {
        const logs = Array.isArray(j.logs) ? j.logs : [];
        const total = Math.max(logs.length, Number(j.log_total || 0));
        if (!logs.length) {
          return '<div class="muted job-logs-empty" style="font-size:12.5px">暂无日志</div>';
        }
        const meta = total > logs.length
          ? `${t('任务日志')}（${t('显示最近')} ${logs.length} / ${t('共')} ${total} ${t('条')}）`
          : `${t('任务日志')}（${logs.length} ${t('条')}）`;
        return `<div class="job-log-head"><span class="job-log-count">${meta}</span></div>`
          + `<pre class="result job-logs">${logs.map((l) => `[${fmtTime(l.ts)}] ${esc(l.msg)}`).join('\n')}</pre>`;
      })()}
    </div>
  </div>`;
}

/* 收到某任务的实时 SSE 日志：同步进内存并原地追加到已展开的任务卡片（不重绘整页） */
function appendJobLog(jobId, entry) {
  if (!jobId || !entry) return;
  const job = (state.jobs || []).find((x) => x.id === jobId);
  if (job) {
    if (!Array.isArray(job.logs)) job.logs = [];
    job.logs.push(entry);
    if (job.logs.length > 500) job.logs.splice(0, job.logs.length - 500);
    job.log_total = Math.max(job.logs.length, Number(job.log_total || 0) + 1);
  }
  if (state.view !== 'jobs' || !state.openJobs.has(jobId)) return;
  const list = $('#jobList');
  if (!list) return;
  const card = [...list.querySelectorAll('.job')].find((el) => el.dataset.job === jobId);
  if (!card) return;
  const bd = card.querySelector('.bd');
  if (!bd) return;
  let pre = bd.querySelector('.job-logs');
  const line = `[${fmtTime(entry.ts)}] ${entry.msg || ''}`;
  if (!pre) {
    const empty = bd.querySelector('.job-logs-empty');
    if (empty) empty.remove();
    const hd = document.createElement('div');
    hd.className = 'job-log-head';
    hd.innerHTML = `<span class="job-log-count">${t('任务日志')}（1 ${t('条')}）</span>`;
    pre = document.createElement('pre');
    pre.className = 'result job-logs';
    pre.textContent = line;
    bd.appendChild(hd);
    bd.appendChild(pre);
    pre.scrollTop = pre.scrollHeight;
    return;
  }
  const nearBottom = (pre.scrollHeight - pre.scrollTop - pre.clientHeight) < 40;
  const lines = pre.textContent ? pre.textContent.split('\n') : [];
  lines.push(line);
  if (lines.length > 500) lines.splice(0, lines.length - 500);
  pre.textContent = lines.join('\n');
  const cnt = bd.querySelector('.job-log-count');
  if (cnt && job) {
    const total = Math.max(job.logs.length, Number(job.log_total || 0));
    cnt.textContent = total > job.logs.length
      ? `${t('任务日志')}（${t('显示最近')} ${job.logs.length} / ${t('共')} ${total} ${t('条')}）`
      : `${t('任务日志')}（${job.logs.length} ${t('条')}）`;
  }
  if (nearBottom) pre.scrollTop = pre.scrollHeight;
}

function bindJobCards(root) {
  root.querySelectorAll('.job').forEach((el) => {
    const id = el.dataset.job;
    const drill = el.querySelector('[data-jobstrings]');
    if (drill) {
      drill.onclick = (ev) => {
        ev.stopPropagation();
        openJobStrings(drill.dataset.jobstrings);
      };
    }
    el.querySelector('.hd').onclick = async (ev) => {
      if (ev.target.dataset.cancel || ev.target.dataset.jobstrings) return;
      if (state.openJobs.has(id)) {
        state.openJobs.delete(id);
        el.classList.remove('open');
      } else {
        state.openJobs.add(id);
        el.classList.add('open');
        try {
          const { job } = await api('GET', `/api/jobs/${id}`);
          const idx = state.jobs.findIndex((x) => x.id === id);
          if (idx >= 0) state.jobs[idx] = { ...state.jobs[idx], ...job };
          el.outerHTML = jobCard(job);
          bindJobCards(root);
        } catch { /* 忽略 */ }
      }
    };
    const btn = el.querySelector('[data-cancel]');
    if (btn) {
      btn.onclick = async (ev) => {
        ev.stopPropagation();
        try {
          await api('POST', `/api/jobs/${id}/cancel`);
          toast('已请求取消');
        } catch (e) { toast(e.message, true); }
      };
    }
  });
}

function renderJobs(main) {
  const running = state.jobs.filter((j) => j.status === 'running' || j.status === 'queued').length;
  main.innerHTML = `
    ${pageHead('任务', `共 ${state.jobs.length} 个 · 运行中 ${running} 个 · 点标题展开日志`,
      '<button class="btn" id="recentWrites" title="按本机账本列出最近 24 小时写入的词条">最近写入</button>'
      + '<button class="btn" id="refreshJobs" style="margin-left:6px">刷新</button>')}
    <div id="liveHost">${livePanel()}</div>
    <div id="jobList">${state.jobs.length ? state.jobs.map(jobCard).join('') : '<div class="empty">还没有任务</div>'}</div>`;
  $('#refreshJobs').onclick = () => refreshJobs(true);
  const recent = $('#recentWrites');
  if (recent) recent.onclick = () => openLedgerStrings(24);
  bindJobCards($('#jobList'));
  bindLiveAndRows($('#liveHost'));
}

/* 刷新页面后实时面板会空：从正在跑的那个任务把最近一批词条捞回来
 * （后端 `GET /api/jobs/{id}` 的 items 就是为这个准备的） */
async function hydrateLive(jobId) {
  if (!jobId || state.live.size) return;
  try {
    const { job } = await api('GET', `/api/jobs/${jobId}`);
    // await 期间 SSE 可能已经推进过：只在仍然为空时补，且只补缺失的 id，
    // 否则会把实时状态回写成更旧的快照
    if (state.live.size || !job || !Array.isArray(job.items)) return;
    state.liveJob = job.id;
    job.items.forEach((it) => {
      if (!it || it.id == null) return;
      const isStr = !it.kind && Number.isFinite(Number(it.id));
      const key = isStr ? Number(it.id) : String(it.id);
      if (state.live.has(key)) return;
      state.live.set(key, { ...it, id: key, _isStr: isStr, ts: Number(it.ts) || 0 });
    });
    paintLive();
  } catch { /* 拿不到就不显示，不挡其他功能 */ }
}

async function refreshJobs(rerender = false) {
  try {
    const { jobs } = await api('GET', '/api/jobs?limit=50');
    // 列表接口不带 logs（with_logs=False）；直接替换会把已展开卡片的日志抹掉，
    // 所以按 id 合并回旧的 logs
    const prevById = new Map((state.jobs || []).map((j) => [j.id, j]));
    state.jobs = (jobs || []).map((j) => {
      const old = prevById.get(j.id);
      return old && old.logs && old.logs.length
        ? { ...j, logs: old.logs, log_total: Math.max(Number(j.log_total || 0), Number(old.log_total || 0)) }
        : j;
    });
    const running = jobs.filter((j) => j.status === 'running' || j.status === 'queued').length;
    const badge = $('#badgeJobs');
    if (badge) badge.textContent = running > 0 ? String(running) : '';
    const alive = (state.liveJob && jobs.find((j) => j.id === state.liveJob && j.status === 'running'))
      || jobs.find((j) => j.status === 'running');
    if (alive) hydrateLive(alive.id);
    if (rerender || state.view === 'jobs') render();
    else if (state.view === 'overview') renderRecentJobs();

    // 已展开的任务卡片重新拉取最新权威日志（解决刷新/结束后仍停留在旧日志快照的问题）
    const openIds = [...state.openJobs].filter((id) => state.jobs.some((j) => j.id === id)).slice(0, 8);
    if (openIds.length && (rerender || state.view === 'jobs')) {
      const ep = renderEpoch;
      await Promise.all(openIds.map(async (id) => {
        try {
          const { job } = await api('GET', `/api/jobs/${id}`);
          if (!job) return;
          const idx = state.jobs.findIndex((x) => x.id === id);
          if (idx >= 0) state.jobs[idx] = { ...state.jobs[idx], ...job };
          if (state.view === 'jobs' && ep === renderEpoch) {
            const list = $('#jobList');
            const card = list && [...list.querySelectorAll('.job')].find((el) => el.dataset.job === id);
            if (card) {
              card.outerHTML = jobCard(state.jobs[idx] || job);
              bindJobCards(list);
            }
          }
        } catch { /* 静默 */ }
      }));
    }
  } catch { /* 静默 */ }
}

/* ------------------------------------------------------------------ 文件 */
function renderFiles(main) {
  const rows = state.files || [];
  const dirs = state.dirs || [];
  const fv = state.fileView;
  main.innerHTML = `
    ${pageHead('文件',
      `${rows.length} 个文件 · ${dirs.length} 个目录 · 点文件行展开该文件的全部词条，可就地改译文`,
      '<button class="btn" id="syncFilesProg" title="触发 ParaTranz 重算所有文件的已翻译/已检查统计进度">修复进度</button> <button class="btn" id="refreshFiles">刷新</button>')}
    ${state.detail ? strDetailHtml(state.detail) : ''}
    <div id="batchHost">${batchBarHtml()}</div>
    ${dirs.length ? dirs.map((d) => {
      const items = rows.filter((f) => f.dir === d.dir);
      return `
      <div class="dirblock">
        <div class="dirhead">
          <span class="dname mono">${esc(d.dir)}</span>
          <span class="muted">共 ${d.files} 文件 · ${d.total} 词条</span>
          <div class="spacer"></div>
          <span class="muted">待翻译 <b style="color:${d.pending ? 'var(--warn)' : 'inherit'}">${d.pending}</b></span>
          <span class="mini-bar"><i style="width:${d.percent}%"></i></span>
          <span class="muted" style="font-size:12px">${d.percent}%</span>
        </div>
        <table>
          <thead><tr>
            <th>文件</th><th class="num">总条数</th><th class="num">待翻译</th>
            <th class="num">已翻译</th><th class="num">有疑问</th><th>进度</th>
          </tr></thead>
          <tbody>
            ${items.map((f) => {
              const open = String(fv.fid) === String(f.id);
              return `
              <tr class="filerow${open ? ' open' : ''}" data-fid="${esc(f.id)}">
                <td class="mono"><span class="caret">${open ? '▾' : '▸'}</span>${esc(f.name.split('/').pop())}</td>
                <td class="num">${f.total}</td>
                <td class="num" style="color:${f.pending ? 'var(--warn)' : 'inherit'}">${f.pending}</td>
                <td class="num">${f.percent}%</td>
                <td class="num" style="color:${f.disputed ? 'var(--err)' : 'inherit'}">${f.disputed || '—'}</td>
                <td><span class="mini-bar"><i style="width:${f.percent}%"></i></span></td>
              </tr>
              ${open ? `<tr class="filepanel"><td colspan="6">${fileStringsPanelHtml(f)}</td></tr>` : ''}`;
            }).join('')}
          </tbody>
        </table>
      </div>`;
    }).join('') : '<div class="empty">还没有数据，先点刷新或去设置里连项目</div>'}`;

  $('#refreshFiles').onclick = () => loadFiles(true);
  const sfBtn = $('#syncFilesProg');
  if (sfBtn) sfBtn.onclick = () => triggerSyncProgress(sfBtn);
  bindFileRows(main);
  bindFilePanel(main);
  bindDetail(main);
  bindBatch(main);
  if (fv.fid && !fv.loading && fv.loadedKey !== fileQueryKey()) loadFileStrings();
}

function bindFileRows(root) {
  root.querySelectorAll('tr.filerow').forEach((tr) => {
    tr.onclick = () => {
      const fid = String(tr.dataset.fid || '');
      const fv = state.fileView;
      if (String(fv.fid) === fid) {          // 再点一次收起
        fv.fid = '';
        render();
        return;
      }
      Object.assign(fv, {
        fid, page: 1, stage: '', q: '', items: [], total: 0, pages: 0, loadedKey: '',
      });
      closeDetail();
      render();                              // 先铺开面板（显示"读取中"），再拉数据
    };
  });
}

function fileQueryKey() {
  const fv = state.fileView;
  return `${fv.fid}|${fv.page}|${fv.size}|${fv.stage}`;
}

/* 展开后的文件面板：该文件全部词条 + 就地编辑 + 实时回填 */
function fileStringsPanelHtml(f) {
  const fv = state.fileView;
  const q = fv.q.trim().toLowerCase();
  const shown = q
    ? fv.items.filter((r) => (r.original + '\u0000' + r.translation).toLowerCase().includes(q))
    : fv.items;
  return `<div class="filepanel-in">
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px">
      <b class="mono" style="font-size:12px">${esc(f.name)}</b>
      <span class="muted" style="font-size:11.5px">共 ${fv.total} 条${
        q ? ` · 本页匹配 ${shown.length}` : ''}</span>
      <div class="spacer"></div>
      <select class="field" id="fpStage" style="width:120px">
        ${[['', '全部阶段'], ['0', '未翻译'], ['1', '已翻译'], ['2', '有疑问'],
           ['3', '已检查'], ['5', '已审核'], ['9', '锁定']]
          .map(([v, label]) => `<option value="${v}"${fv.stage === v ? ' selected' : ''}>${label}</option>`)
          .join('')}
      </select>
      <input class="field" id="fpQ" placeholder="在本页内过滤原文/译文" style="width:180px"
        value="${esc(fv.q)}">
      <select class="field" id="fpSize" style="width:100px">
        ${[25, 50, 100, 200].map((n) => `<option value="${n}"${
          fv.size === n ? ' selected' : ''}>${n} 条/页</option>`).join('')}
      </select>
      <button class="btn sm" id="fpPrev"${fv.page <= 1 ? ' disabled' : ''}>上一页</button>
      <span class="dim" style="font-size:11.5px">${fv.page} / ${fv.pages || 1}</span>
      <button class="btn sm" id="fpNext"${fv.page >= (fv.pages || 1) ? ' disabled' : ''}>下一页</button>
    </div>
    ${shown.length ? `<table class="fp-table">
      <thead><tr><th style="width:30px"><input type="checkbox" id="fpPickAll"></th>
        <th style="width:36%">原文</th><th style="width:38%">译文（点一下即可改）</th>
        <th style="width:96px">阶段</th><th style="width:150px;white-space:nowrap">AI / 操作</th></tr></thead>
      <tbody>${shown.map((r) => `<tr data-sid="${esc(r.id)}">
        <td><input type="checkbox" data-pick="${esc(r.id)}"${
          state.batch.has(Number(r.id)) ? ' checked' : ''}></td>
        <td style="font-size:12px" data-editable="${esc(r.id)}">
          <div class="st-tr-text st-orig" data-no-i18n>${esc(r.original)}</div></td>
        <td style="font-size:12px" data-editable="${esc(r.id)}">
          <div class="st-tr-text st-trans" data-no-i18n>${r.translation
            ? esc(r.translation)
            : '<span class="dim">（空）</span>'}</div></td>
        <td style="white-space:nowrap"><span class="st-stage">${stageTag(r.stage)}</span></td>
        <td><span class="tag st-live"></span>
          <button class="btn sm" data-detail="${esc(r.id)}">详情</button></td>
      </tr>`).join('')}</tbody>
    </table>`
    : `<div class="empty">${fv.loading ? '读取中…'
        : (q ? '本页没有匹配的条目' : '这个阶段下没有词条')}</div>`}
    ${fv.total > fv.size ? `<div class="dim" style="font-size:11px;margin-top:6px">
      只显示当前页；改完点这一行右侧的「详情」可看上下文与两份记录。</div>` : ''}
  </div>`;
}

function bindFilePanel(main) {
  const fv = state.fileView;
  const reload = (patch) => {
    Object.assign(fv, patch);
    closeDetail();
    state.batch.clear();
    render();
    return loadFileStrings();
  };
  const st = $('#fpStage');
  if (st) st.onchange = (e) => reload({ stage: e.target.value, page: 1 });
  const sz = $('#fpSize');
  if (sz) sz.onchange = (e) => reload({ size: Number(e.target.value) || 50, page: 1 });
  const prev = $('#fpPrev');
  if (prev) prev.onclick = () => reload({ page: Math.max(1, fv.page - 1) });
  const next = $('#fpNext');
  if (next) next.onclick = () => reload({ page: fv.page + 1 });
  const qb = $('#fpQ');
  if (qb) {
    qb.oninput = () => {                     // 只筛 DOM，不重绘（重绘会失焦）
      fv.q = qb.value;
      const k = fv.q.trim().toLowerCase();
      const panel = qb.closest('.filepanel-in');
      if (!panel) return;
      panel.querySelectorAll('.fp-table tbody tr').forEach((tr) => {
        const cells = tr.querySelectorAll('.st-tr-text');
        const hay = [...cells].map((c) => c.textContent).join('\u0000').toLowerCase();
        tr.style.display = !k || hay.includes(k) ? '' : 'none';
      });
    };
  }
  // 点**译文**格子 → 就地变成编辑框。原文格子不绑：点原文却弹出译文编辑器
  // 会让人以为改的是原文（实测过，容易改错方向）。
  main.querySelectorAll('[data-editable]').forEach((td) => {
    if (!td.querySelector('.st-trans')) return;
    td.onclick = (ev) => {
      if (ev.target.closest('button')) return;
      if (td.querySelector('textarea')) return;
      openInlineEditor(td, Number(td.dataset.editable));
    };
  });
  main.querySelectorAll('[data-detail]').forEach((b) => {
    b.onclick = () => openString(Number(b.dataset.detail));
  });
}

/* 就地编辑：把译文格子换成 textarea + 保存/取消。
 * 不用 contenteditable：译文里本来就可能带 HTML 控制符，改起来风险更大。 */
function openInlineEditor(td, id) {
  const row = (state.fileView.items || []).find((r) => r.id === id)
    || (state.str.items || []).find((r) => r.id === id)
    || { id, translation: '' };
  // 存**整个格子**的 HTML：只存内层会把 `.st-trans` 这层也丢掉，
  // 取消之后实时回填就再也找不到这一格了（实测踩到）。
  const original = td.innerHTML;
  td.innerHTML = `<textarea class="field" style="width:100%;min-height:52px;font-size:12px"
      data-no-i18n>${esc(row.translation || '')}</textarea>
    <div style="display:flex;gap:6px;margin-top:4px">
      <button class="btn sm primary" data-save="1">保存</button>
      <button class="btn sm" data-cancel="1">取消</button>
      <span class="dim" style="font-size:11px">Ctrl+Enter 保存</span>
    </div>`;
  const box = td.querySelector('textarea');
  box.focus();
  const cancel = () => {
    // 取消时用**本地最新值**重建，而不是回滚到打开编辑器前的那份快照：
    // 编辑期间 AI 可能刚产出这条译文，回滚快照会把它抹掉。
    const cur = (state.fileView.items || []).find((r) => r.id === id)
      || (state.str.items || []).find((r) => r.id === id)
      || row;
    if (cur && cur.translation) {
      td.innerHTML = `<div class="st-tr-text st-trans" data-no-i18n>${
        esc(cur.translation)}</div>`;
    } else {
      td.innerHTML = original;
    }
  };
  const save = async () => {
    const ok = await saveInline(id, box.value);
    if (ok) return;          // 成功后由重绘接管
    cancel();
  };
  td.querySelector('[data-save]').onclick = save;
  td.querySelector('[data-cancel]').onclick = cancel;
  box.onkeydown = (ev) => {
    if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); save(); }
    if (ev.key === 'Escape') { ev.preventDefault(); cancel(); }
  };
}

/* 就地保存一条译文。成功返回 true，并把本地列表与行内文本一起更新。 */
async function saveInline(id, value) {
  try {
    const res = await api('PUT', '/api/strings/' + id, { translation: value });
    if (res.dry_run) {
      toast('演练模式：没有写平台。将提交 ' + JSON.stringify(res.would_write));
      return false;
    }
    const item = res.item;
    if (item) {
      patchLocalItem(id, item);
      applyLiveItems([{ id, translation: item.translation, stage: item.stage, status: 'written' }]);
    }
    // 平台确认已写但回读失败：不能说"没保存"，也不能假装界面上的值就是平台值
    toast(res.note ? res.note : '已写入平台');
    if (String(state.fileView.fid)) loadFileStrings();   // 重拉当前页：阶段/计数才是平台的真相
    return true;
  } catch (e) {
    toast(e.message, true);
    return false;
  }
}

async function loadFileStrings() {
  const fv = state.fileView;
  if (!fv.fid) return;
  if (state._fileAbort) {
    try { state._fileAbort.abort(); } catch { /* 静默 */ }
  }
  const ac = typeof AbortController === 'function' ? new AbortController() : null;
  state._fileAbort = ac;
  const key = fileQueryKey();
  fv.loading = true;
  let aborted = false;
  try {
    const params = new URLSearchParams({
      page: String(fv.page), page_size: String(fv.size), file: String(fv.fid),
    });
    if (fv.stage !== '') params.set('stage', fv.stage);
    const d = await api('GET', '/api/strings?' + params.toString(), undefined, ac ? { signal: ac.signal } : undefined);
    fv.items = d.items || [];
    fv.total = d.total || 0;
    fv.pages = d.pages || 0;
    fv.page = d.page || fv.page;
  } catch (e) {
    if (e && e.name === 'AbortError') { aborted = true; return; }
    fv.items = [];
    fv.total = 0;
    fv.pages = 0;
    toast(e.message, true);
  } finally {
    if (state._fileAbort === ac) state._fileAbort = null;
    if (!aborted) {
      fv.loading = false;
      fv.loadedKey = key;
    }
  }
  if (state.view === 'files') render();
}

async function loadFiles(rerender = false) {
  try {
    const { files, dirs } = await api('GET', '/api/files');
    state.files = files;
    state.dirs = dirs || [];
    if (rerender || state.view === 'files') render();
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------------ 词条工作台
 *
 * 为什么需要这一页：翻译与校对都是"模型批量改远端数据"，模型会出错。
 * 没有词条级视图时，人只能在 ParaTranz 网站里逐条翻 —— 出了问题既看不到
 * 是哪一条，也改不动，只能全盘信任报表。
 *
 * 两个入口共用同一份实时数据（`state.live`）：
 * - 「任务」页顶部的实时面板：AI 此刻在处理哪些词条、产出/被拦/失败各多少；
 * - 「词条」页：按阶段/文件浏览、改译文、看平台改动记录。
 */
const STR_STAGE_NAME = {
  0: '未翻译', 1: '已翻译', 2: '有疑问', 3: '已检查', 5: '已审核', 9: '锁定', '-1': '隐藏',
};
const STR_LIVE_NAME = {
  running: '处理中', ok: '已产出', tm: '记忆命中', blocked: '被拦', failed: '失败',
  written: '已写入', ended: '未回结果',
  pass: '校对通过', dispute: '打回', reset: '重置未翻译', skip: '未判定',
};
/* 校对结果 → 阶段徽章（写回事件自带 stage 时以它为准）。
 * 关键：只有"真的写回平台"的状态才映射阶段。`ok`（模型产出）与 `blocked`（被拦）
 * 都不映射 —— 曾经把模型产出当已写入，导致被拦的条目在列表里也显示「已翻译」。 */
const LIVE_STATUS_STAGE = { written: 1, pass: 3, dispute: 2, reset: 0 };
/* 这些状态才有资格改译文格：被拦/失败的译文**没有落库**，绝不能进列表 */
const LIVE_STATUS_HAS_TEXT = new Set(['ok', 'tm', 'written']);

/* 截断不能切在代理对中间：emoji/增补平面字符会被切成半个（显示成 ���） */
function clip(text, n) {
  const arr = Array.from(String(text == null ? '' : text));
  return arr.length > n ? arr.slice(0, n).join('') + '…' : arr.join('');
}

function stageTag(stage) {
  const v = Number(stage);
  const cls = v === 1 ? 'ok' : (v === 2 ? 'w' : '');
  return `<span class="tag ${cls}">${esc(STR_STAGE_NAME[v] || String(stage))}</span>`;
}

/* 文件路径只留末两级：真实项目里 `main.csv` 可能有几十个同名，
 * 只显示文件名等于没显示；显示全路径又会把表格挤变形。 */
function strFileTail(name) {
  const parts = String(name || '').split('/').filter(Boolean);
  return parts.length > 2 ? '…/' + parts.slice(-2).join('/') : parts.join('/');
}

/* 实时面板：优先显示"处理中"，再补最近有结果的，两类都只留 10 条 —— 面板要一眼看完 */
function livePanel() {
  // 按 ts 排序再取尾部：Map 的插入序不会因为值更新而移动，
  // 直接 slice(-10) 拿到的是"最晚首次出现的 10 个 id"，不是最近更新的 10 条。
  const all = [...state.live.values()].sort((a, b) => (a.ts || 0) - (b.ts || 0));
  if (!all.length) return '';
  const cnt = {};
  all.forEach((x) => { cnt[x.status] = (cnt[x.status] || 0) + 1; });
  const running = all.filter((x) => x.status === 'running').slice(-10);
  const rest = all.filter((x) => x.status !== 'running').slice(-10).reverse();
  const rows = running.concat(rest);
  const hasNonStr = all.some((x) => x.kind || x._isStr === false);
  return `<div class="card tight" id="liveStrip">
    <div style="display:flex;gap:10px;align-items:center;padding:8px 10px;flex-wrap:wrap">
      <b>${hasNonStr ? 'AI 实时进度' : 'AI 正在处理的词条'}</b>
      <span class="muted" style="font-size:11.5px">${
        ['running', 'ok', 'tm', 'pass', 'dispute', 'blocked', 'skip', 'failed', 'written', 'ended']
          .filter((k) => cnt[k])
          .map((k) => `${STR_LIVE_NAME[k] || k} ${cnt[k]}`).join(' · ') || '等待模型返回…'}</span>
      <div class="spacer"></div>
      <span class="dim mono" style="font-size:11px">${esc(state.liveJob || '')}</span>
    </div>
    <table>
      <thead><tr><th style="width:16%">状态</th><th>${hasNonStr ? '项目 / 步骤' : '原文'}</th><th>产出 / 原因</th></tr></thead>
      <tbody>${rows.map((r) => {
        const clickable = !r.kind && r._isStr !== false && Number.isFinite(Number(r.id));
        return `<tr${clickable ? ` data-sid="${esc(r.id)}" style="cursor:pointer"` : ''}>
        <td style="white-space:nowrap"><span class="tag ${r.status === 'failed' || r.status === 'blocked' || r.status === 'dispute'
          ? 'w' : (r.status === 'written' || r.status === 'ok' || r.status === 'pass' ? 'ok' : '')}"
          >${esc(STR_LIVE_NAME[r.status] || r.status)}${r.dry_run ? '（演练）' : ''}</span></td>
        <td style="font-size:12px"><span data-no-i18n>${esc(clip(r.original, 90))}</span></td>
        <td style="font-size:12px">${r.translation
          ? `<span data-no-i18n>${esc(clip(r.translation, 90))}</span>`
          : `<span class="dim">${esc(clip(r.reason || '—', 60))}</span>`}${
          r.translation && r.reason ? ` <span class="dim">（${esc(clip(r.reason, 40))}）</span>` : ''}</td>
      </tr>`;
      }).join('')}</tbody>
    </table>
  </div>`;
}

/* 收到逐条事件：只换面板内容，不整页重绘（否则滚动位置、展开状态全丢） */
function pushItems(jobId, items, ts) {
  if (!Array.isArray(items)) return;
  // 换任务了就把上一轮清掉：否则上个任务遗留的 running 会永远占着展示位，
  // 右上角的 job id 却已经是新的，数字和 id 对不上。
  if (jobId && jobId !== state.liveJob) {
    state.live.clear();
    state.liveJob = jobId;
  }
  const strRows = [];
  items.forEach((it) => {
    if (!it || it.id == null) return;
    const isStr = !it.kind && Number.isFinite(Number(it.id));
    const key = isStr ? Number(it.id) : String(it.id);
    const prev = state.live.get(key) || {};
    state.live.set(key, { ...prev, ...it, id: key, _isStr: isStr, ts: ts || Date.now() / 1000 });
    if (isStr) strRows.push(it);
  });
  // 面板只显示最近一段，超出的老条目清掉，避免长任务把内存与渲染拖垮
  if (state.live.size > 400) {
    const ordered = [...state.live.entries()].sort((a, b) => (a[1].ts || 0) - (b[1].ts || 0));
    ordered.slice(0, state.live.size - 400).forEach(([k]) => state.live.delete(k));
  }
  if (strRows.length) applyLiveItems(strRows);   // 词条列表/文件视图就地刷新
  schedulePaintLive();
}

/* 大批次翻译会短时间涌出上百帧 item 事件，节流到 ~150ms 合并重绘，避免主线程卡死拖慢日志刷新 */
function schedulePaintLive() {
  if (state._livePaintTimer) return;
  state._livePaintTimer = setTimeout(() => {
    state._livePaintTimer = null;
    paintLive();
  }, 150);
}

/* 把 AI 的产出/判定就地写回已渲染的词条行（不重绘整页）。
 *
 * 为什么必须就地补：翻译/校对是几百秒的长任务，等它跑完再重绘，用户在整个过程里
 * 看不到任何变化；而整页重绘会丢掉滚动位置、展开状态，还打断正在输入的文本框。
 */
function applyLiveItems(items) {
  if (!Array.isArray(items)) return;
  items.forEach((it) => {
    const id = Number(it && it.id);
    if (!Number.isFinite(id)) return;
    // 本地数据也要跟着变，否则翻页/重绘后这些结果又"消失"了
    patchLocalItem(id, it);

    const rows = document.querySelectorAll(`[data-sid="${id}"]`);
    rows.forEach((row) => {
      // 演练模式：模型产出了，但平台没变 —— 只显示状态，绝不改列表里的译文与阶段
      if (it.dry_run) {
        const chipDry = row.querySelector('.st-live');
        if (chipDry) {
          chipDry.textContent = (STR_LIVE_NAME[it.status] || it.status || '') + '（演练）';
          chipDry.className = 'tag st-live';
          if (it.translation) chipDry.title = '预览：' + it.translation;
        }
        return;
      }
      const box = row.querySelector('[data-edit]');
      // 用户正在改这一格时绝不覆盖他的输入
      if (box && document.activeElement !== box && typeof it.translation === 'string'
          && it.translation) {
        box.value = it.translation;
        box.dataset.dirty = '';
      }
      // **只动译文格**：querySelector('.st-tr-text') 取到的是第一个（原文），
      // 实测会把产出写进原文列、把原文冲掉。
      // **只动译文格**，而且只有"已落库/已产出可用译文"的状态才写：
      // 被拦与被失败的条目也带着模型原文，写进去会让它们看起来像已处理。
      const cell = row.querySelector('.st-trans');
      if (cell && LIVE_STATUS_HAS_TEXT.has(it.status)
          && typeof it.translation === 'string' && it.translation) {
        cell.textContent = it.translation;
      }
      const stage = it.stage != null ? Number(it.stage) : LIVE_STATUS_STAGE[it.status];
      const badge = row.querySelector('.st-stage');
      if (badge && stage != null && !Number.isNaN(stage)) {
        badge.outerHTML = `<span class="st-stage">${stageTag(stage)}</span>`;
      }
      const chip = row.querySelector('.st-live');
      if (chip) {
        chip.textContent = STR_LIVE_NAME[it.status] || it.status || '';
        chip.className = 'tag st-live ' + (it.status === 'dispute' || it.status === 'failed'
          || it.status === 'blocked' ? 'w' : 'ok');
        if (it.reason) chip.title = it.reason;
      }
    });
  });
}

/* 同步到本地列表（词条页 / 文件页各有一份） */
function patchLocalItem(id, it) {
  if (it.dry_run) return;        // 演练的预览不进本地数据
  const stage = it.stage != null ? Number(it.stage) : LIVE_STATUS_STAGE[it.status];
  [state.str.items, state.fileView.items].forEach((arr) => {
    const row = (arr || []).find((r) => r.id === id);
    if (!row) return;
    if (typeof it.translation === 'string' && it.translation && LIVE_STATUS_HAS_TEXT.has(it.status)) {
      row.translation = it.translation;
    }
    if (stage != null && !Number.isNaN(stage)) row.stage = stage;
  });
}

/* 任务进入终态后，仍挂在"处理中"的条目要给个说法（否则永远在飞） */
function settleLive(status) {
  let changed = false;
  state.live.forEach((v, k) => {
    if (v.status !== 'running') return;
    state.live.set(k, {
      ...v, status: 'ended',
      reason: v.reason || `任务已结束（${status}），这一条没有收到结果`,
    });
    changed = true;
  });
  if (changed) paintLive();
}

function paintLive() {
  const host = $('#liveHost');
  if (!host) return;
  host.innerHTML = livePanel();       // 没有数据时就是空，锚点仍在，首条事件不会丢
  bindLiveAndRows(host);
}

async function renderStrings(main) {
  const ep = renderEpoch;
  const s = state.str;
  // 判据用「这批数据是哪个查询条件拉回来的」，不能用 items.length===0。
  // 后者在"查无结果 / 请求失败"时会反复触发拉取（render 里又 render），变成自激循环。
  // 任务下钻模式：数据已经在 items 里（来自 /api/jobs/{id}/strings），不再按页取
  if (!s.jobId && s.loadedKey !== strQueryKey() && !s.loading) {
    await loadStrings();
    if (ep !== renderEpoch) return;
  }
  const files = state.files || [];
  // 如果当前已是跨页搜索结果（s.serverQ === s.q.trim()），后端已按原文/译文/key/上下文过滤，不再二次过滤以免误杀 key/上下文命中
  const localQ = s.serverQ && s.serverQ.toLowerCase() === s.q.trim().toLowerCase() ? '' : s.q.trim().toLowerCase();
  const shown = localQ
    ? s.items.filter((r) => (r.original + '\u0000' + r.translation).toLowerCase().includes(localQ))
    : s.items;
  const readError = !s.jobId && !s.loading && s.err;
  const missing = !s.jobId && !s.loading && s.localOnly && s.missing;
  const searchNote = readError ? '' : s.localOnly
    ? (s.searchMode === 'local_scan'
        ? `仅本机翻译 · 已扫 ${s.scanned} 条${s.truncated ? '（已达扫描上限，选定文件可精确筛选）' : ''}，命中 ${s.total} 条`
        : s.serverQ
          ? `仅本机翻译 · 检索「${s.serverQ}」命中 ${s.total} 条`
          : `仅本机翻译上传（共 ${s.localTotal || s.total} 条，按最近上传倒序）`)
    : s.serverQ
      ? (s.searchMode === 'file'
          ? `整文件检索「${s.serverQ}」：扫描 ${s.scanned} 条，命中 ${s.total} 条`
          : `跨页扫描「${s.serverQ}」：已扫 ${s.scanned} 条${s.truncated ? '（已达扫描上限，选定文件可整文件检索）' : ''}，命中 ${s.total} 条`)
      : '';

  main.innerHTML = `
    ${pageHead('词条',
      readError ? '词条读取失败，请刷新重试' : `${s.total} 条 · 第 ${s.page} / ${s.pages || 1} 页 · 点任意行查看原文、上下文与处理记录`,
      '<button class="btn" id="stRefresh">刷新</button>')}
    <div id="liveHost">${livePanel()}</div>
    ${s.jobId ? `<div class="card" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
      <b>任务 <span class="mono">${esc(s.jobId)}</span> 的 ${s.total} 条</b>
      <span class="dim" style="font-size:11.5px">这些是该任务写入/判定过的词条，可就地改、可批量操作</span>
      <div class="spacer"></div>
      <button class="btn sm" id="stExitJob">返回全部词条</button>
    </div>` : ''}
    <div id="batchHost">${batchBarHtml()}</div>
    <div class="card"${s.jobId ? ' style="display:none"' : ''}>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <select class="field" id="stStage" style="width:132px">
          ${['0', '1', '2', '3', '5', '9', ''].map((v) => `<option value="${v}"${
            s.stage === v ? ' selected' : ''}>${v === '' ? '全部阶段' : STR_STAGE_NAME[v]}</option>`).join('')}
        </select>
        <select class="field" id="stFile" style="width:280px">
          <option value="">全部文件</option>
          ${files.map((f) => `<option value="${f.id}"${
            String(s.file) === String(f.id) ? ' selected' : ''}>${esc(f.name)}（待翻 ${f.pending}）</option>`).join('')}
        </select>
        <select class="field" id="stSize" style="width:104px">
          ${[25, 50, 100, 200].map((n) => `<option value="${n}"${
            s.size === n ? ' selected' : ''}>${n} 条/页</option>`).join('')}
        </select>
        <label class="row" style="gap:5px;cursor:pointer;font-size:12px;user-select:none" title="仅显示通过本机翻译/拦截复核上传到平台的词条（基于本地账本）">
          <input type="checkbox" id="stLocalOnly"${s.localOnly ? ' checked' : ''}> <span>仅本机翻译</span>
        </label>
        ${s.localOnly ? `<select class="field" id="stLocalHours" style="width:104px">
          ${[['', '全部时间'], ['24', '近 24 小时'], ['72', '近 72 小时'], ['168', '近 7 天'], ['720', '近 30 天']].map(([v, label]) => `<option value="${v}"${
            String(s.localHours || '') === v ? ' selected' : ''}>${label}</option>`).join('')}
        </select>` : ''}
        <input class="field" id="stQ" placeholder="过滤本页，回车跨页扫描" style="width:200px"
          value="${esc(s.q)}">
        <button class="btn sm" id="stSearchBtn" title="后端扫描原文/译文/Key/上下文（选定文件时整文件检索，全项目最多扫 5000 条）">跨页搜索</button>
        ${s.serverQ ? '<button class="btn sm" id="stClearSearch">清除</button>' : ''}
        <span class="dim" id="stFilterInfo" style="font-size:11.5px">${esc(searchNote)}</span>
        ${missing ? `<span class="tag w" role="status">平台未返回 ${missing} 条账本记录对应的词条，结果可能不完整</span>` : ''}
        <div class="spacer"></div>
        <button class="btn" id="stPrev"${s.page <= 1 ? ' disabled' : ''}>上一页</button>
        <button class="btn" id="stNext"${s.page >= (s.pages || 1) ? ' disabled' : ''}>下一页</button>
      </div>
    </div>
    ${state.detail ? strDetailHtml(state.detail) : ''}
    <div class="card tight" id="stTable">
      ${shown.length ? `<table>
        <thead><tr><th style="width:30px"><input type="checkbox" id="stPickAll"></th>
          <th style="width:40%">原文</th><th style="width:38%">译文</th>
          <th style="width:96px">阶段</th><th>文件</th></tr></thead>
        <tbody>${shown.map((r) => `<tr data-sid="${esc(r.id)}"
          data-q="${esc((r.original + '\u0000' + r.translation).toLowerCase())}"
          style="cursor:pointer${String(state.detailId) === String(r.id) ? ';background:var(--panel-2)' : ''}">
          <td><input type="checkbox" data-pick="${esc(r.id)}"${
            state.batch.has(Number(r.id)) ? ' checked' : ''}></td>
          <td style="font-size:12px"><span class="st-orig" data-no-i18n>${
            esc(clip(r.original, 200))}</span></td>
          <td style="font-size:12px">${r.translation
            ? `<span class="st-trans" data-no-i18n>${esc(clip(r.translation, 200))}</span>`
            : '<span class="dim st-trans">（空）</span>'}</td>
          <td style="white-space:nowrap"><span class="st-stage">${stageTag(r.stage)}</span>${r.local_uploaded_at ? ` <span class="tag" title="本机翻译上传于 ${esc(fmtTime(r.local_uploaded_at))}">本机</span>` : ''}</td>
          <td class="mono dim" style="font-size:11px" data-no-i18n>${esc(strFileTail(r.file_name))}</td>
        </tr>`).join('')}</tbody>
      </table>`
      : `<div class="empty">${
          s.loading ? '读取中…'
          : readError ? esc(readError)
          : missing ? '已读取的词条中没有匹配项'
          : (s.serverQ ? '扫描范围内没有匹配的词条（可换关键词或指定具体文件后重搜）'
             : (localQ ? '本页没有匹配条目，点「跨页搜索」或按回车扫描更多页'
                  : '这个条件下没有词条。换阶段或文件再看'))}</div>`}
    </div>`;

  const exitJob = $('#stExitJob');
  if (exitJob) {
    exitJob.onclick = () => {
      Object.assign(state.str, {
        jobId: '', items: [], loadedKey: '', page: 1, q: '', serverQ: '',
        localOnly: false, localHours: '', localTotal: 0, missing: 0, err: '',
        scanned: 0, truncated: false, searchMode: '', stage: '',
      });
      closeDetail();
      render();
      loadStrings();
    };
  }
  $('#stRefresh').onclick = async () => {
    closeDetail();
    s.loadedKey = '';          // 强制重拉（否则 key 没变就不会再请求）
    await loadStrings();
  };
  const reload = (patch) => {
    Object.assign(s, patch);
    closeDetail();
    state.batch.clear();     // 换页/换筛选就清空选择：别让批量操作打到看不见的条目上
    return loadStrings();
  };
  $('#stStage').onchange = (e) => reload({ stage: e.target.value, page: 1 });
  $('#stFile').onchange = (e) => reload({ file: e.target.value, page: 1 });
  $('#stSize').onchange = (e) => reload({ size: Number(e.target.value) || 50, page: 1 });
  const localOnlyBox = $('#stLocalOnly');
  if (localOnlyBox) {
    localOnlyBox.onchange = () => {
      const on = !!localOnlyBox.checked;
      // 默认阶段是「未翻译(0)」，勾选「仅本机翻译」时自动切到「全部阶段」以免误显示 0 条
      const nextStage = on && s.stage === '0' ? '' : s.stage;
      reload({ localOnly: on, localHours: on ? s.localHours : '', stage: nextStage, page: 1 });
    };
  }
  const localHoursSel = $('#stLocalHours');
  if (localHoursSel) {
    localHoursSel.onchange = (e) => reload({ localHours: e.target.value, page: 1 });
  }
  // 过滤只动 DOM，不重绘整页：重绘会重建输入框 → 打一个字就失焦，根本没法连续输入
  const qBox = $('#stQ');
  if (qBox) {
    qBox.oninput = () => {
      s.q = qBox.value;
      filterStringsRows(s.q);
    };
    qBox.onkeydown = (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        reload({ q: qBox.value, serverQ: qBox.value.trim(), page: 1 });
      }
    };
    if (localQ) filterStringsRows(s.q);
  }
  const searchBtn = $('#stSearchBtn');
  if (searchBtn) {
    searchBtn.onclick = () => {
      const val = qBox ? qBox.value : s.q;
      reload({ q: val, serverQ: val.trim(), page: 1 });
    };
  }
  const clearSearch = $('#stClearSearch');
  if (clearSearch) {
    clearSearch.onclick = () => reload({ q: '', serverQ: '', scanned: 0, truncated: false, searchMode: '', page: 1 });
  }
  $('#stPrev').onclick = () => reload({ page: Math.max(1, s.page - 1) });
  $('#stNext').onclick = () => reload({ page: s.page + 1 });
  bindLiveAndRows(main);
  bindDetail(main);
  bindBatch(main);
}

/* 只筛 DOM，不重绘：重绘会重建输入框（打一个字就失焦）。
 * 范围限定在词条表内 —— 实时面板的行也带 data-sid，不能被一起隐藏。
 * 匹配只认原文/译文（data-q），不拼 tr.textContent：后者会把阶段标签与文件名
 * 也算进去，搜「已翻译」或「main」时结果完全不是用户要的。 */
function filterStringsRows(q) {
  const box = $('#stTable');
  if (!box) return;
  const k = String(q || '').trim().toLowerCase();
  let n = 0;
  box.querySelectorAll('tbody tr').forEach((tr) => {
    const hit = !k || String(tr.dataset.q || '').includes(k);
    tr.style.display = hit ? '' : 'none';
    if (hit) n++;
  });
  const info = $('#stFilterInfo');
  if (info) info.textContent = k ? `本页匹配 ${n} 条` : '';
}

/* ---------- 批量操作 ----------
 *
 * 校对打回、术语统一、误译清理都是成片的活儿，逐条点会把一下午的活干成三天；
 * 平台侧本来就是批量接口。选择集放在 `state.batch`（两页共用一套按钮实现），
 * 换页/换筛选就清空 —— 免得"以为选的是这一页，实际操作了上一页的条目"。
 */
function batchBarHtml() {
  const n = state.batch.size;
  if (!n) return '';
  const stageBtns = [[1, '已翻译'], [2, '有疑问'], [3, '已检查'], [5, '已审核'], [0, '未翻译']]
    .map(([v, label]) => `<button class="btn sm" data-bstage="${v}">标为${label}</button>`).join('');
  return `<div class="card" id="batchBar"
      style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
    <b>已选 ${n} 条</b>
    <span class="dim" style="font-size:11.5px">批量操作会直接改平台数据</span>
    <div class="spacer"></div>
    ${stageBtns}
    <button class="btn sm" data-bclear="1">清空译文</button>
    <button class="btn sm primary" data-bretrans="1">重译选中</button>
    <button class="btn sm" data-binv="1">${t('反选本页')}</button>
    <button class="btn sm" data-bnone="1">取消选择</button>
  </div>`;
}

function paintBatchBar() {
  const host = $('#batchHost');
  if (!host) return;
  host.innerHTML = batchBarHtml();
  bindBatchActions();
  syncPickAllState(document);
}

function syncPickAllState(root) {
  const scope = root || document;
  const all = scope.querySelector('#stPickAll') || scope.querySelector('#fpPickAll');
  if (!all) return;
  const boxes = [...scope.querySelectorAll('[data-pick]')]
    .filter((box) => box.offsetParent !== null);
  if (!boxes.length) {
    all.checked = false;
    all.indeterminate = false;
    return;
  }
  const checkedN = boxes.filter((b) => b.checked).length;
  all.checked = checkedN === boxes.length;
  all.indeterminate = checkedN > 0 && checkedN < boxes.length;
}

function bindBatchActions() {
  const host = $('#batchHost');
  if (!host) return;
  host.querySelectorAll('[data-bstage]').forEach((b) => {
    b.onclick = () => batchApply('stage', Number(b.dataset.bstage));
  });
  const clr = host.querySelector('[data-bclear]');
  if (clr) clr.onclick = () => batchApply('clear');
  const rt = host.querySelector('[data-bretrans]');
  if (rt) rt.onclick = batchRetranslate;
  const inv = host.querySelector('[data-binv]');
  if (inv) {
    inv.onclick = () => {
      const boxes = [...document.querySelectorAll('[data-pick]')]
        .filter((box) => box.offsetParent !== null);
      boxes.forEach((box) => {
        const id = Number(box.dataset.pick);
        box.checked = !box.checked;
        if (box.checked) state.batch.add(id);
        else state.batch.delete(id);
      });
      paintBatchBar();
    };
  }
  const none = host.querySelector('[data-bnone]');
  if (none) {
    none.onclick = () => {
      state.batch.clear();
      render();
    };
  }
}

function bindBatch(root) {
  if (!root) return;
  let lastIdx = -1;
  const allBoxes = [...root.querySelectorAll('[data-pick]')];
  allBoxes.forEach((box, idx) => {
    // 勾选不能顺带把详情卡打开：这一格在可点击的行里；支持 Shift+点击连选
    box.onclick = (ev) => {
      ev.stopPropagation();
      if (ev.shiftKey && lastIdx >= 0 && lastIdx !== idx) {
        const lo = Math.min(lastIdx, idx);
        const hi = Math.max(lastIdx, idx);
        const want = box.checked;
        for (let i = lo; i <= hi; i++) {
          const b = allBoxes[i];
          if (b.offsetParent === null) continue;
          b.checked = want;
          const sid = Number(b.dataset.pick);
          if (want) state.batch.add(sid);
          else state.batch.delete(sid);
        }
        paintBatchBar();
      }
      lastIdx = idx;
    };
    box.onchange = () => {
      const id = Number(box.dataset.pick);
      if (box.checked) state.batch.add(id);
      else state.batch.delete(id);
      paintBatchBar();
    };
  });
  const all = root.querySelector('#stPickAll') || root.querySelector('#fpPickAll');
  if (all) {
    all.onclick = (ev) => ev.stopPropagation();
    all.onchange = () => {
      // 本地过滤隐藏的行不参与全选：否则"过滤后点全选"会批量改到看不见的条目
      const boxes = [...root.querySelectorAll('[data-pick]')]
        .filter((box) => box.offsetParent !== null);
      boxes.forEach((box) => {
        const id = Number(box.dataset.pick);
        box.checked = all.checked;
        if (all.checked) state.batch.add(id);
        else state.batch.delete(id);
      });
      paintBatchBar();
    };
  }
  syncPickAllState(root);
  bindBatchActions();
}

async function batchApply(action, stage) {
  const ids = [...state.batch];
  if (!ids.length) return;
  const what = action === 'clear'
    ? '清空译文并退回「未翻译」'
    : `标为「${STR_STAGE_NAME[stage] || stage}」`;
  if (!(await askConfirm(`要对选中的 ${ids.length} 条${what}？这会修改平台上的数据。`))) return;
  try {
    const res = await api('POST', '/api/strings/batch', { ids, action, stage });
    if (res.dry_run) {
      toast(`演练模式：未写平台（待提交 ${res.count} 条）`);
      return;
    }
    toast(`已提交 ${res.count} 条，平台确认 ${res.confirmed} 条`);
    state.batch.clear();
    if (state.view === 'files') await loadFileStrings();
    else await loadStrings();
  } catch (e) {
    toast(e.message, true);
  }
}

async function batchRetranslate() {
  const ids = [...state.batch];
  if (!ids.length) return;
  const ok = await askConfirm(
    `把选中的 ${ids.length} 条交给模型重翻？`
    + '这些条目**已有的译文会被覆盖**（点名重翻不走"保护人工译文"）。'
  );
  if (!ok) return;
  try {
    const { job } = await api('POST', '/api/jobs',
      { tool: 'translate', args: { ids, limit: ids.length } });
    toast(`已提交重翻任务 ${job.id}（结果会实时刷到列表里）`);
    state.batch.clear();
    render();
  } catch (e) {
    toast(e.message, true);
  }
}

/* 行点击 / 实时面板行点击统一走这里：data-sid → 打开详情 */
function bindLiveAndRows(root) {
  if (!root) return;
  root.querySelectorAll('[data-sid]').forEach((el) => {
    el.onclick = () => openString(Number(el.dataset.sid));
  });
}

function strDetailHtml(d) {
  const it = d.item || {};
  // history 缺失时不能直接 .length：函数抛错会让整页停在上一帧
  const hist = Array.isArray(d.history) ? d.history : [];
  const local = Array.isArray(d.local_history) ? d.local_history : [];
  const stageBtns = [['标记已翻译', 1], ['标记有疑问', 2], ['标记已检查', 3], ['标记已审核', 5]]
    .map(([label, v]) => `<button class="btn sm" data-stage="${v}">${label}</button>`).join('');
  return `<div class="card" id="stDetail">
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
      <b class="mono">#${esc(it.id)}</b>${stageTag(it.stage)}
      <span class="mono dim" style="font-size:11.5px" data-no-i18n>${esc(it.file_name)}</span>
      <div class="spacer"></div>
      <button class="btn sm" id="stClose">关闭</button>
    </div>
    <div class="muted" style="margin-top:10px;font-size:11.5px">原文</div>
    <div style="white-space:pre-wrap;font-size:13px;line-height:1.55"
      ><span data-no-i18n>${esc(it.original)}</span></div>
    ${it.context ? `<div class="muted" style="margin-top:10px;font-size:11.5px">上下文</div>
      <pre class="result" style="max-height:120px;overflow:auto" data-no-i18n>${esc(it.context)}</pre>` : ''}
    <div class="muted" style="margin-top:10px;font-size:11.5px">译文（改完点保存，直接写回平台）</div>
    <textarea class="field" id="stTr" data-no-i18n
      style="min-height:88px;margin-top:4px;font-size:13px">${esc(it.translation)}</textarea>
    <div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap">
      <button class="btn primary" id="stSave">保存译文</button>
      ${stageBtns}
      <div class="spacer"></div>
      <span class="dim" style="font-size:11px">演练模式开启时只回显、不落平台</span>
    </div>
    <div class="muted" style="margin-top:12px;font-size:11.5px">
      本机处理记录（${local.length} 条）—— 我们的流水线对这条做过什么</div>
    ${local.length ? `<table>
      <thead><tr><th style="width:130px">时间</th><th style="width:90px">环节</th>
        <th style="width:90px">动作</th><th>备注</th></tr></thead>
      <tbody>${local.map((h) => `<tr>
        <td class="dim" style="font-size:11px">${fmtTime(h.ts)}</td>
        <td style="font-size:12px">${esc(h.pipeline || '—')}</td>
        <td style="font-size:12px">${esc(h.action || '—')}</td>
        <td class="dim" style="font-size:11.5px" data-no-i18n>${esc(h.detail || '')}</td>
      </tr>`).join('')}</tbody>
    </table>` : '<div class="empty">本机还没有处理过这条</div>'}
    <div class="muted" style="margin-top:12px;font-size:11.5px">
      平台人工改动记录（${hist.length} 条）</div>
    <div class="dim" style="font-size:11px;margin-top:2px">
      平台只记录网页端的人工操作；通过 API 批量写回（含本软件）不会出现在这个列表里。
    </div>
    ${hist.length ? `<table>
      <thead><tr><th style="width:120px">时间</th><th style="width:110px">操作人</th>
        <th>从</th><th>到</th></tr></thead>
      <tbody>${hist.map((h) => `<tr>
        <td class="dim" style="font-size:11px">${esc(String(h.at || '').replace('T', ' ').slice(0, 19))}</td>
        <td style="font-size:12px" data-no-i18n>${esc(h.user || '—')}</td>
        <td style="font-size:12px" data-no-i18n>${esc(clip(h.before, 80))}</td>
        <td style="font-size:12px" data-no-i18n>${esc(clip(h.after, 80))}</td>
      </tr>`).join('')}</tbody>
    </table>` : '<div class="empty">这条还没有改动记录</div>'}
  </div>`;
}

function bindDetail(main) {
  const close = $('#stClose');
  if (close) {
    close.onclick = closeDetail;
  }
  const save = $('#stSave');
  if (save) save.onclick = () => saveTranslation(main);
  main.querySelectorAll('[data-stage]').forEach((b) => {
    b.onclick = () => saveTranslation(main, Number(b.dataset.stage));
  });
}

/* 当前查询条件的指纹：用于判断"手上这批数据是不是这个条件下的" */
function strQueryKey() {
  const s = state.str;
  return `${s.page}|${s.size}|${s.stage}|${s.file}|${s.serverQ || ''}|${s.localOnly ? '1' : '0'}|${s.localHours || ''}`;
}

async function loadStrings() {
  const s = state.str;
  if (state._strAbort) {
    try { state._strAbort.abort(); } catch { /* 静默 */ }
  }
  const ac = typeof AbortController === 'function' ? new AbortController() : null;
  state._strAbort = ac;
  const key = strQueryKey();
  s.loading = true;
  const infoEl = state.view === 'strings' ? $('#stFilterInfo') : null;
  if (infoEl) infoEl.textContent = t('读取中…');
  let aborted = false;
  try {
    const params = new URLSearchParams({ page: String(s.page), page_size: String(s.size) });
    if (s.stage !== '') params.set('stage', s.stage);
    if (s.file) params.set('file', String(s.file));
    if (s.serverQ) params.set('q', s.serverQ);
    if (s.localOnly) {
      params.set('local_only', 'true');
      if (s.localHours) params.set('local_hours', String(s.localHours));
    }
    const d = await api('GET', '/api/strings?' + params.toString(), undefined, ac ? { signal: ac.signal } : undefined);
    s.items = d.items || [];
    s.total = d.total || 0;
    s.pages = d.pages || 0;
    s.page = d.page || s.page;
    s.localTotal = Number(d.local_total || 0);
    s.missing = Number(d.missing || 0);
    s.err = '';
    s.scanned = Number(d.scanned || 0);
    s.truncated = !!d.truncated;
    s.searchMode = d.search_mode || '';
  } catch (e) {
    if (e && e.name === 'AbortError') { aborted = true; return; }
    // 失败也要记 loadedKey：否则 renderStrings 会认为"没加载过"而立刻再拉一次，
    // 401/断网时就是无限请求 + 无限弹窗
    s.items = [];
    s.total = 0;
    s.pages = 0;
    s.localTotal = 0;
    s.missing = 0;
    s.scanned = 0;
    s.truncated = false;
    s.searchMode = '';
    s.err = e.message;
    toast(e.message, true);
  } finally {
    if (state._strAbort === ac) state._strAbort = null;
    if (!aborted) {
      s.loading = false;
      s.loadedKey = key;
    }
  }
  if (state.view === 'strings') render();
}

/* 详情请求序号：连点两行时，慢响应后到不能把详情卡改成上一条 */
let detailSeq = 0;

function closeDetail() {
  state.detail = null;
  state.detailId = null;
}

/* 详情接口失败时降级用：从已加载的列表里找那条 */
function findLoaded(id) {
  return (
    [...(state.str.items || []), ...(state.fileView.items || [])].find((r) => r.id === id) || null
  );
}

/* 从任务下钻：把这个任务写入/判定过的词条装进「词条」视图。
 *
 * 数据来源是本机账本的 job 列（持久、可按任务反查）；老任务没有这一列时
 * 后端会用任务起止时间窗兜底。这样"报表说写了 192 条"就能变成"这 192 条在哪"。
 */
async function openJobStrings(jobId) {
  try {
    toast('正在读取这批词条…（每条约 0.15 秒，受平台速率限制）');
    const d = await api('GET', '/api/jobs/' + encodeURIComponent(jobId) + '/strings');
    const s = state.str;
    Object.assign(s, {
      jobId, items: d.items || [], total: d.count || 0, pages: 1, page: 1,
      loadedKey: 'job:' + jobId, q: '', stage: '', detail: null, loading: false,
    });
    closeDetail();
    state.batch.clear();
    switchView('strings');
    const src = d.source === 'ledger' ? '本机账本'
      : (d.source === 'time-window' ? '任务时间窗' : '任务内存');
    toast(`本批 ${d.count} 条（来源：${src}）${d.missing ? `，${d.missing} 条已不在平台上` : ''}`);
  } catch (e) {
    toast(e.message, true);
  }
}

/* 按时间窗下钻：老任务没有 job 列、进程重启后任务也没了，只能从账本按时间反查。 */
async function openLedgerStrings(hours = 24) {
  try {
    toast('正在读取这批词条…（每条约 0.15 秒，受平台速率限制）');
    const d = await api('GET', `/api/ledger/strings?hours=${hours}&pipeline=translate`);
    if (!d.count) {
      toast(`最近 ${hours} 小时没有本机写入记录`, true);
      return;
    }
    Object.assign(state.str, {
      jobId: 'ledger:' + hours + 'h', items: d.items || [], total: d.count,
      pages: 1, page: 1, loadedKey: 'ledger:' + hours, q: '', stage: '',
      detail: null, loading: false,
    });
    closeDetail();
    state.batch.clear();
    switchView('strings');
    toast(`最近 ${hours} 小时写入 ${d.count} 条${d.missing ? `，${d.missing} 条已不在平台上` : ''}`);
  } catch (e) {
    toast(e.message, true);
  }
}

async function openString(id) {
  const my = ++detailSeq;
  state.detailId = id;
  let d;
  try {
    d = await api('GET', '/api/strings/' + id);
  } catch (e) {
    // 详情拿不到不影响列表：把已加载的那条降级显示，同时明确提示
    d = { item: findLoaded(id) || { id }, history: [], local_history: [] };
    toast(e.message, true);
  }
  if (my !== detailSeq) return;     // 期间用户又点了别的行
  state.detail = d;
  render();
  const box = $('#stDetail');
  if (box) box.scrollIntoView({ block: 'nearest' });
}

/* 保存译文 / 改阶段：同一个 PUT 入口。成功后就地刷新该行（用平台回读的值） */
async function saveTranslation(main, stage) {
  const d = state.detail;
  if (!d || !d.item) return;
  const body = {};
  if (stage == null) {
    const el = $('#stTr');
    // 取不到输入框时**绝不能**提交空串：那等于把平台上的译文清空。
    if (!el) {
      toast('译文输入框已不在页面上，请重新点开这条再改', true);
      return;
    }
    body.translation = el.value;
  } else {
    body.stage = stage;
  }
  try {
    const res = await api('PUT', '/api/strings/' + d.item.id, body);
    if (res.dry_run) {
      toast('演练模式：没有写平台。将提交 ' + JSON.stringify(res.would_write));
      return;
    }
    // 用平台回读的结果覆盖本地，绝不把"我们提交的"当"平台已存的"
    const item = res.item || d.item;
    patchLocalItem(item.id, item);
    applyLiveItems([{ id: item.id, translation: item.translation, stage: item.stage,
                      status: 'written' }]);
    // "还在不在当前页"要按**当前视图**判断：词条页看 state.str，文件页看 state.fileView
    const list = state.view === 'files' ? state.fileView.items : state.str.items;
    if (!(list || []).some((r) => r.id === item.id)) {
      // 保存期间用户翻了页/改了筛选：别把一条不属于当前页的词条重新做成详情卡
      closeDetail();
      render();
      toast('已写入平台（该条已不在当前筛选结果里）');
      return;
    }
    toast('已写入平台');
    // 重新拉一次详情：平台改动记录里必须能看到这一次修改（否则"记录"是假的）
    await openString(item.id);
  } catch (e) {
    toast(e.message, true);
  }
}

/* ------------------------------------------------------------------ 工具 */
function renderTools(main) {
  const tools = state.tools || [];
  main.innerHTML = `
    ${pageHead('工具', '每个工具就是一条 pipeline。带「写」标记的会改平台数据——演练模式开启时只预览。')}
    <div class="toolgrid">
      ${tools.map((t) => `
        <div class="tool">
          <div class="t">${esc(L(t, 'label'))}
            ${t.writes ? '<span class="tag w">写</span>' : '<span class="tag">读</span>'}</div>
          <div class="d">${esc(L(t, 'description'))}</div>
          <div class="e">${esc(L(t, 'endpoint'))}</div>
          <div class="a"><button class="btn" data-run="${esc(t.name)}">运行</button></div>
        </div>`).join('')}
    </div>`;
  main.querySelectorAll('[data-run]').forEach((b) => {
    b.onclick = async () => {
      const name = b.dataset.run;
      b.disabled = true;
      try {
        const { job } = await api('POST', '/api/jobs', { tool: name, args: {} });
        toast(`已提交 ${name}`);
        await refreshJobs();
        state.openJobs.add(job.id);
        switchView('jobs');
      } catch (e) {
        toast(e.message, true);
      } finally {
        b.disabled = false;
      }
    };
  });
}

/* ------------------------------------------------------------------ 设置 */
/* ------------------------------------------------------------------ 设置 */
function segBtn(cur, val, label, kind) {
  const attr = kind === 'theme' ? 'data-theme-opt' : 'data-lang-opt';
  return `<button type="button" class="seg${cur === val ? ' on' : ''}" ${attr}="${val}">${esc(label)}</button>`;
}

function aboutRow(label, desc, val, href, linkText) {
  const right = href
    ? `<a class="btn sm" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(linkText || label)}</a>`
    : `<span class="mono dim">${esc(val || '')}</span>`;
  return `<div class="aboutrow">
    <div class="abouttext">
      <b>${esc(label)}</b>
      ${desc ? `<div class="muted" style="font-size:11.5px;margin-top:2px">${esc(desc)}</div>` : ''}
    </div>
    ${right}
  </div>`;
}

function renderPrefs(main) {
  const h = state.health || {};
  const ver = h.version || '—';
  const tp = themePref();
  const lang = typeof currentLang === 'function' ? currentLang() : 'zh';
  const repo = 'https://github.com/RandyLuaW/Paratranz-Agent';

  main.innerHTML = `
    ${pageHead('设置', '外观、语言与项目信息')}
    <div class="grid c2">
      <div class="card">
        <h3 style="margin-top:0">外观</h3>
        <div class="formrow">
          <label class="lbl">主题</label>
          <div class="segbar" id="prefsTheme">
            ${segBtn(tp, 'system', '跟随系统', 'theme')}
            ${segBtn(tp, 'dark', '深色', 'theme')}
            ${segBtn(tp, 'light', '浅色', 'theme')}
          </div>
          <div class="muted" style="font-size:11.5px;margin-top:6px">
            选择「跟随系统」时，切换操作系统的深色 / 浅色会立即生效。
          </div>
        </div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">语言</h3>
        <div class="formrow">
          <label class="lbl">界面语言</label>
          <div class="segbar" id="prefsLang">
            ${segBtn(lang, 'zh', '简体中文', 'lang')}
            ${segBtn(lang, 'en', 'English', 'lang')}
          </div>
          <div class="muted" style="font-size:11.5px;margin-top:6px">
            切换后页面会重载。项目内容、日志正文与模型返回保持原文，不做翻译。
          </div>
        </div>
      </div>
    </div>

    <div class="card" style="margin-top:12px">
      <h3 style="margin-top:0">关于</h3>
      <div class="aboutlist">
        ${aboutRow('版本', '当前运行的构建版本', 'v' + ver)}
        ${aboutRow('作者', '问题反馈与功能建议请走 issue', '', 'https://github.com/RandyLuaW', 'RandyLuaW')}
        ${aboutRow('更新日志', '各版本的改动说明', '', repo + '/releases', 'Releases')}
        ${aboutRow('源码仓库', '源码公开，可自由修改与免费分发，欢迎提交 issue 与 PR', '', repo, 'GitHub')}
        ${aboutRow('免费声明', '本软件完全免费；若通过付费渠道取得请立即退款并到官方仓库获取',
                   '', repo, '官方仓库')}
      </div>
    </div>`;

  const themeBox = $('#prefsTheme');
  if (themeBox) {
    themeBox.onclick = (e) => {
      const b = e.target.closest('[data-theme-opt]');
      if (!b) return;
      applyTheme(b.dataset.themeOpt, true);
      render();               // 重画选中态
    };
  }
  const langBox = $('#prefsLang');
  if (langBox) {
    langBox.onclick = (e) => {
      const b = e.target.closest('[data-lang-opt]');
      if (!b) return;
      setLang(b.dataset.langOpt);
    };
  }
}

function renderSettings(main) {
  const s = state.settings || {};
  main.innerHTML = `
    ${pageHead('项目', 'ParaTranz 连接与翻译/校对策略。模型配置见「模型」页，凭据只保存在本机。')}
    <div class="grid c2">
      <div class="card">
        <h3 style="margin-top:0">ParaTranz</h3>
        <div class="formrow"><label class="lbl">项目编号</label>
          <input class="field" id="s_project" value="${esc(s.project_id || '')}" placeholder="例如 6896"></div>
        <div class="formrow"><label class="lbl">API Token（只写不回显）</label>
          <input class="field" id="s_token" type="password" value="" placeholder="${esc(s.token || '未配置')}"
                 autocomplete="new-password">
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            🔒 仅保存在本机 <code>.ptz-state/settings.json</code>，日志中会脱敏，界面只显示尾号。
          </div></div>
        <div class="formrow"><label class="lbl">API 地址</label>
          <input class="field" id="s_base" value="${esc(s.base_url || '')}"></div>
        <div class="formrow"><label class="lbl">限流（次/分钟，平台硬限 480）</label>
          <input class="field" id="s_rate" type="number" value="${esc(s.rate_limit_per_min || 420)}"></div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">翻译</h3>
        <div class="formrow"><label class="lbl">目标风格（注入 prompt）</label>
          <textarea class="field" id="s_style" rows="3">${esc(s.style || '')}</textarea></div>
        <div class="formrow"><label class="lbl">单批词条数</label>
          <input class="field" id="s_batch" type="number" value="${esc(s.batch_size || 40)}"></div>
        <div class="formrow"><label class="lbl">单批原文字符上限</label>
          <input class="field" id="s_batch_chars" type="number" min="0" max="200000" value="${esc(s.batch_max_chars ?? 6000)}">
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            0 = 不限；长对话密集时按字符预算提前切批，防止单批过大触发长尾超时。
          </div></div>
        <div class="formrow"><label class="lbl">单批 TM 参考字符上限</label>
          <input class="field" id="s_tm_chars" type="number" min="0" max="50000" value="${esc(s.tm_max_chars ?? 3000)}">
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            0 = 不限；限制每批注入提示词的模糊翻译记忆总长度，优先保留高质已校对译文。
          </div></div>
        <div class="formrow"><label class="lbl">被拦译文处理方式</label>
          <select class="field" id="s_blocked_mode">
            <option value="queue" ${(s.blocked_mode || 'queue') !== 'dispute' ? 'selected' : ''}>仅存本地待复核队列（推荐，不碰平台）</option>
            <option value="dispute" ${s.blocked_mode === 'dispute' ? 'selected' : ''}>存本地队列并写入平台「有疑问」stage=2</option>
          </select>
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            仅存入本地「待复核」页由人工修正或放行；选「有疑问」会同步将非空草稿写入平台 stage=2，下轮翻译不再重复烧 token。
          </div></div>
        <div class="formrow"><label class="lbl">单次运行条数上限</label>
          <input class="field" id="s_limit" type="number" value="${esc(s.per_run_limit || 200)}"></div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">校对与任务</h3>
        <div class="formrow"><label class="lbl">通过后写入 stage</label>
          <select class="field" id="s_pass">
            <option value="3" ${s.review_pass_stage == 3 ? 'selected' : ''}>3 已检查</option>
            <option value="5" ${s.review_pass_stage == 5 ? 'selected' : ''}>5 已审核</option>
          </select></div>
        <div class="formrow"><label class="lbl">打回阈值</label>
          <select class="field" id="s_block">
            <option value="error" ${s.review_block_on === 'error' ? 'selected' : ''}>error（推荐）</option>
            <option value="warn" ${s.review_block_on === 'warn' ? 'selected' : ''}>warn（更严）</option>
            <option value="info" ${s.review_block_on === 'info' ? 'selected' : ''}>info（最严）</option>
          </select></div>
        <div class="formrow"><label class="lbl">单任务词条上限</label>
          <input class="field" id="s_maxstr" type="number" value="${esc(s.max_strings_per_task || 800)}"></div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">回写</h3>
        <div class="formrow"><label class="lbl">汉化版输出目录</label>
          <div class="row">
            <input class="field" id="s_wbout" style="flex:1" value="${esc(s.writeback_out_dir || '')}"
                   placeholder="留空 = 游戏目录旁的 &lt;游戏目录&gt;_cn">
            ${browseBtnHtml('#s_wbout', { title: '选择汉化版输出目录' })}
          </div>
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            这里只是默认值，单次回写可以在弹窗里改，不影响此项。
          </div></div>
        <div class="formrow"><label class="lbl">回写形式</label>
          <select class="field" id="s_wbmode">${wbModeOptions(s.writeback_mode)}</select>
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            整包镜像 = 未改动的文件原样复制，目标目录可直接替换游戏目录；仅改动文件 = 只放被改的文件。
          </div></div>
        <div class="formrow"><label class="lbl">译文门槛</label>
          <select class="field" id="s_wbstage">${wbStageOptions(s.writeback_min_stage)}</select></div>
        <div class="formrow"><label class="lbl">默认占位符校验模式</label>
          <select class="field" id="s_wbph">${wbPhModeOptions(s.writeback_placeholder_mode || WB_DEFAULT_PH_MODE)}</select>
          <div class="muted" style="font-size:11.5px;margin-top:4px">
            安全放行与「待复核」口径对齐：放行无害重复代词省略，仍严拦大小写错、多余占位符与控制标签丢失。
          </div></div>
      </div>
    </div>

    <div class="row" style="margin-top:16px">
      <button class="btn primary" id="saveSettings">保存</button>
      <button class="btn" id="testSettings">测试连接</button>
      <span class="muted" id="testResult" style="font-size:12.5px"></span>
    </div>`;

  $('#saveSettings').onclick = saveSettings;
  $('#testSettings').onclick = testSettings;
  wireBrowseButtons(main);
}

async function saveSettings() {
  const rawChars = ($('#s_batch_chars')?.value ?? '').trim();
  const parsedChars = rawChars === '' ? 6000 : Number(rawChars);
  const rawTmChars = ($('#s_tm_chars')?.value ?? '').trim();
  const parsedTmChars = rawTmChars === '' ? 3000 : Number(rawTmChars);
  const body = {
    project_id: Number($('#s_project').value) || 0,
    base_url: $('#s_base').value.trim(),
    rate_limit_per_min: Number($('#s_rate').value) || 420,
    style: $('#s_style').value,
    batch_size: Number($('#s_batch').value) || 40,
    batch_max_chars: Number.isFinite(parsedChars) ? Math.max(0, Math.trunc(parsedChars)) : 6000,
    tm_max_chars: Number.isFinite(parsedTmChars) ? Math.max(0, Math.trunc(parsedTmChars)) : 3000,
    blocked_mode: ($('#s_blocked_mode')?.value === 'dispute') ? 'dispute' : 'queue',
    per_run_limit: Number($('#s_limit').value) || 200,
    review_pass_stage: Number($('#s_pass').value),
    review_block_on: $('#s_block').value,
    max_strings_per_task: Number($('#s_maxstr').value) || 800,
    // 回写默认值：弹窗会拿这几项预填，单次回写仍可覆盖
    writeback_out_dir: $('#s_wbout').value.trim(),
    writeback_mode: $('#s_wbmode').value,
    writeback_min_stage: Number($('#s_wbstage').value) || 3,
    writeback_placeholder_mode: ($('#s_wbph') && $('#s_wbph').value) || WB_DEFAULT_PH_MODE,
  };
  const tok = $('#s_token').value.trim();
  if (tok) body.token = tok;

  try {
    const { settings } = await api('PUT', '/api/settings', body);
    state.settings = settings;
    toast('已保存');
    $('#s_token').value = '';
    const h = await api('GET', '/api/health');
    state.health = h;
    state.llmReady = !!h.llm;
    // 换了项目/Token 之后，词条页手上那批数据属于上一个项目 ——
    // 不清掉的话"词条"页会继续显示旧项目的条目（还点得开、还能改）
    resetStringsState();
    await refreshAll();
  } catch (e) {
    toast(e.message, true);
  }
}

/* 词条页的筛选/分页/详情全部回到初始状态（切项目、切语言等场景用） */
function resetStringsState() {
  Object.assign(state.str, {
    page: 1, items: [], total: 0, pages: 0, sel: null, detail: null,
    localOnly: false, localHours: '', localTotal: 0, missing: 0, err: '',
    loading: false, loadedKey: '', q: '', serverQ: '', scanned: 0, truncated: false, searchMode: '',
  });
  Object.assign(state.fileView, {
    page: 1, items: [], total: 0, pages: 0, loadedKey: '', q: '', loading: false,
  });
  if (state.blocked) {
    state.blocked.page = 1;
    state.blocked.kind = 'all';
    state.blocked.reviewCount = '';
    state.blocked.sel.clear();
  }
  closeDetail();
}

async function testSettings() {
  const out = $('#testResult');
  const btn = $('#testSettings');
  out.textContent = '测试中…';
  btn.disabled = true;
  // 测**界面上正在填的值**：以前这个请求不带参数，后端读的是已保存的配置，
  // 于是「改了编号没保存就点测试」测的是上一次的编号 —— 报错与眼前的输入对不上账。
  const body = {
    project_id: Number($('#s_project').value) || 0,
    base_url: $('#s_base').value.trim(),
    token: $('#s_token').value.trim(),
  };
  try {
    const r = await api('POST', '/api/settings/test', body);
    if (!r.ok) {
      const hint = (r.hints || []).map((h) => '· ' + esc(h)).join('<br>');
      out.innerHTML = `<span style="color:var(--err)">✗ ${esc(r.error || '连接失败')}</span>` +
        (r.url ? `<div class="muted" style="font-size:11.5px;margin-top:2px">请求：${esc(r.url)}</div>` : '') +
        (hint ? `<div style="color:var(--warn);margin-top:4px;line-height:1.5">${hint}</div>` : '');
      setConn(false, '连接失败');
      return;
    }
    const p = r.project;
    out.innerHTML = `<span style="color:var(--ok)">✓ ${esc(p.name)}</span>
      · ${esc(p.source)}→${esc(p.dest)} · ${p.members} 名成员`;
    if (r.warnings && r.warnings.length) {
      out.innerHTML += `<div style="color:var(--warn);margin-top:4px">${r.warnings.map(esc).join('<br>')}</div>`;
    }
    setConn(true, '已连接');
    // 只更新数据、不触发 render：重绘会把 #testResult 和用户未保存的表单一起清掉
    state.project = await api('GET', '/api/project');
    if (state.project && Array.isArray(state.project.dirs)) state.dirs = state.project.dirs;
    state.projectAt = state.project && state.project.snapshot_at
      ? state.project.snapshot_at * 1000 : Date.now();
  } catch (e) {
    out.innerHTML = `<span style="color:var(--err)">✗ ${esc(e.message)}</span>`;
    setConn(false, '连接失败');
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ 数据加载 */
/* 自动刷新前先看用户是不是正在某个表单里打字：整页重绘会把输入框重建，
   正在输入的 Agent 指令会凭空消失（宁可这次不刷，也不能吃用户的东西）。 */
function canAutoRefresh() {
  const el = document.activeElement;
  if (!el || !el.closest || !el.closest('#main')) return true;
  return !/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName);
}

let _projTimers = [];
/* 任务结束后分两次拉项目统计：平台 stats 有 6~8 秒延迟，
   立刻拉会拿到旧数字，用户就会觉得"写完了但待翻译没变"。 */
function scheduleProjectRefresh() {
  _projTimers.forEach(clearTimeout);
  _projTimers = [4000, 13000].map((ms) => setTimeout(() => {
    if (canAutoRefresh()) loadProject(state.view === 'overview');
  }, ms));
}

async function loadProject(rerender = false) {
  try {
    state.project = await api('GET', '/api/project');
    if (state.project && Array.isArray(state.project.dirs)) {
      state.dirs = state.project.dirs;
    }
    state.projectAt = state.project && state.project.snapshot_at
      ? state.project.snapshot_at * 1000 : Date.now();
    setConn(true, '已连接');
    // 项目名由 pageHead 渲染，顶栏只保留面包屑
    if (rerender || state.view === 'overview') render();
  } catch (e) {
    state.project = null;
    setConn(false, e.message.slice(0, 40));
    if (rerender || state.view === 'overview') render();
  }
}

async function refreshBlockedBadge() {
  try {
    const res = await api('GET', '/api/blocked?status=pending&limit=1&include_counts=false');
    const n = Number(res.pending_count || 0);
    state.blocked.pending_count = n;
    const badge = $('#badgeBlocked');
    if (badge) badge.textContent = n > 0 ? String(n) : '';
  } catch { /* 静默 */ }
}

async function renderBlocked(main) {
  const ep = renderEpoch;
  const bk = state.blocked;
  bk.loading = true;
  main.innerHTML = pageHead('待复核', '加载中…', '') + '<div class="card muted">正在读取待复核队列…</div>';
  let data;
  const page = Math.max(1, Number(bk.page) || 1);
  const size = Math.max(10, Number(bk.size) || 50);
  try {
    const qs = new URLSearchParams({
      status: bk.status || 'pending',
      q: bk.q || '',
      kind: bk.kind || 'all',
      limit: String(size),
      offset: String((page - 1) * size),
    });
    data = await api('GET', '/api/blocked?' + qs.toString());
  } catch (e) {
    bk.loading = false;
    if (ep !== renderEpoch) return;
    main.innerHTML = pageHead('待复核', '读取失败', '<button class="btn" id="bkReload">刷新</button>')
      + `<div class="card"><span style="color:var(--err)">${esc(e.message)}</span></div>`;
    $('#bkReload').onclick = () => renderBlocked(main);
    return;
  }
  bk.loading = false;
  if (ep !== renderEpoch) return;

  bk.items = data.items || [];
  bk.total = Number(data.total || 0);
  bk.pending_count = Number(data.pending_count || 0);
  bk.kind = data.kind || bk.kind || 'all';
  bk.kind_counts = data.kind_counts || {};
  const pages = Math.max(1, Math.ceil(bk.total / size));
  if (page > pages && bk.total > 0) {
    bk.page = pages;
    return renderBlocked(main);
  }
  const badge = $('#badgeBlocked');
  if (badge) badge.textContent = bk.pending_count > 0 ? String(bk.pending_count) : '';
  const visibleIds = new Set(bk.items.map((x) => x.id));
  bk.sel.forEach((id) => { if (!visibleIds.has(id)) bk.sel.delete(id); });
  const origTrMap = new Map(bk.items.map((x) => [x.id, String(x.translation || '')]));
  state._bkHasDirty = () => [...main.querySelectorAll('.bk-card')].some((card) => {
    const id = Number(card.dataset.bkid);
    const ta = card.querySelector('.bk-tr');
    return !!ta && ta.value !== (origTrMap.get(id) ?? '');
  });

  const statusTag = (st) => {
    if (st === 'approved') return '<span class="tag ok">已放行</span>';
    if (st === 'discarded') return '<span class="tag">已丢弃</span>';
    return '<span class="tag w">待复核</span>';
  };
  const reviewTag = (dec) => {
    if (dec === 'approve') return '<span class="tag ok">Agent 原样放行</span>';
    if (dec === 'fix') return '<span class="tag ok">Agent 已修正</span>';
    if (dec === 'manual') return '<span class="tag w">Agent 留待人工</span>';
    return '';
  };
  const reviewModel = data.review_model || '';
  const kc = bk.kind_counts || {};
  const guardNatN = Number(kc.guard_natural_omission || 0);
  const guardLinkN = Number(kc.guard_link_localized || 0);
  const linkAllN = Number(kc.link_localized || 0);
  const guardAllN = Number(kc.guard_blocked || 0);
  const pageNatIds = new Set(bk.items.filter((x) => x.is_guard_natural_omission).map((x) => x.id));
  const isFiltered = (bk.kind && bk.kind !== 'all') || !!(bk.q || '').trim();
  const canForceFiltered = isFiltered && bk.total > 0 && (bk.status === 'pending' || bk.status === 'all');
  const filterPending = isFiltered && bk.status === 'pending';
  const maxReview = filterPending ? bk.total : bk.pending_count;
  const parsedRC = parseInt(String(bk.reviewCount ?? '').trim(), 10);
  const reviewVal = maxReview <= 0
    ? ''
    : (Number.isFinite(parsedRC) && parsedRC >= 1 ? String(Math.min(parsedRC, maxReview)) : String(maxReview));

  main.innerHTML = `
    ${pageHead(
      '待复核',
      `共 ${bk.total} 条 · 待处理 ${bk.pending_count} 条 · 复核模型：`
      + (reviewModel ? `<span class="mono">${esc(reviewModel)}</span>` : '未配置'),
      `<button class="btn" id="bkRouteModel">配置复核模型</button>`
      + `<input type="number" class="field" id="bkReviewCount" min="1" max="${maxReview}" value="${esc(reviewVal)}" placeholder="全部" ${maxReview > 0 ? '' : 'disabled'} style="width:82px;height:30px;padding:4px 8px" title="本次送 Agent 复核的条数（1～${maxReview}，留空或点「全部」表示送审全部）">`
      + `<button class="btn sm" id="bkReviewMax" ${maxReview > 0 ? '' : 'disabled'} title="设为当前全部可复核条数">全部(${maxReview})</button>`
      + `<button class="btn primary" id="bkAgentAll" ${maxReview > 0 ? '' : 'disabled'}>${filterPending ? 'Agent 复核筛选' : 'Agent 复核待处理'}</button>`
      + '<button class="btn" id="bkReload">刷新</button>'
    )}
    <div class="card">
      <div class="row" style="flex-wrap:wrap;gap:8px;align-items:center">
        <select class="field" id="bkStatus" style="width:120px">
          <option value="pending" ${bk.status === 'pending' ? 'selected' : ''}>待复核</option>
          <option value="approved" ${bk.status === 'approved' ? 'selected' : ''}>已放行</option>
          <option value="discarded" ${bk.status === 'discarded' ? 'selected' : ''}>已丢弃</option>
          <option value="all" ${bk.status === 'all' ? 'selected' : ''}>全部</option>
        </select>
        <select class="field" id="bkKind" style="min-width:210px">
          <option value="all" ${bk.kind === 'all' ? 'selected' : ''}>全部拦截原因</option>
          <option value="guard_natural_omission" ${bk.kind === 'guard_natural_omission' ? 'selected' : ''}>护栏拦截：Agent 判定自然省略 (${guardNatN})</option>
          <option value="guard_link_localized" ${bk.kind === 'guard_link_localized' ? 'selected' : ''}>护栏拦截：link 链接本地化 (${guardLinkN})</option>
          <option value="link_localized" ${bk.kind === 'link_localized' ? 'selected' : ''}>link 链接本地化（含未复核） (${linkAllN})</option>
          <option value="guard_blocked" ${bk.kind === 'guard_blocked' ? 'selected' : ''}>安全护栏拦截（全部） (${guardAllN})</option>
        </select>
        <input class="field" id="bkQuery" style="flex:1;min-width:220px" value="${esc(bk.q || '')}"
               placeholder="搜索原文、译文、拦截原因、复核意见或词条 ID…">
        <button class="btn" id="bkSearch">筛选</button>
        ${guardNatN > 0 && bk.kind !== 'guard_natural_omission' ? `<button class="btn sm" id="bkQuickGuardNat" title="仅筛选 Agent 复核建议放行（标注自然省略/语法替代、零多余占位符）但被安全护栏拦截的条目">Agent 判定自然省略 (${guardNatN})</button>` : ''}
        ${guardLinkN > 0 && bk.kind !== 'guard_link_localized' ? `<button class="btn sm" id="bkQuickGuardLink" title="仅筛选被安全护栏拦截且仅涉及 link 链接显示文本本地化的条目">护栏 link 误拦 (${guardLinkN})</button>` : ''}
      </div>
      ${bk.items.length ? `
      <div class="row" style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border);flex-wrap:wrap;gap:6px;align-items:center">
        <label class="row" style="gap:6px;cursor:pointer;font-size:12.5px">
          <input type="checkbox" id="bkPickAll"> <span>全选当前</span>
        </label>
        <button class="btn sm" id="bkInv">反选</button>
        ${pageNatIds.size > 0 && bk.kind !== 'guard_natural_omission' ? `<button class="btn sm" id="bkPickNat" title="勾选当前页中 Agent 判定为自然省略但被护栏拦截的条目">勾选本页自然省略 (${pageNatIds.size})</button>` : ''}
        <span class="dim" id="bkSelCount" style="font-size:12px">已选 ${bk.sel.size} 条</span>
        <div class="spacer"></div>
        <button class="btn sm primary" id="bkAgentSel">Agent 复核选中</button>
        <button class="btn sm" id="bkBatchApprove">校验并放行写回</button>
        <button class="btn sm" id="bkBatchForce">强制放行写回</button>
        ${canForceFiltered ? `<button class="btn sm" id="bkBatchForceFiltered" style="border-color:var(--warn);color:var(--warn)">${bk.status === 'pending' ? `强制放行全部筛选 (${bk.total})` : '强制放行筛选待处理'}</button>` : ''}
        <button class="btn sm danger" id="bkBatchDiscard">批量丢弃</button>
      </div>` : ''}
    </div>

    <div id="bkList" style="display:flex;flex-direction:column;gap:10px;margin-top:10px">
      ${bk.items.length ? bk.items.map((it) => `
      <div class="card bk-card" data-bkid="${it.id}" style="padding:12px 14px">
        <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
          <input type="checkbox" class="bk-pick" value="${it.id}" ${bk.sel.has(it.id) ? 'checked' : ''}>
          <span class="mono"><b>#${it.string_id}</b></span>
          ${it.key_name ? `<span class="mono dim" style="font-size:11.5px">${esc(it.key_name)}</span>` : ''}
          ${statusTag(it.status)}
          <span class="tag ${it.qa_ok ? 'ok' : 'w'} bk-qa-tag">${it.qa_ok ? '已通过占位符和译名校验' : '仍未通过校验'}</span>
          ${it.is_link_false_positive ? '<span class="tag" title="仅 link 链接显示文本本地化，目标与其余占位符一致">link 文本本地化误拦</span>' : ''}
          ${it.is_guard_natural_omission ? '<span class="tag bk-nat-tag" title="Agent 复核建议放行（标注自然省略/语法替代、零多余占位符），因安全护栏拦下">Agent 判定自然省略</span>' : ''}
          ${reviewTag(it.review_decision)}
          <div class="spacer"></div>
          <span class="dim" style="font-size:11px">${fmtTime(it.updated_at)}</span>
        </div>
        <div class="bk-reason" style="font-size:12px;color:var(--warn);margin-bottom:8px;line-height:1.45">
          <b>拦截原因：</b><span class="bk-reason-text">${esc((it.qa_issues && it.qa_issues.length) ? it.qa_issues.join('；') : (it.reason || '—'))}</span>
        </div>
        ${it.review_note ? `
        <div class="bk-review-note" style="font-size:12px;color:var(--text-2,var(--muted));margin-bottom:8px;line-height:1.45;background:var(--bg);border-left:3px solid var(--accent);padding:6px 10px;border-radius:4px">
          <b>Agent 复核意见：</b><span>${esc(it.review_note)}</span>
        </div>` : ''}
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
          <div>
            <div class="dim" style="font-size:11.5px;margin-bottom:4px">原文</div>
            <div class="mono" data-no-i18n style="background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:8px;font-size:12px;white-space:pre-wrap;word-break:break-word;max-height:180px;overflow:auto">${esc(it.original)}</div>
          </div>
          <div>
            <div class="dim" style="font-size:11.5px;margin-bottom:4px">译文（可直接修改）</div>
            <textarea class="field bk-tr" rows="4" style="width:100%;font-size:12.5px;resize:vertical">${esc(it.translation)}</textarea>
          </div>
        </div>
        <div class="row" style="margin-top:8px;gap:6px;justify-content:flex-end;flex-wrap:wrap">
          <button class="btn sm bk-agent-one">Agent 复核</button>
          <button class="btn sm bk-save">保存修改</button>
          <button class="btn sm primary bk-approve">校验并写回</button>
          <button class="btn sm bk-force">强制放行</button>
          <button class="btn sm danger bk-discard">丢弃</button>
        </div>
      </div>`).join('') : '<div class="empty">暂无被拦译文</div>'}
    </div>
    ${pages > 1 ? `
    <div class="row" style="margin-top:12px;justify-content:center;gap:10px;align-items:center">
      <button class="btn sm" id="bkPrev" ${page <= 1 ? 'disabled' : ''}>上一页</button>
      <span class="dim" style="font-size:12px">${page} / ${pages}</span>
      <button class="btn sm" id="bkNext" ${page >= pages ? 'disabled' : ''}>下一页</button>
    </div>` : ''}`;

  if (typeof translateDom === 'function') translateDom(main);

  $('#bkReload').onclick = () => renderBlocked(main);
  $('#bkStatus').onchange = () => {
    bk.status = $('#bkStatus').value;
    bk.page = 1;
    bk.reviewCount = '';
    bk.sel.clear();
    renderBlocked(main);
  };
  $('#bkKind').onchange = () => {
    bk.kind = $('#bkKind').value;
    bk.page = 1;
    bk.reviewCount = '';
    bk.sel.clear();
    renderBlocked(main);
  };
  const quickGuardNat = $('#bkQuickGuardNat');
  if (quickGuardNat) {
    quickGuardNat.onclick = () => {
      bk.kind = 'guard_natural_omission';
      bk.page = 1;
      bk.reviewCount = '';
      bk.sel.clear();
      renderBlocked(main);
    };
  }
  const quickGuardLink = $('#bkQuickGuardLink');
  if (quickGuardLink) {
    quickGuardLink.onclick = () => {
      bk.kind = 'guard_link_localized';
      bk.page = 1;
      bk.reviewCount = '';
      bk.sel.clear();
      renderBlocked(main);
    };
  }
  const doSearch = () => {
    bk.q = $('#bkQuery').value.trim();
    bk.page = 1;
    bk.reviewCount = '';
    bk.sel.clear();
    renderBlocked(main);
  };
  $('#bkSearch').onclick = doSearch;
  $('#bkQuery').onkeydown = (e) => { if (e.key === 'Enter') doSearch(); };
  const prevBtn = $('#bkPrev');
  if (prevBtn) prevBtn.onclick = () => { bk.page = Math.max(1, page - 1); bk.sel.clear(); renderBlocked(main); };
  const nextBtn = $('#bkNext');
  if (nextBtn) nextBtn.onclick = () => { bk.page = Math.min(pages, page + 1); bk.sel.clear(); renderBlocked(main); };

  const syncSel = () => {
    const boxes = [...main.querySelectorAll('.bk-pick')];
    const all = $('#bkPickAll');
    const checkedN = boxes.filter((b) => b.checked).length;
    if (all) {
      all.checked = boxes.length > 0 && checkedN === boxes.length;
      all.indeterminate = checkedN > 0 && checkedN < boxes.length;
    }
    const cnt = $('#bkSelCount');
    if (cnt) cnt.textContent = `已选 ${bk.sel.size} 条`;
  };

  let lastIdx = -1;
  const boxes = [...main.querySelectorAll('.bk-pick')];
  boxes.forEach((box, idx) => {
    box.onclick = (ev) => {
      if (ev.shiftKey && lastIdx >= 0 && lastIdx !== idx) {
        const [a, b] = lastIdx < idx ? [lastIdx, idx] : [idx, lastIdx];
        for (let k = a; k <= b; k++) {
          boxes[k].checked = box.checked;
          const id = Number(boxes[k].value);
          if (box.checked) bk.sel.add(id);
          else bk.sel.delete(id);
        }
      } else {
        const id = Number(box.value);
        if (box.checked) bk.sel.add(id);
        else bk.sel.delete(id);
      }
      lastIdx = idx;
      syncSel();
    };
  });

  const pickAll = $('#bkPickAll');
  if (pickAll) {
    pickAll.onchange = () => {
      boxes.forEach((box) => {
        box.checked = pickAll.checked;
        const id = Number(box.value);
        if (pickAll.checked) bk.sel.add(id);
        else bk.sel.delete(id);
      });
      syncSel();
    };
  }
  const invBtn = $('#bkInv');
  if (invBtn) {
    invBtn.onclick = () => {
      boxes.forEach((box) => {
        box.checked = !box.checked;
        const id = Number(box.value);
        if (box.checked) bk.sel.add(id);
        else bk.sel.delete(id);
      });
      syncSel();
    };
  }
  const pickNatBtn = $('#bkPickNat');
  if (pickNatBtn) {
    pickNatBtn.onclick = () => {
      boxes.forEach((box) => {
        const id = Number(box.value);
        const hit = pageNatIds.has(id);
        box.checked = hit;
        if (hit) bk.sel.add(id);
        else bk.sel.delete(id);
      });
      syncSel();
    };
  }
  syncSel();

  const saveCardIfDirty = async (card) => {
    const id = Number(card.dataset.bkid);
    const ta = card.querySelector('.bk-tr');
    if (!ta) return null;
    const cur = ta.value;
    if (cur === (origTrMap.get(id) ?? '')) return null;
    const res = await api('PATCH', `/api/blocked/${id}`, { translation: cur });
    origTrMap.set(id, cur);
    if (res && res.item) {
      const qaTag = card.querySelector('.bk-qa-tag');
      if (qaTag) {
        qaTag.className = `tag ${res.item.qa_ok ? 'ok' : 'w'} bk-qa-tag`;
        qaTag.textContent = t(res.item.qa_ok ? '已通过占位符和译名校验' : '仍未通过校验');
      }
      const natTag = card.querySelector('.bk-nat-tag');
      if (natTag && !res.item.is_guard_natural_omission) {
        natTag.remove();
        pageNatIds.delete(id);
      }
      const rTxt = card.querySelector('.bk-reason-text');
      if (rTxt) {
        rTxt.textContent = (res.item.qa_issues && res.item.qa_issues.length)
          ? res.item.qa_issues.join('；')
          : t('已通过占位符和译名校验');
      }
    }
    return res && res.item;
  };

  const approveIds = async (ids, force, opts = {}) => {
    if (!ids.length) return toast('先勾选待复核条目', true);
    if (force && !opts.skipConfirm) {
      const ok = await askConfirm('确认强制放行并写入平台？将跳过译名和占位符校验，可能写入错名或影响游戏运行。');
      if (!ok) return;
    }
    const CHUNK = 200;
    let isDry = false;
    let totalWould = 0;
    let totalApproved = 0;
    let totalSkipped = 0;
    try {
      for (const id of ids) {
        const card = main.querySelector(`.bk-card[data-bkid="${id}"]`);
        if (card) await saveCardIfDirty(card);
      }
      for (let i = 0; i < ids.length; i += CHUNK) {
        const part = ids.slice(i, i + CHUNK);
        const res = await api('POST', '/api/blocked/approve', { ids: part, force: !!force });
        if (res.dry_run) {
          isDry = true;
          totalWould += Number(res.would_write || 0);
        } else {
          totalApproved += Number(res.approved || 0);
          totalSkipped += (res.skipped_qa || []).length + (res.skipped_empty || []).length;
          part.forEach((id) => bk.sel.delete(id));
        }
      }
      if (isDry) {
        toast(`演练模式：将写回 ${totalWould} 条（未修改平台）`);
      } else {
        toast(totalSkipped ? `已写回 ${totalApproved} 条，另有 ${totalSkipped} 条未通过校验被跳过` : `已写回平台 ${totalApproved} 条`);
        scheduleProjectRefresh();
        await renderBlocked(main);
      }
    } catch (e) {
      if (totalApproved > 0) {
        toast(`已写回 ${totalApproved} 条，后续批次失败：${e.message}`, true);
        scheduleProjectRefresh();
        await renderBlocked(main);
      } else {
        toast(e.message, true);
      }
    }
  };

  const forceApproveFiltered = async () => {
    const allIds = [];
    const seen = new Set();
    const PAGE_SIZE = 500;
    const MAX_PAGES = 40;
    let lastTotal = 0;
    try {
      for (let p = 0; p < MAX_PAGES; p++) {
        const qs = new URLSearchParams({
          status: 'pending',
          q: bk.q || '',
          kind: bk.kind || 'all',
          limit: String(PAGE_SIZE),
          offset: String(p * PAGE_SIZE),
          include_counts: 'false',
        });
        const res = await api('GET', '/api/blocked?' + qs.toString());
        lastTotal = Number(res.total || 0);
        const rows = res.items || [];
        for (const r of rows) {
          const id = Number(r.id);
          if (id > 0 && !seen.has(id)) {
            seen.add(id);
            allIds.push(id);
          }
        }
        if (rows.length < PAGE_SIZE || allIds.length >= lastTotal) break;
      }
    } catch (e) {
      return toast(e.message, true);
    }
    if (!allIds.length) return toast('当前筛选结果中没有待复核条目', true);
    const remaining = Math.max(0, lastTotal - allIds.length);
    const capNote = remaining > 0
      ? `（注意：已达单次 ${PAGE_SIZE * MAX_PAGES} 条拉取上限，仅处理前 ${allIds.length} 条，剩余 ${remaining} 条请再次执行）`
      : '';
    const isLinkKind = bk.kind === 'guard_link_localized' || bk.kind === 'link_localized';
    const isNatKind = bk.kind === 'guard_natural_omission';
    const msg = (isLinkKind
      ? `确认强制放行当前筛选命中的全部 ${allIds.length} 条待复核记录并写入平台？（已核验仅涉及 link 链接显示文本本地化，目标与其余占位符一致）`
      : isNatKind
        ? `确认强制放行当前筛选命中的全部 ${allIds.length} 条待复核记录并写入平台？（均为 Agent 复核建议放行、标注自然省略/语法替代且零多余占位符的条目；占位符差异仍可能影响游戏运行，建议先抽查）`
        : `确认强制放行当前筛选命中的全部 ${allIds.length} 条待复核记录并写入平台？将跳过译名和占位符校验，可能写入错名或影响游戏运行。`) + capNote;
    const ok = await askConfirm(msg);
    if (!ok) return;
    const btn = $('#bkBatchForceFiltered');
    if (btn) btn.disabled = true;
    try {
      await approveIds(allIds, true, { skipConfirm: true });
    } finally {
      if (btn && btn.isConnected) btn.disabled = false;
    }
  };

  const discardIds = async (ids) => {
    if (!ids.length) return toast('先勾选待复核条目', true);
    const ok = await askConfirm('确认丢弃选中的待复核记录？（不会改写平台数据）');
    if (!ok) return;
    try {
      const res = await api('POST', '/api/blocked/discard', { ids });
      toast(`已丢弃 ${res.discarded} 条`);
      ids.forEach((id) => bk.sel.delete(id));
      await renderBlocked(main);
    } catch (e) {
      toast(e.message, true);
    }
  };

  const runAgentReview = async (ids, opts = {}) => {
    try {
      let args;
      if (ids && ids.length) {
        args = { ids };
      } else {
        const lim = opts.limit != null ? Number(opts.limit) : Number(bk.pending_count || 0);
        args = { limit: lim };
        if (opts.kind && opts.kind !== 'all') args.kind = opts.kind;
        if (opts.q) args.q = opts.q;
      }
      const { job } = await api('POST', '/api/jobs', { tool: 'blocked_review', args });
      toast(`已提交 Agent 拦截复核任务 ${job.id}（可在「任务」页查看实时进度）`);
      refreshJobs();
    } catch (e) {
      toast(e.message, true);
    }
  };

  const rcInput = $('#bkReviewCount');
  if (rcInput) {
    rcInput.oninput = () => { bk.reviewCount = rcInput.value.trim(); };
  }
  const rcMaxBtn = $('#bkReviewMax');
  if (rcMaxBtn) {
    rcMaxBtn.onclick = () => {
      bk.reviewCount = maxReview > 0 ? String(maxReview) : '';
      if (rcInput) rcInput.value = bk.reviewCount;
    };
  }
  const routeBtn = $('#bkRouteModel');
  if (routeBtn) routeBtn.onclick = () => { state.modelTab = 'routing'; switchView('models'); };
  const agentAll = $('#bkAgentAll');
  if (agentAll) agentAll.onclick = async () => {
    if (maxReview <= 0) return toast('当前没有可复核的待处理词条', true);
    const raw = rcInput ? rcInput.value.trim() : '';
    let n = maxReview;
    if (raw) {
      n = parseInt(raw, 10);
      if (!Number.isFinite(n) || n < 1) return toast('请输入大于 0 的送复核数量', true);
      if (n > maxReview) {
        n = maxReview;
        if (rcInput) rcInput.value = String(n);
      }
      bk.reviewCount = String(n);
    } else {
      bk.reviewCount = '';
    }
    try {
      for (const card of main.querySelectorAll('.bk-card')) {
        await saveCardIfDirty(card);
      }
      await runAgentReview(null, {
        limit: n >= maxReview ? 0 : n,
        kind: filterPending ? bk.kind : 'all',
        q: filterPending ? bk.q : '',
      });
    } catch (e) { toast(e.message, true); }
  };
  const agentSel = $('#bkAgentSel');
  if (agentSel) agentSel.onclick = async () => {
    const ids = [...bk.sel];
    if (!ids.length) return toast('先勾选待复核条目', true);
    try {
      for (const id of ids) {
        const card = main.querySelector(`.bk-card[data-bkid="${id}"]`);
        if (card) await saveCardIfDirty(card);
      }
      await runAgentReview(ids);
    } catch (e) { toast(e.message, true); }
  };

  const bApp = $('#bkBatchApprove');
  if (bApp) bApp.onclick = () => approveIds([...bk.sel], false);
  const bForce = $('#bkBatchForce');
  if (bForce) bForce.onclick = () => approveIds([...bk.sel], true);
  const bForceFiltered = $('#bkBatchForceFiltered');
  if (bForceFiltered) bForceFiltered.onclick = forceApproveFiltered;
  const bDisc = $('#bkBatchDiscard');
  if (bDisc) bDisc.onclick = () => discardIds([...bk.sel]);

  main.querySelectorAll('.bk-card').forEach((card) => {
    const id = Number(card.dataset.bkid);
    card.querySelector('.bk-agent-one').onclick = async () => {
      try {
        await saveCardIfDirty(card);
        await runAgentReview([id]);
      } catch (e) { toast(e.message, true); }
    };
    card.querySelector('.bk-save').onclick = async () => {
      try {
        const item = await saveCardIfDirty(card);
        if (item) toast(item.qa_ok ? '已保存，校验通过' : '已保存（仍未通过校验）');
        else toast('译文未改动');
      } catch (e) { toast(e.message, true); }
    };
    card.querySelector('.bk-approve').onclick = () => approveIds([id], false);
    card.querySelector('.bk-force').onclick = () => approveIds([id], true);
    card.querySelector('.bk-discard').onclick = () => discardIds([id]);
  });
}

async function refreshAll() {
  await Promise.allSettled([loadProject(false), loadFiles(false), refreshJobs(false), refreshBlockedBadge()]);
  render();
}

/* ================================================================== 模型 */
const TASK_LABEL = {
  agent: 'Agent 意图解析', translate: '翻译', review: '校对',
  blocked_review: '拦截复核', glossary: '术语抽取', styleguide: '规范生成',
};
const CAP_LABEL = { text: '文本', image: '图像', audio: '音频', tool: '工具' };
const modelTestCache = {};   // "pid::mid" → {ok, latency_ms, error}

async function renderModels(main) {
  const ep = renderEpoch;
  let d;
  try {
    d = await api('GET', '/api/providers');
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = pageHead('模型', '读取失败') +
      `<div class="card"><span style="color:var(--err)">${esc(e.message)}</span></div>`;
    return;
  }
  const tab = state.modelTab || 'providers';
  if (!d.providers.some((p) => p.id === state.selProvider)) {
    state.selProvider = d.providers.length ? d.providers[0].id : '';
  }
  const sel = d.providers.find((p) => p.id === state.selProvider) || null;
  const totalModels = d.providers.reduce((n, p) => n + p.models.length, 0);
  const ready = d.providers.filter((p) => p.has_key).length;
  if (ep !== renderEpoch) return;

  main.innerHTML = `
    ${pageHead(
      '模型',
      `${d.providers.length} 个源 · ${totalModels} 个模型（${ready} 个源已配 Key）
       · 按任务分配以平衡质量与成本`,
      '<button class="btn primary" id="addProv">+ 新增源</button>'
    )}
    <div class="subtabs">
      <button data-mtab="providers" class="${tab === 'providers' ? 'on' : ''}">提供商源</button>
      <button data-mtab="routing" class="${tab === 'routing' ? 'on' : ''}">任务路由</button>
    </div>
    ${tab === 'providers' ? provView(d, sel) : routingView(d)}
  `;

  main.querySelectorAll('[data-mtab]').forEach((b) => {
    b.onclick = () => { state.modelTab = b.dataset.mtab; renderModels(main); };
  });
  $('#addProv').onclick = async () => {
    let n = d.providers.length + 1;
    while (d.providers.some((p) => p.id === `p${n}`)) n++;
    try {
      await api('POST', '/api/providers', {
        id: `p${n}`, name: `源 ${n}`, base_url: 'https://api.openai.com/v1',
      });
      state.selProvider = `p${n}`;
      toast(`已新增源 ${n}，填 Key 后可点「获取模型列表」`);
      renderModels(main);
    } catch (e) { toast(e.message, true); }
  };

  if (tab === 'providers' && sel) bindProvForm(main, d, sel);
  if (tab === 'routing') bindRouting(main, d);
}

function provView(d, sel) {
  if (!d.providers.length) {
    return `<div class="card"><div class="empty">还没有提供商源，点右上角「新增源」</div></div>`;
  }
  const items = d.providers.map((p) => {
    const dot = !p.enabled ? '' : (p.has_key ? 'ok' : 'warn');
    const used = Object.entries(d.routing.by_tool || {})
      .filter(([, v]) => String(v).startsWith(p.id + '::')).length;
    return `<button class="mitem ${sel && p.id === sel.id ? 'on' : ''}" data-pid="${esc(p.id)}">
      <span class="mdot ${dot}"></span>
      <span class="mi-main">
        <b>${esc(p.name || p.id)}</b>
        <span class="mono dim">${esc(p.base_url.replace(/^https?:\/\//, ''))}</span>
      </span>
      <span class="tag">${p.models.length}</span>
      ${used ? `<span class="tag ok">${used}</span>` : ''}
    </button>`;
  }).join('');
  return `<div class="msplit">
    <div class="mlist">${items}</div>
    <div class="mdetail">${sel ? provForm(d, sel) : ''}</div>
  </div>`;
}

function provForm(d, p) {
  const isDefault = String(d.routing.default || '').startsWith(p.id + '::');
  return `
  <div class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:10px">
      <div class="row" style="gap:6px">
        <b style="font-size:14px">${esc(p.name || p.id)}</b>
        <span class="mono dim">${esc(p.id)}</span>
        ${isDefault ? '<span class="tag ok">默认源</span>' : ''}
        ${p.enabled ? '' : '<span class="tag w">已停用</span>'}
      </div>
      <div class="row">
        <button class="btn" id="saveProv">保存配置</button>
        <button class="btn danger" id="delProv">删除</button>
      </div>
    </div>

    <div class="grid c2">
      <div>
        <div class="formrow"><label class="lbl">显示名</label>
          <input class="field" id="p_name" value="${esc(p.name || '')}" placeholder="${esc(p.id)}"></div>
        <div class="formrow"><label class="lbl">API Base URL</label>
          <input class="field" id="p_base" value="${esc(p.base_url)}"></div>
        <div class="formrow"><label class="lbl">API Key（只写不回显）</label>
          <input class="field" id="p_key" type="password" autocomplete="new-password"
                 placeholder="${p.has_key ? esc(p.masked_key) : '未配置'}">
          <div class="dim" style="font-size:11px;margin-top:3px">
            🔒 仅存本机 settings.json，日志脱敏
          </div></div>
        <div class="formrow"><label class="lbl">超时（秒）</label>
          <input class="field" id="p_timeout" type="number" value="${p.timeout}"></div>
      </div>
      <div>
        <div class="formrow"><label class="lbl">并发批次数</label>
          <input class="field" id="p_conc" type="number" min="1" max="64" value="${p.concurrency}"></div>
        <div class="formrow"><label class="lbl">最大重试</label>
          <input class="field" id="p_retries" type="number" min="0" max="10" value="${p.max_retries}"></div>
        <div class="formrow"><label class="lbl">代理地址（可选）</label>
          <input class="field" id="p_proxy" value="${esc(p.proxy || '')}"
                 placeholder="http://127.0.0.1:7890"></div>
        <div class="formrow"><label class="lbl">用途备注</label>
          <input class="field" id="p_note" value="${esc(p.note || '')}"
                 placeholder="例如：中转站，聚合多个模型"></div>
      </div>
    </div>

    <div class="row">
      <label class="switch"><input type="checkbox" id="p_enabled" ${p.enabled ? 'checked' : ''}><span>启用</span></label>
      <span class="dim" id="provMsg" style="font-size:11.5px"></span>
    </div>
  </div>

  <div class="card" style="margin-top:12px">
    <div class="row" style="justify-content:space-between;margin-bottom:8px">
      <h3 style="margin:0">模型 <span class="cnt">${p.models.length} 个已配置</span></h3>
      <div class="row">
        <input class="field" id="mSearch" placeholder="搜索模型" style="width:150px">
        <button class="btn" id="discoverBtn">获取模型列表</button>
        <button class="btn" id="customModelBtn">+ 自定义模型</button>
        <button class="btn" id="testAllBtn">检查全部</button>
      </div>
    </div>
    <div id="mBatchBar" class="m-batch-bar" style="${p.models.length ? '' : 'display:none'}"></div>
    <div id="modelRows">${modelRows(p)}</div>
    <div id="mSearchHint" class="empty" style="display:none"></div>
    <div id="discoverBox"></div>
  </div>`;
}

function modelRows(p) {
  if (!p.models.length) {
    return `<div class="empty">还没有模型。点「获取模型列表」自动探测，或「+ 自定义模型」手动加</div>`;
  }
  return `<table>
    <thead><tr>
      <th style="width:30px"><input type="checkbox" id="mPickAll" title="${t('全选当前')}"></th>
      <th>模型</th><th style="width:180px">能力</th>
      <th style="width:110px">连接</th><th style="width:150px"></th>
    </tr></thead>
    <tbody>
      ${p.models.map((m) => {
        const ref = `${p.id}::${m.id}`;
        const t = modelTestCache[ref];
        const lat = t
          ? (t.ok
              ? `<span class="lat ok">${t.latency_ms}ms</span>`
              : `<span class="lat err" title="${esc(t.error || '')}">不可用</span>`)
          : '<span class="dim">—</span>';
        const caps = (m.capabilities || []).map(
          (c) => `<span class="tag">${esc(CAP_LABEL[c] || c)}</span>`).join(' ');
        return `<tr data-mid="${esc(m.id)}">
          <td><input type="checkbox" class="m_pick" value="${esc(m.id)}"></td>
          <td>
            <div><b>${esc(m.name || m.id)}</b>${m.enabled ? '' : ' <span class="tag w">停用</span>'}</div>
            <div class="mono dim" style="font-size:10.5px">${esc(m.id)}</div>
            ${m.context_window ? `<div class="dim" style="font-size:10.5px">上下文 ${fmtNum(m.context_window)}</div>` : ''}
          </td>
          <td>${caps || '<span class="dim">—</span>'}</td>
          <td class="m_lat">${lat}</td>
          <td style="text-align:right;white-space:nowrap">
            <label class="switch" style="display:inline-flex;margin-right:6px">
              <input type="checkbox" class="m_en" ${m.enabled ? 'checked' : ''} title="启用">
            </label>
            <button class="btn sm m_test">测试</button>
            <button class="btn sm m_cfg">设置</button>
            <button class="btn sm danger m_del">删</button>
          </td>
        </tr>`;
      }).join('')}
    </tbody>
  </table>`;
}

function bindProvForm(main, d, p) {
  main.querySelectorAll('.mitem').forEach((b) => {
    b.onclick = () => { state.selProvider = b.dataset.pid; renderModels(main); };
  });

  const collect = () => {
    const body = {
      name: $('#p_name').value.trim(),
      base_url: $('#p_base').value.trim(),
      timeout: Number($('#p_timeout').value) || 120,
      concurrency: Number($('#p_conc').value) || 4,
      max_retries: Number($('#p_retries').value) || 0,
      proxy: $('#p_proxy').value.trim(),
      enabled: $('#p_enabled').checked,
      note: $('#p_note').value.trim(),
    };
    const k = $('#p_key').value.trim();
    if (k) body.api_key = k;
    return body;
  };

  $('#saveProv').onclick = async () => {
    try {
      await api('PUT', `/api/providers/${encodeURIComponent(p.id)}`, collect());
      toast('已保存');
      const h = await api('GET', '/api/health');
      state.health = h; state.llmReady = !!h.llm;
      renderModels(main);
    } catch (e) {
      $('#provMsg').innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };

  $('#delProv').onclick = async () => {
    const delMsg = isEn()
      ? `Delete provider "${p.name || p.id}" and its ${p.models.length} model(s)?`
      : `删除源「${p.name || p.id}」及其下 ${p.models.length} 个模型？`;
    if (!(await askConfirm(delMsg))) return;
    try {
      await api('DELETE', `/api/providers/${encodeURIComponent(p.id)}`);
      state.selProvider = '';
      // 删掉的可能是最后一个带 Key 的源，概览的「模型 API」状态要跟着变
      const h = await api('GET', '/api/health');
      state.health = h;
      state.llmReady = !!h.llm;
      toast('已删除');
      renderModels(main);
    } catch (e) { toast(e.message, true); }
  };

  // 获取模型列表
  $('#discoverBtn').onclick = async () => {
    const box = $('#discoverBox');
    box.innerHTML = '<div class="dim" style="margin-top:10px">正在向该源请求模型列表…</div>';
    try {
      const r = await api('POST', `/api/providers/${encodeURIComponent(p.id)}/discover`);
      if (!r.models.length) {
        box.innerHTML = '<div class="dim" style="margin-top:10px">该源没有返回任何模型</div>';
        return;
      }
      box.innerHTML = `
        <div class="discover">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;flex-wrap:wrap;gap:6px">
            <b>探测到 ${r.count} 个模型</b>
            <div class="row" style="flex-wrap:wrap;gap:6px">
              <input class="field" id="dSearch" placeholder="${t('过滤探测结果…')}" style="width:160px">
              <button class="btn sm" id="dSelAll">${t('全选未配置')}</button>
              <button class="btn sm" id="dSelInv">${t('反选')}</button>
              <button class="btn sm" id="dSelNone">${t('取消全选')}</button>
              <button class="btn sm" id="addAllNew">全部添加未配置的</button>
              <button class="btn sm" id="closeDiscover">关闭</button>
            </div>
          </div>
          <div class="dlist">
            ${r.models.map((m) => `<label class="ditem" data-did="${esc(m.id.toLowerCase())}">
              <input type="checkbox" class="d_chk" value="${esc(m.id)}" ${m.configured ? 'disabled' : ''}>
              <span class="mono">${esc(m.id)}</span>
              ${m.configured ? '<span class="tag ok">已配置</span>' : ''}
            </label>`).join('')}
          </div>
          <div class="row" style="margin-top:8px">
            <button class="btn primary" id="addPicked">添加选中</button>
            <span class="dim" id="dPickInfo" style="font-size:11.5px"></span>
          </div>
        </div>`;
      const visDiscoverBoxes = () => Array.from(box.querySelectorAll('.d_chk:not(:disabled)'))
        .filter((x) => {
          const row = x.closest('.ditem');
          return !row || row.style.display !== 'none';
        });
      const syncDiscoverCount = () => {
        const n = box.querySelectorAll('.d_chk:checked').length;
        const btn = $('#addPicked', box);
        if (btn) btn.textContent = n ? `${t('添加选中')} (${n})` : t('添加选中');
        const info = $('#dPickInfo', box);
        if (info) info.textContent = n ? `${t('已选')} ${n} ${t('项')}` : '';
      };
      box.querySelectorAll('.d_chk').forEach((c) => { c.onchange = syncDiscoverCount; });
      const dSearch = $('#dSearch', box);
      if (dSearch) {
        dSearch.oninput = () => {
          const q = dSearch.value.trim().toLowerCase();
          box.querySelectorAll('.ditem').forEach((row) => {
            row.style.display = !q || (row.dataset.did || '').includes(q) ? '' : 'none';
          });
        };
      }
      $('#dSelAll', box).onclick = () => {
        visDiscoverBoxes().forEach((c) => { c.checked = true; });
        syncDiscoverCount();
      };
      $('#dSelInv', box).onclick = () => {
        visDiscoverBoxes().forEach((c) => { c.checked = !c.checked; });
        syncDiscoverCount();
      };
      $('#dSelNone', box).onclick = () => {
        box.querySelectorAll('.d_chk:checked').forEach((c) => { c.checked = false; });
        syncDiscoverCount();
      };
      const addModels = async (ids) => {
        try {
          const res = await api('POST', `/api/providers/${encodeURIComponent(p.id)}/models/batch`,
            { action: 'add', ids });
          toast(`已添加 ${res.count || 0} 个模型${res.skipped ? `（跳过 ${res.skipped}）` : ''}`);
        } catch (e) {
          toast(e.message, true);
        }
        renderModels(main);
      };
      $('#addPicked', box).onclick = () => {
        const ids = Array.from(box.querySelectorAll('.d_chk:checked')).map((x) => x.value);
        if (!ids.length) return toast('先勾选模型', true);
        addModels(ids);
      };
      $('#addAllNew', box).onclick = () => {
        const ids = visDiscoverBoxes().map((x) => x.value);
        if (!ids.length) return toast('没有可添加的新模型', true);
        addModels(ids);
      };
      $('#closeDiscover', box).onclick = () => { box.innerHTML = ''; };
    } catch (e) {
      box.innerHTML = `<div style="color:var(--err);margin-top:10px;font-size:12px">${esc(e.message)}</div>`;
    }
  };

  // 自定义模型
  $('#customModelBtn').onclick = () => openModelModal(main, p, null);

  // 检查全部
  $('#testAllBtn').onclick = async () => {
    const btn = $('#testAllBtn');
    btn.disabled = true;
    btn.textContent = '检查中…';
    try {
      const r = await api('POST', `/api/providers/${encodeURIComponent(p.id)}/models/test-all`);
      r.results.forEach((x) => { modelTestCache[`${p.id}::${x.model}`] = x; });
      toast(`${r.ok_count}/${r.total} 个模型可用`);
      renderModels(main);
    } catch (e) {
      toast(e.message, true);
      btn.disabled = false;
      btn.textContent = '检查全部';
    }
  };

  // 搜索框：按行文本过滤（模型 id / 显示名 / 能力都算命中）。
  // 刻意**不重绘表格**：行内的启用开关、测试、删除都是在上面绑好的，
  // 重绘会把这些处理器一起丢掉，点了没反应。
  const visibleModelRows = () => [...main.querySelectorAll('#modelRows tbody tr')]
    .filter((tr) => tr.style.display !== 'none');

  const runModelBatch = async (action, ids) => {
    if (!ids.length) return toast(t('先勾选模型'), true);
    if (action === 'delete') {
      const msg = isEn()
        ? `Delete ${ids.length} selected model(s)?`
        : `确定批量删除选中的 ${ids.length} 个模型？`;
      if (!(await askConfirm(msg))) return;
    }
    try {
      const r = await api('POST', `/api/providers/${encodeURIComponent(p.id)}/models/batch`,
        { action, ids });
      if (action === 'delete') ids.forEach((mid) => { delete modelTestCache[`${p.id}::${mid}`]; });
      const label = action === 'enable' ? t('已启用') : (action === 'disable' ? t('已停用') : t('已删除'));
      toast(`${label} ${r.count || 0} ${t('个模型')}`);
      renderModels(main);
    } catch (e) { toast(e.message, true); }
  };

  const syncModelBatchUI = () => {
    const bar = $('#mBatchBar');
    if (!bar || !p.models.length) return;
    const visBoxes = visibleModelRows().map((tr) => tr.querySelector('.m_pick')).filter(Boolean);
    const picked = [...main.querySelectorAll('#modelRows .m_pick:checked')].map((c) => c.value);
    const n = picked.length;
    const allBox = $('#mPickAll');
    if (allBox) {
      const visChecked = visBoxes.filter((c) => c.checked).length;
      allBox.checked = visBoxes.length > 0 && visChecked === visBoxes.length;
      allBox.indeterminate = visChecked > 0 && visChecked < visBoxes.length;
    }
    bar.className = `m-batch-bar${n ? ' has-sel' : ''}`;
    bar.innerHTML = `
      <span class="tag ${n ? 'ok' : ''}">${n ? `${t('已选')} ${n}` : `${t('批量管理')} · ${visBoxes.length} ${t('项')}`}</span>
      <button class="btn sm" id="mSelAll" ${visBoxes.length ? '' : 'disabled'}>${t('全选当前')}</button>
      <button class="btn sm" id="mSelInv" ${visBoxes.length ? '' : 'disabled'}>${t('反选')}</button>
      ${n ? `<button class="btn sm" id="mSelClr">${t('清空选择')}</button>` : ''}
      <div class="spacer"></div>
      ${n ? `
        <button class="btn sm" id="mBatEn">${t('批量启用')} (${n})</button>
        <button class="btn sm" id="mBatDis">${t('批量停用')} (${n})</button>
        <button class="btn sm danger" id="mBatDel">${t('批量删除')} (${n})</button>
      ` : `
        <button class="btn sm" id="mAllEn" ${visBoxes.length ? '' : 'disabled'}>${t('全部启用')}</button>
        <button class="btn sm" id="mAllDis" ${visBoxes.length ? '' : 'disabled'}>${t('全部停用')}</button>
      `}`;
    const bAll = $('#mSelAll');
    if (bAll) bAll.onclick = () => { visBoxes.forEach((c) => { c.checked = true; }); syncModelBatchUI(); };
    const bInv = $('#mSelInv');
    if (bInv) bInv.onclick = () => { visBoxes.forEach((c) => { c.checked = !c.checked; }); syncModelBatchUI(); };
    const bClr = $('#mSelClr');
    if (bClr) bClr.onclick = () => {
      main.querySelectorAll('#modelRows .m_pick:checked').forEach((c) => { c.checked = false; });
      syncModelBatchUI();
    };
    const bEn = $('#mBatEn');
    if (bEn) bEn.onclick = () => runModelBatch('enable', picked);
    const bDis = $('#mBatDis');
    if (bDis) bDis.onclick = () => runModelBatch('disable', picked);
    const bDel = $('#mBatDel');
    if (bDel) bDel.onclick = () => runModelBatch('delete', picked);
    const bAllEn = $('#mAllEn');
    if (bAllEn) bAllEn.onclick = () => runModelBatch('enable', visBoxes.map((c) => c.value));
    const bAllDis = $('#mAllDis');
    if (bAllDis) bAllDis.onclick = () => runModelBatch('disable', visBoxes.map((c) => c.value));
  };

  const search = $('#mSearch');
  if (search) {
    search.oninput = () => {
      const q = search.value.trim().toLowerCase();
      let shown = 0;
      const rows = main.querySelectorAll('#modelRows tbody tr');
      rows.forEach((tr) => {
        const hit = !q || tr.textContent.toLowerCase().includes(q);
        tr.style.display = hit ? '' : 'none';
        if (hit) shown += 1;
      });
      const hint = $('#mSearchHint');
      if (hint) {
        hint.style.display = q && !shown ? '' : 'none';
        hint.textContent = q && !shown ? t('没有匹配的模型') : '';
      }
      syncModelBatchUI();
    };
  }

  const mPickAll = $('#mPickAll');
  if (mPickAll) {
    mPickAll.onchange = () => {
      visibleModelRows().forEach((tr) => {
        const c = tr.querySelector('.m_pick');
        if (c) c.checked = mPickAll.checked;
      });
      syncModelBatchUI();
    };
  }
  let mLastIdx = -1;
  const mPicks = [...main.querySelectorAll('#modelRows .m_pick')];
  mPicks.forEach((c, idx) => {
    c.onclick = (ev) => {
      if (ev.shiftKey && mLastIdx >= 0 && mLastIdx !== idx) {
        const lo = Math.min(mLastIdx, idx);
        const hi = Math.max(mLastIdx, idx);
        const want = c.checked;
        for (let i = lo; i <= hi; i++) {
          const row = mPicks[i].closest('tr');
          if (row && row.style.display === 'none') continue;
          mPicks[i].checked = want;
        }
        syncModelBatchUI();
      }
      mLastIdx = idx;
    };
    c.onchange = syncModelBatchUI;
  });
  syncModelBatchUI();

  // 行内操作
  main.querySelectorAll('#modelRows tbody tr').forEach((tr) => {
    const mid = tr.dataset.mid;
    const ref = `${p.id}::${mid}`;
    tr.querySelector('.m_en').onchange = async (ev) => {
      try {
        await api('PUT', `/api/providers/${encodeURIComponent(p.id)}/models/${encodeURIComponent(mid)}`,
          { enabled: ev.target.checked });
        toast(ev.target.checked ? '已启用' : '已停用');
      } catch (e) { toast(e.message, true); ev.target.checked = !ev.target.checked; }
    };
    tr.querySelector('.m_test').onclick = async (ev) => {
      const btn = ev.target;
      btn.disabled = true;
      btn.textContent = '…';
      try {
        const r = await api('POST',
          `/api/providers/${encodeURIComponent(p.id)}/models/${encodeURIComponent(mid)}/test`);
        modelTestCache[ref] = r;
        const cell = tr.querySelector('.m_lat') || tr.children[3];
        cell.innerHTML = r.ok
          ? `<span class="lat ok">${r.latency_ms}ms</span>`
          : `<span class="lat err" title="${esc(r.error || '')}">不可用</span>`;
        if (r.ok) toast(`${mid} 可用 · ${r.latency_ms}ms`);
        else toast(`${mid} 不可用：${(r.error || '').slice(0, 60)}`, true);
      } catch (e) {
        modelTestCache[ref] = { ok: false, error: e.message };
        const cell = tr.querySelector('.m_lat') || tr.children[3];
        cell.innerHTML = `<span class="lat err">不可用</span>`;
        toast(e.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = '测试';
      }
    };
    tr.querySelector('.m_cfg').onclick = () => {
      const m = p.models.find((x) => x.id === mid);
      openModelModal(main, p, m);
    };
    tr.querySelector('.m_del').onclick = async () => {
      if (!(await askConfirm(isEn() ? `Delete model "${mid}"?` : `删除模型「${mid}」？`))) return;
      try {
        await api('DELETE',
          `/api/providers/${encodeURIComponent(p.id)}/models/${encodeURIComponent(mid)}`);
        delete modelTestCache[ref];
        toast('已删除');
        renderModels(main);
      } catch (e) { toast(e.message, true); }
    };
  });
}

/* ---- 模型编辑弹窗 ---- */
function openModelModal(main, p, m) {
  const isNew = !m;
  const model = m || { id: '', name: '', enabled: true, capabilities: ['text'],
                       context_window: 0, temperature: null, max_tokens: null,
                       extra_params: {}, note: '' };
  const caps = model.capabilities || [];
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box">
      <div class="modal-head">
        <b>${isNew ? '新增模型' : '编辑模型'}</b>
        <span class="mono dim">${esc(p.name || p.id)}</span>
      </div>
      <div class="modal-body">
        <div class="formrow"><label class="lbl">模型 ID（请求里用的 model 名）</label>
          <input class="field" id="mm_id" value="${esc(model.id)}" ${isNew ? '' : 'readonly'}
                 placeholder="如 deepseek-chat / gpt-4o-mini"></div>
        <div class="formrow"><label class="lbl">显示名（可选）</label>
          <input class="field" id="mm_name" value="${esc(model.name || '')}"></div>

        <div class="formrow">
          <div class="row" style="justify-content:space-between;margin-bottom:4px">
            <label class="lbl" style="margin:0">模型能力</label>
            <div class="row" style="gap:4px">
              <button type="button" class="btn sm" id="mm_cap_all">${t('全选')}</button>
              <button type="button" class="btn sm" id="mm_cap_none">${t('清空')}</button>
            </div>
          </div>
          <div class="row">
            ${Object.entries(CAP_LABEL).map(([k, v]) => `
              <label class="chk"><input type="checkbox" class="mm_cap" value="${k}"
                ${caps.includes(k) ? 'checked' : ''}><span>${v}</span></label>`).join('')}
          </div>
        </div>

        <div class="grid c2">
          <div class="formrow"><label class="lbl">上下文窗口（0 = 未知）</label>
            <input class="field" id="mm_ctx" type="number" value="${model.context_window || 0}"></div>
          <div class="formrow"><label class="lbl">temperature（留空继承源）</label>
            <input class="field" id="mm_temp" type="number" step="0.1" min="0" max="2"
                   value="${model.temperature === null ? '' : model.temperature}"></div>
          <div class="formrow"><label class="lbl">max_tokens（留空继承源）</label>
            <input class="field" id="mm_maxtok" type="number"
                   value="${model.max_tokens === null ? '' : model.max_tokens}"></div>
          <div class="formrow"><label class="lbl">备注</label>
            <input class="field" id="mm_note" value="${esc(model.note || '')}"></div>
        </div>

        <div class="formrow"><label class="lbl">自定义请求体参数（JSON，如 {"top_p":0.9}）</label>
          <textarea class="field" id="mm_extra" rows="2">${esc(
            Object.keys(model.extra_params || {}).length
              ? JSON.stringify(model.extra_params) : '')}</textarea></div>

        <label class="switch"><input type="checkbox" id="mm_enabled"
          ${model.enabled ? 'checked' : ''}><span>启用</span></label>
      </div>
      <div class="modal-foot">
        <span class="dim" id="mm_msg" style="font-size:11.5px"></span>
        <div class="spacer"></div>
        <button class="btn" id="mm_cancel">取消</button>
        <button class="btn primary" id="mm_save">保存</button>
      </div>
    </div>`;
  document.body.appendChild(el);

  const close = () => el.remove();
  el.onclick = (ev) => { if (ev.target === el) close(); };
  $('#mm_cancel', el).onclick = close;
  const capAll = $('#mm_cap_all', el);
  if (capAll) capAll.onclick = () => el.querySelectorAll('.mm_cap').forEach((c) => { c.checked = true; });
  const capNone = $('#mm_cap_none', el);
  if (capNone) capNone.onclick = () => el.querySelectorAll('.mm_cap').forEach((c) => { c.checked = false; });
  $('#mm_save', el).onclick = async () => {
    const mid = $('#mm_id', el).value.trim();
    if (!mid) return toast('模型 ID 必填', true);
    let extra = {};
    const raw = $('#mm_extra', el).value.trim();
    if (raw) {
      try { extra = JSON.parse(raw); }
      catch { $('#mm_msg', el).innerHTML = '<span style="color:var(--err)">自定义参数不是合法 JSON</span>'; return; }
    }
    const t = $('#mm_temp', el).value.trim();
    const mt = $('#mm_maxtok', el).value.trim();
    const body = {
      id: mid,
      name: $('#mm_name', el).value.trim(),
      enabled: $('#mm_enabled', el).checked,
      capabilities: Array.from(el.querySelectorAll('.mm_cap:checked')).map((x) => x.value),
      context_window: Number($('#mm_ctx', el).value) || 0,
      temperature: t === '' ? null : Number(t),
      max_tokens: mt === '' ? null : Number(mt),
      extra_params: extra,
      note: $('#mm_note', el).value.trim(),
    };
    try {
      if (isNew) {
        await api('POST', `/api/providers/${encodeURIComponent(p.id)}/models`, body);
      } else {
        await api('PUT',
          `/api/providers/${encodeURIComponent(p.id)}/models/${encodeURIComponent(mid)}`, body);
      }
      close();
      toast('已保存');
      renderModels(main);
    } catch (e) {
      $('#mm_msg', el).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };
}

function routeNote(d, id) {
  // 「当前生效」必须能解释：配置的与真正会用到的若不是同一个，就写明为什么。
  const note = (d.effective_note || {})[id] || '';
  const configured = (d.configured || {})[id] || '';
  if (note === 'ok' || !note) return null;
  if (note === 'auto') {
    return { text: '路由未配置，自动选了第一个可用模型', color: 'var(--warn)' };
  }
  const why = {
    missing: '配置的模型不存在',
    provider_off: '配置的源已停用',
    no_key: '配置的源没有 API Key',
    model_off: '配置的模型已停用',
    none: '还未配置任何模型',
  }[note] || note;
  return { text: `${why}${configured ? '：' + configured : ''}`, color: 'var(--err)' };
}

function routingView(d) {
  const allRefs = [];
  d.providers.forEach((p) => {
    p.models.forEach((m) => {
      allRefs.push({
        ref: `${p.id}::${m.id}`,
        label: `${p.name || p.id} / ${m.name || m.id}`,
        disabled: !p.enabled || !m.enabled || !p.has_key,
      });
    });
  });
  const opts = (cur) => allRefs.map((x) => `
    <option value="${esc(x.ref)}" ${cur === x.ref ? 'selected' : ''}>
      ${esc(x.label)}${x.disabled ? '（不可用）' : ''}
    </option>`).join('');

  const efforts = (d.reasoning_efforts || []).filter((e) => e.id);
  const effOpts = (cur) => efforts.map((e) => `
    <option value="${esc(e.id)}" ${cur === e.id ? 'selected' : ''}>
      ${esc(L(e, 'label'))}
    </option>`).join('');
  const effLabelMap = {};
  (d.reasoning_efforts || []).forEach((e) => { effLabelMap[e.id] = L(e, 'label'); });
  const effByTool = d.routing.effort_by_tool || {};
  const effEffective = d.effective_effort || {};

  return `
  <div class="card">
    <h3 style="margin-top:0">按任务分配模型与思考档位</h3>
    <p class="muted" style="margin-top:-4px;font-size:12px">
      不同任务可分别指定模型与思考档位（reasoning_effort）：复杂排查/中台编排可用高思考，批量翻译/校对可用低思考或关闭以降低延迟与成本。留空表示跟随默认。
    </p>
    <table>
      <thead><tr><th style="width:175px">任务</th><th>使用模型</th>
        <th style="width:165px">思考档位</th>
        <th style="width:210px">当前生效</th></tr></thead>
      <tbody>
        ${d.tasks.map((t) => {
          const effVal = effEffective[t.id] || '';
          const effTag = effVal
            ? `<div class="dim" style="font-size:10.5px;margin-top:2px">思考：${esc(effLabelMap[effVal] || effVal)}</div>`
            : '';
          return `<tr>
          <td><b>${esc(L(t, 'label'))}</b>
            <div class="dim mono" style="font-size:10.5px">${esc(t.id)}</div></td>
          <td><select class="field r_sel" data-task="${esc(t.id)}">
            <option value="">（跟随默认）</option>
            ${opts(d.routing.by_tool[t.id] || '')}
          </select></td>
          <td><select class="field r_eff" data-task="${esc(t.id)}">
            <option value="">（跟随默认）</option>
            ${effOpts(effByTool[t.id] || '')}
          </select></td>
          <td class="mono ${d.effective[t.id] ? '' : 'dim'}" style="font-size:11px">
            ${esc(d.effective[t.id] || '未配置')}
            ${effTag}
            ${(() => { const n = routeNote(d, t.id);
              return n ? `<div style="font-size:10.5px;color:${n.color};margin-top:2px">${esc(n.text)}</div>` : ''; })()}
          </td>
        </tr>`;
        }).join('')}
      </tbody>
    </table>
  </div>

  <div class="card" style="margin-top:12px">
    <div class="grid c3">
      <div>
        <label class="lbl">默认模型（任务未指定时用）</label>
        <select class="field" id="r_default">
          <option value="">（未设置）</option>${opts(d.routing.default)}
        </select>
      </div>
      <div>
        <label class="lbl">默认思考档位（任务未指定时用）</label>
        <select class="field" id="r_default_effort">
          <option value="">（模型默认 / 不传）</option>
          ${effOpts(d.routing.default_effort || '')}
        </select>
      </div>
      <div>
        <label class="lbl">回退链（主模型失败时按序尝试）</label>
        <input class="field" id="r_fallback"
               value="${esc((d.routing.fallback || []).join(', '))}"
               placeholder="pid::mid, 逗号分隔">
      </div>
    </div>
    <div class="row" style="margin-top:10px">
      <span class="dim" id="routeMsg" style="font-size:11.5px"></span>
      <div class="spacer"></div>
      <button class="btn primary" id="saveRouting">保存路由</button>
    </div>
  </div>`;
}

function bindRouting(main, d) {
  $('#saveRouting').onclick = async () => {
    const byTool = {};
    main.querySelectorAll('.r_sel').forEach((sel) => {
      if (sel.value) byTool[sel.dataset.task] = sel.value;
    });
    const effortByTool = {};
    main.querySelectorAll('.r_eff').forEach((sel) => {
      if (sel.value) effortByTool[sel.dataset.task] = sel.value;
    });
    const fallback = ($('#r_fallback').value || '')
      .split(',').map((x) => x.trim()).filter(Boolean);
    const defaultEffort = ($('#r_default_effort') ? $('#r_default_effort').value : '') || '';
    try {
      await api('PUT', '/api/routing', {
        default: $('#r_default').value,
        fallback,
        by_tool: byTool,
        default_effort: defaultEffort,
        effort_by_tool: effortByTool,
      });
      toast('路由已保存');
      renderModels(main);
    } catch (e) {
      $('#routeMsg').innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };
}

/* ================================================================== 数据 */
function barRow(label, value, max, suffix) {
  const pct = max > 0 ? Math.max(2, (value / max) * 100) : 0;
  return `<div class="statrow">
    <span class="sl" title="${esc(label)}">${esc(label)}</span>
    <span class="sb"><i style="width:${pct}%"></i></span>
    <span class="sv">${esc(suffix)}</span>
  </div>`;
}

async function renderData(main) {
  const ep = renderEpoch;
  main.innerHTML = '<div class="empty">加载中…</div>';
  let d;
  try {
    d = await api('GET', '/api/usage/summary?days=14');
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = `<div class="card">读取统计失败：${esc(e.message)}</div>`;
    return;
  }
  if (ep !== renderEpoch) return;   // 切页了就别再往 #main 画
  const t = d.today, mo = d.month, all = d.total;
  // 下限用 1e-9 而不是 1：花费常是小数，用 1 做下限会把所有条压成 2%
  const maxDaily = Math.max(...d.daily.map((x) => x.cost_usd), 1e-9);
  const maxModel = Math.max(...d.by_model.map((x) => x.cost_usd), 1e-9);
  const maxTool = Math.max(...d.by_tool.map((x) => x.cost_usd), 1e-9);

  main.innerHTML = `
    ${pageHead('数据', `近 14 天用量 · 累计 ${fmtNum(all.tokens)} tokens`,
      '<button class="btn" id="refreshData">刷新</button>')}

    <div class="metrics">
      ${metric('今日调用', t.calls, { ico: '⧗' })}
      ${metric('今日 Tokens', fmtNum(t.tokens), { ico: '▤' })}
      ${metric('今日花费', '$' + t.cost_usd.toFixed(4), { cls: 'accent', ico: '$' })}
      ${metric('本月花费', '$' + mo.cost_usd.toFixed(4), { ico: '$' })}
      ${metric('累计 Tokens', fmtNum(all.tokens), { ico: '▥' })}
      ${metric('累计调用', all.calls, { ico: '↻' })}
      ${metric('缓存命中', fmtNum(all.cached_tokens), { ico: '⚡' })}
      ${metric('累计花费', '$' + all.cost_usd.toFixed(4), { ico: '∑' })}
    </div>

    <h3>每日花费（近 14 天）</h3>
    <div class="card">
      ${d.daily.length ? d.daily.slice().reverse().map((x) =>
        barRow(x.day, x.cost_usd, maxDaily, `$${x.cost_usd.toFixed(4)} · ${x.calls} 次 · ${fmtNum(x.tokens)} tok`)
      ).join('') : '<div class="empty">还没有调用记录</div>'}
    </div>

    <div class="grid c2">
      <div>
        <h3>按模型</h3>
        <div class="card">
          ${d.by_model.length ? d.by_model.map((x) =>
            barRow(x.model, x.cost_usd, maxModel, `$${x.cost_usd.toFixed(4)} · ${fmtNum(x.tokens)} tok`)
          ).join('') : '<div class="empty">—</div>'}
        </div>
      </div>
      <div>
        <h3>按工具</h3>
        <div class="card">
          ${d.by_tool.length ? d.by_tool.map((x) =>
            barRow(x.tool, x.cost_usd, maxTool, `$${x.cost_usd.toFixed(4)} · ${fmtNum(x.tokens)} tok`)
          ).join('') : '<div class="empty">—</div>'}
        </div>
      </div>
    </div>

    <h3>按任务（最近 30 个）</h3>
    <div class="card">
      ${d.by_job.length ? `<table>
        <thead><tr><th>任务</th><th>工具</th><th class="num">调用</th><th class="num">Tokens</th><th class="num">花费</th></tr></thead>
        <tbody>${d.by_job.map((x) => `<tr>
          <td class="mono">${esc(x.job_id)}</td><td>${esc(x.tool)}</td>
          <td class="num">${x.calls}</td><td class="num">${fmtNum(x.tokens)}</td>
          <td class="num">$${x.cost_usd.toFixed(4)}</td></tr>`).join('')}</tbody>
      </table>` : '<div class="empty">还没有任务级数据</div>'}
    </div>`;
  $('#refreshData').onclick = () => renderData(main);
}

/* ================================================================== 日志 */
async function renderLogs(main) {
  const f = state.logFilter || (state.logFilter = { level: '', keyword: '', job_id: '' });
  main.innerHTML = `
    ${pageHead('日志', '按级别 / 关键字 / 任务 ID 过滤；落盘文件可下载',
      '<button class="btn" id="refreshLogs">刷新</button>')}
    <div class="card" style="margin-bottom:12px">
      <div class="row">
        <select class="field" id="l_level" style="width:130px">
          <option value="">全部级别</option>
          <option value="debug"${f.level === 'debug' ? ' selected' : ''}>debug</option>
          <option value="info"${f.level === 'info' ? ' selected' : ''}>info</option>
          <option value="warn"${f.level === 'warn' ? ' selected' : ''}>warn</option>
          <option value="error"${f.level === 'error' ? ' selected' : ''}>error</option>
        </select>
        <input class="field" id="l_kw" placeholder="关键字" value="${esc(f.keyword)}" style="flex:1">
        <input class="field" id="l_job" placeholder="任务 ID" value="${esc(f.job_id)}" style="width:150px">
        <button class="btn" id="l_search">筛选</button>
        <button class="btn" id="l_clear">清空缓冲</button>
      </div>
      <div class="muted" id="l_stats" style="font-size:12px;margin-top:8px"></div>
    </div>
    <div class="card" style="padding:0">
      <div class="logview" id="l_body"><div class="empty">加载中…</div></div>
    </div>
    <h3>日志文件</h3>
    <div class="card" id="l_files"><div class="empty">—</div></div>`;

  const load = async () => {
    f.level = $('#l_level').value;
    f.keyword = $('#l_kw').value.trim();
    f.job_id = $('#l_job').value.trim();
    const q = new URLSearchParams();
    if (f.level) q.set('level', f.level);
    if (f.keyword) q.set('keyword', f.keyword);
    if (f.job_id) q.set('job_id', f.job_id);
    q.set('limit', '400');
    try {
      const d = await api('GET', '/api/logs?' + q.toString());
      // 视图可能已经切走，元素没了就别再写
      const statsEl = $('#l_stats');
      const bodyEl = $('#l_body');
      if (!statsEl || !bodyEl) return;
      const st = d.stats;
      statsEl.textContent =
        `缓冲 ${st.buffer} 条 · debug ${st.levels.debug} / info ${st.levels.info} / warn ${st.levels.warn} / error ${st.levels.error} · 磁盘 ${st.files} 个文件 ${(st.disk_bytes / 1024).toFixed(0)} KB`;
      $('#l_body').innerHTML = d.rows.length
        ? d.rows.map((r) => `<div class="l ${esc(r.level)}"><span class="t">${esc(r.date)} ${esc(r.time)}</span>
            <span class="src">${esc(r.source)}${r.job_id ? ' · ' + esc(r.job_id) : ''}</span>
            <span class="msg">${esc(r.msg)}</span></div>`).join('')
        : '<div class="empty">没有匹配的日志</div>';
    } catch (e) {
      $('#l_body').innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    }
    try {
      const d2 = await api('GET', '/api/logs/files');
      $('#l_files').innerHTML = d2.files.length
        ? `<table><thead><tr><th>文件</th><th class="num" style="width:90px">大小</th>
             <th style="width:80px"></th></tr></thead><tbody>
           ${d2.files.map((x) => `<tr><td class="mono">${esc(x.name)}</td>
             <td class="num">${(x.size / 1024).toFixed(1)} KB</td>
             <td style="text-align:right;white-space:nowrap">
               <a class="btn sm" style="text-decoration:none"
                  href="/api/logs/download?name=${encodeURIComponent(x.name)}&tail=3000">下载</a></td></tr>`).join('')}
           </tbody></table>`
        : '<div class="empty">还没有落盘日志</div>';
    } catch { /* 忽略 */ }
  };

  $('#refreshLogs').onclick = load;
  $('#l_search').onclick = load;
  $('#l_level').onchange = load;
  $('#l_kw').onkeydown = (e) => { if (e.key === 'Enter') load(); };
  $('#l_job').onkeydown = (e) => { if (e.key === 'Enter') load(); };
  $('#l_clear').onclick = async () => {
    try { await api('DELETE', '/api/logs/buffer'); toast('缓冲已清空（磁盘文件保留）'); load(); }
    catch (e) { toast(e.message, true); }
  };
  await load();
}

/* ================================================================== 开销 */
async function renderUsage(main) {
  const ep = renderEpoch;
  main.innerHTML = '<div class="empty">加载中…</div>';
  let sum, budget;
  try {
    [sum, budget] = await Promise.all([
      api('GET', '/api/usage/summary?days=7'),
      api('GET', '/api/budget'),
    ]);
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = `<div class="card">读取失败：${esc(e.message)}</div>`;
    return;
  }
  if (ep !== renderEpoch) return;   // 切页了就别再往 #main 画
  const b = budget.budget;
  const ruleRow = (key, label, hint) => {
    const r = b[key] || {};
    return `<tr data-rule="${key}">
      <td><b>${esc(label)}</b><div class="muted" style="font-size:11.5px">${esc(hint)}</div></td>
      <td><input type="checkbox" class="b_en" ${r.enabled ? 'checked' : ''}></td>
      <td><input class="field b_tok" type="number" value="${r.max_tokens || 0}" style="width:110px"></td>
      <td><input class="field b_usd" type="number" step="0.01" value="${r.max_usd || 0}" style="width:100px"></td>
      <td><select class="field b_act" style="width:110px">
        ${['warn', 'stop', 'downgrade'].map((a) => `<option value="${a}"${r.action === a ? ' selected' : ''}>${
          a === 'warn' ? '仅告警' : a === 'stop' ? '硬拦截' : '切备用'}</option>`).join('')}
      </select></td>
      <td><input class="field b_fb" value="${esc(r.fallback_model || '')}" placeholder="备用模型" style="width:130px"></td>
    </tr>`;
  };

  const priceRows = Object.entries(sum.pricing).slice(0, 40).map(([k, v]) => `
    <tr><td class="mono">${esc(k)}</td>
      <td class="num">$${v.input}</td><td class="num">$${v.input_cached}</td>
      <td class="num">$${v.output}</td><td class="num">$${v.cache_creation}</td></tr>`).join('');

  main.innerHTML = `
    ${pageHead('开销', `当前模型 ${esc(sum.current_model)} · 今日 $${sum.today.cost_usd.toFixed(4)}`,
      '<button class="btn" id="refreshUsage">刷新</button>')}

    <div class="metrics">
      ${metric('今日花费', '$' + sum.today.cost_usd.toFixed(4), { cls: 'accent', ico: '$' })}
      ${metric('本月花费', '$' + sum.month.cost_usd.toFixed(4), { ico: '∑' })}
      ${metric('今日 Tokens', fmtNum(sum.today.tokens), { ico: '▤' })}
      ${metric('今日调用', sum.today.calls, { ico: '↻' })}
      ${metric('累计花费', '$' + sum.total.cost_usd.toFixed(4), { ico: '▦' })}
      ${metric('累计调用', sum.total.calls, { ico: '⧗' })}
    </div>

    <h3>预算护栏</h3>
    <p class="muted" style="margin-top:-4px;font-size:12.5px">
      ${t('任一上限触发即按「动作」处理。')}
      <b>${t('硬拦截')}</b>${t('：会在任务开始前就拒绝执行。')}
      <b>${t('切备用')}</b>${t('：当前只告警并提示备用模型（自动切换需重建连接，暂未启用）。')}
    </p>
    <div class="card" style="padding:0;overflow:auto">
      <table>
        <thead><tr><th>维度</th>
          <th><label style="display:inline-flex;align-items:center;gap:4px;cursor:pointer">
            <input type="checkbox" id="bPickAll" title="${t('全选/取消全选')}"><span>启用</span></label></th>
          <th>Token 上限</th><th>美元上限</th><th>动作</th><th>备用模型</th></tr></thead>
        <tbody>
          ${ruleRow('per_job', '单次任务', '一次 translate/review 跑飞最烧钱，建议设紧')}
          ${ruleRow('daily', '每日', '当天所有任务累计')}
          ${ruleRow('per_model', '单模型每日', '约束高价模型')}
          ${ruleRow('monthly', '每月', '最终月度上限')}
        </tbody>
      </table>
    </div>
    <div class="row" style="margin-top:10px">
      <button class="btn primary" id="saveBudget">保存预算</button>
      <button class="btn sm" id="bEnableAll">${t('全部启用')}</button>
      <button class="btn sm" id="bDisableAll">${t('全部停用')}</button>
      <span class="muted" id="budgetMsg" style="font-size:12.5px"></span>
    </div>

    ${sum.budget_events && sum.budget_events.length ? `
      <h3>最近的预算事件</h3>
      <div class="card" style="padding:0;overflow:auto"><table>
        <thead><tr><th>时间</th><th>维度</th><th>动作</th><th>说明</th></tr></thead>
        <tbody>${sum.budget_events.map((e) => `<tr>
          <td class="mono">${fmtTime(e.ts)}</td><td>${esc(e.scope)}</td>
          <td>${esc(e.action)}</td><td class="muted">${esc(e.detail)}</td></tr>`).join('')}</tbody>
      </table></div>` : ''}

    <h3>定价（USD / 百万 token）</h3>
    <div class="card" style="padding:0;overflow:auto;max-height:320px">
      <table>
        <thead><tr><th>模型</th><th class="num">输入</th><th class="num">缓存命中</th>
          <th class="num">输出</th><th class="num">缓存写入</th></tr></thead>
        <tbody>${priceRows}</tbody>
      </table>
    </div>
    <div class="card" style="margin-top:10px">
      <div class="row">
        <input class="field" id="p_model" placeholder="模型名（覆盖或新增）" style="width:200px">
        <input class="field" id="p_in" type="number" step="0.01" placeholder="输入" style="width:90px">
        <input class="field" id="p_cached" type="number" step="0.01" placeholder="缓存" style="width:90px">
        <input class="field" id="p_out" type="number" step="0.01" placeholder="输出" style="width:90px">
        <button class="btn" id="savePricing">写入定价</button>
      </div>
      <div class="muted" style="font-size:12px;margin-top:6px">
        ${t('模型名匹配：精确 &gt; 前缀 &gt; 子串，最长优先。所以')} <code>gpt-4o-mini-2024-07-18</code> ${t('会自动命中')} <code>gpt-4o-mini</code>。
      </div>
    </div>

    <h3>最近调用</h3>
    <div class="card" style="padding:0;overflow:auto;max-height:320px">
      <table>
        <thead><tr><th>时间</th><th>模型</th><th>工具</th><th>任务</th>
          <th class="num">输入</th><th class="num">输出</th><th class="num">花费</th><th class="num">耗时</th></tr></thead>
        <tbody id="u_recent"><tr><td colspan="8" class="muted">加载中…</td></tr></tbody>
      </table>
    </div>`;

  $('#refreshUsage').onclick = () => renderUsage(main);
  const bAllChk = $('#bPickAll');
  const syncBudgetPickAll = () => {
    if (!bAllChk) return;
    const boxes = [...main.querySelectorAll('.b_en')];
    const n = boxes.filter((c) => c.checked).length;
    bAllChk.checked = boxes.length > 0 && n === boxes.length;
    bAllChk.indeterminate = n > 0 && n < boxes.length;
  };
  if (bAllChk) {
    bAllChk.onchange = () => {
      main.querySelectorAll('.b_en').forEach((c) => { c.checked = bAllChk.checked; });
      syncBudgetPickAll();
    };
  }
  main.querySelectorAll('.b_en').forEach((c) => { c.onchange = syncBudgetPickAll; });
  const bEnAll = $('#bEnableAll');
  if (bEnAll) bEnAll.onclick = () => {
    main.querySelectorAll('.b_en').forEach((c) => { c.checked = true; });
    syncBudgetPickAll();
  };
  const bDisAll = $('#bDisableAll');
  if (bDisAll) bDisAll.onclick = () => {
    main.querySelectorAll('.b_en').forEach((c) => { c.checked = false; });
    syncBudgetPickAll();
  };
  syncBudgetPickAll();
  $('#saveBudget').onclick = async () => {
    const out = {};
    main.querySelectorAll('tr[data-rule]').forEach((tr) => {
      const key = tr.dataset.rule;
      out[key] = {
        enabled: tr.querySelector('.b_en').checked,
        max_tokens: Number(tr.querySelector('.b_tok').value) || 0,
        max_usd: Number(tr.querySelector('.b_usd').value) || 0,
        action: tr.querySelector('.b_act').value,
        fallback_model: tr.querySelector('.b_fb').value.trim(),
      };
    });
    try {
      await api('PUT', '/api/budget', out);
      $('#budgetMsg').innerHTML = '<span style="color:var(--ok)">已保存并生效</span>';
      toast('预算已保存');
    } catch (e) {
      $('#budgetMsg').innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };
  $('#savePricing').onclick = async () => {
    const model = $('#p_model').value.trim();
    if (!model) return toast('填模型名', true);
    const p = {};
    const i = $('#p_in').value, c = $('#p_cached').value, o = $('#p_out').value;
    if (i) p.input = Number(i);
    if (c) p.input_cached = Number(c);
    if (o) p.output = Number(o);
    if (!Object.keys(p).length) return toast('至少填一个价格', true);
    try {
      await api('PUT', '/api/usage/pricing', { [model]: p });
      toast('定价已写入');
      renderUsage(main);
    } catch (e) { toast(e.message, true); }
  };

  try {
    const r = await api('GET', '/api/usage/recent?limit=40');
    $('#u_recent').innerHTML = r.rows.length ? r.rows.map((x) => `<tr>
      <td class="mono">${fmtTime(x.ts)}</td><td class="mono">${esc(x.model)}</td>
      <td>${esc(x.tool || '—')}</td><td class="mono">${esc((x.job_id || '—').slice(0, 8))}</td>
      <td class="num">${x.prompt_tokens}</td><td class="num">${x.completion_tokens}</td>
      <td class="num">$${(x.cost_usd || 0).toFixed(6)}</td><td class="num">${x.latency_ms}ms</td></tr>`).join('')
      : '<tr><td colspan="8" class="muted">还没有调用</td></tr>';
  } catch { /* 忽略 */ }
}


/* 确认弹窗。原生 confirm() 的按钮由系统语言决定、正文也不进 DOM，
 * 英文界面里会中英混排，所以统一用自家弹窗。 */
function askConfirm(message) {
  return new Promise((resolve) => {
    const el = document.createElement('div');
    el.className = 'modal';
    el.innerHTML = `
      <div class="modal-box" style="width:min(460px,92vw)">
        <div class="modal-head"><b>${t('请确认')}</b></div>
        <div class="modal-body" style="font-size:13px;line-height:1.7">${esc(message)}</div>
        <div class="modal-foot">
          <div class="spacer"></div>
          <button class="btn" id="cf_no">${t('取消')}</button>
          <button class="btn danger" id="cf_yes">${t('确定')}</button>
        </div>
      </div>`;
    document.body.appendChild(el);
    const done = (v) => { el.remove(); resolve(v); };
    el.onclick = (ev) => { if (ev.target === el) done(false); };
    el.querySelector('#cf_no').onclick = () => done(false);
    el.querySelector('#cf_yes').onclick = () => done(true);
    document.addEventListener('keydown', function esc(ev) {
      if (ev.key !== 'Escape') return;
      document.removeEventListener('keydown', esc);
      done(false);
    });
  });
}

/* 首次启动的免费声明。文案与仓库地址由后端给（`GET /api/notice`），
 * 中英两段**同时**展示：这是给"从付费渠道拿到软件的人"看的，不该因为
 * 界面语言是英文就漏掉中文原文。 */
function freeNoticeDialog(info) {
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box" style="width:min(600px,94vw)">
      <div class="modal-head"><b>${t('本软件完全免费')} · Free of charge</b></div>
      <div class="modal-body">
        <div class="notice safe" style="margin-bottom:12px;font-size:13px;line-height:1.75">
          <div class="dim mono" style="font-size:10.5px;margin-bottom:4px">中文</div>
          <div>${esc(info.text_zh || '')}</div>
          <div class="dim mono" style="font-size:10.5px;margin:10px 0 4px">English</div>
          <div>${esc(info.text_en || '')}</div>
        </div>
        <div style="font-size:12px;line-height:1.8">
          <div>${t('官方仓库')}${isEn() ? ': ' : '：'}
            <a href="${esc(info.repo || '')}" target="_blank" rel="noopener noreferrer">${esc(info.repo || '')}</a>
          </div>
          <div class="dim">${t('随包还附有说明文件')}：<code>${esc(info.notice_file || 'NOTICE.txt')}</code>
            （${t('本提示只在这台机器首次启动时出现一次')}）</div>
        </div>
      </div>
      <div class="modal-foot">
        <div class="spacer"></div>
        <button class="btn primary" id="fn_ok">${t('我知道了')}</button>
      </div>
    </div>`;
  document.body.appendChild(el);
  const close = () => {
    el.remove();
    // 记到后端（按这台机器算"看过"）；失败也不打扰用户，下次再弹一次而已
    api('POST', '/api/notice/ack').catch(() => {});
  };
  el.querySelector('#fn_ok').onclick = close;
  el.onclick = (ev) => { if (ev.target === el) close(); };
}

/* ================================================================== 提取 */
// 倒计时按钮文案：每秒都在变，字典匹配不了，按语言直接给两种写法
function countdownText(sec) {
  return isEn() ? `Please read (${sec}s)` : `请阅读（${sec}s）`;
}

// 执行提取器 = 在本机跑任意代码，必须显式确认
function confirmRisk(ext) {
  return new Promise((resolve) => {
    const el = document.createElement('div');
    el.className = 'modal';
    el.innerHTML = `
      <div class="modal-box" style="width:min(560px,92vw)">
        <div class="modal-head" style="color:var(--err)">
          <b>${t('⚠ 执行提取器 = 在本机运行任意代码')}</b>
        </div>
        <div class="modal-body">
          <div class="notice warn" style="margin-bottom:12px">
            <div class="dim mono" style="font-size:11.5px;margin-bottom:6px">${esc(L(ext, 'name'))}</div>
            <div>${t('提取器脚本会以当前用户权限在本机运行，并且可以：')}</div>
            <ul style="margin:8px 0 0 18px;padding:0;line-height:1.7">
              <li>${t('读取、修改、删除你电脑上的任何文件')}</li>
              <li>${t('访问网络、上传数据')}</li>
              <li>${t('执行任意系统命令')}</li>
            </ul>
          </div>
          <div style="font-size:12.5px;color:var(--muted);line-height:1.7">
            <div>${t('请只运行你自己写的或来源可信的提取器。')}</div>
            <div>${t('本工具不对提取器的行为做任何限制或担保。')}</div>
            <div style="color:var(--warn);font-weight:600">${t('因执行提取器产生的一切后果由使用者自行承担。')}</div>
          </div>
          ${ext.sends_samples ? `
          <div class="notice" style="margin-top:12px;font-size:12.5px;line-height:1.7">
            <div>${t('本次动作会把该目录下若干文件的内容片段发送给你配置的模型供应商，用于理解数据格式。')}</div>
            <div>${t('凭据与运行数据类文件（.env、settings.json、数据库、日志、私钥等）不会被读取，片段里的密钥形态串也会先被抹除。')}</div>
          </div>` : ''}
          <label class="switch" style="margin-top:14px">
            <input type="checkbox" id="risk_ok">
            <span>${t('我已阅读并了解上述风险，确认执行')}</span>
          </label>
        </div>
        <div class="modal-foot">
          <div class="spacer"></div>
          <button class="btn" id="risk_cancel">${t('取消')}</button>
          <button class="btn danger" id="risk_go" disabled>${countdownText(5)}</button>
        </div>
      </div>`;
    document.body.appendChild(el);

    const go = $('#risk_go', el);
    const chk = $('#risk_ok', el);
    let left = 5;
    const timer = setInterval(() => {
      left -= 1;
      if (left > 0) {
        go.textContent = countdownText(left);
        return;
      }
      clearInterval(timer);
      go.textContent = t('确认执行');
      go.disabled = !chk.checked;
    }, 1000);

    chk.onchange = () => {
      if (left > 0) return;
      go.disabled = !chk.checked;
    };

    const close = (val) => { clearInterval(timer); el.remove(); resolve(val); };
    el.onclick = (ev) => { if (ev.target === el) close(false); };
    $('#risk_cancel', el).onclick = () => close(false);
    go.onclick = () => close(true);
  });
}

/* ---- Agent 生成 / 改进提取器 ---- */
function agentScriptDialog(mode, ext, main) {
  const isGen = mode === 'generate';
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box" style="width:min(680px,94vw)">
      <div class="modal-head">
        <b>${isGen ? t('让 Agent 写一个提取器') : t('让 Agent 改进提取器')}</b>
        ${isGen ? '' : `<span class="mono dim">${esc(ext.id)}</span>`}
      </div>
      <div class="modal-body">
        <div class="formrow">
          <label class="lbl">${t('游戏目录（Agent 要读这里的文件）')}</label>
          <div class="row">
            <input class="field" id="ag_game" style="flex:1" placeholder="例如 D:\\Games\\MyGame"
                   value="${esc((($('#x_game') || {}).value || '').trim())}">
            ${browseBtnHtml('#ag_game', { title: '选择游戏目录' })}
          </div>
        </div>
        <div class="formrow">
          <label class="lbl">${isGen ? t('额外要求（可选）') : t('想改进什么（可选）')}</label>
          <textarea class="field" id="ag_hint" rows="3"
            placeholder="${isGen
              ? '例如：只抽对话，不要物品名；编码是 GBK'
              : '例如：漏了 Map 里的对话；把纯数字过滤掉'}"></textarea>
        </div>
        <div class="notice" style="font-size:12px">
          <div>${isGen
            ? t('Agent 会先画像目录、采样文件内容，再生成 extractor.yaml 与 run.py，然后自动试跑一次并把校验结果给你看。')
            : t('Agent 会看现有脚本、上次运行日志和你写的反馈，生成改进版（旧脚本会备份到 .backup/ 目录），然后自动试跑。')}</div>
          <div style="margin-top:6px">${t('生成的脚本会被限制在「读文件 + 写 JSONL」范围内（禁止 subprocess / socket / eval 等），但仍会以当前用户权限执行。')}</div>
        </div>
        <div id="ag_out"></div>
      </div>
      <div class="modal-foot">
        <span class="dim" id="ag_msg" style="font-size:11.5px"></span>
        <div class="spacer"></div>
        <button class="btn" id="ag_cancel">${t('关闭')}</button>
        <button class="btn primary" id="ag_go">${isGen ? t('开始生成') : t('开始改进')}</button>
      </div>
    </div>`;
  document.body.appendChild(el);

  let aborted = false;
  const close = () => { aborted = true; el.remove(); };
  el.onclick = (ev) => { if (ev.target === el) close(); };
  $('#ag_cancel', el).onclick = close;
  wireBrowseButtons(el);

  const out = $('#ag_out', el);
  const msg = $('#ag_msg', el);

  const renderResult = (r) => {
    const tr = r.trial || {};
    const v = tr.validate || {};
    const st = v.stats || {};
    const wc = tr.writeback_compat || null;
    const wcTotal = wc ? (Number(wc.supported || 0) + Number(wc.unsupported || 0)) : 0;
    const wcTag = wc && wcTotal > 0
      ? (wc.unsupported
          ? `<span class="tag w">${t('可回写')} ${wc.supported}/${wcTotal}（${wc.unsupported} ${t('条不可回写')}）</span>`
          : `<span class="tag ok">${t('100% 可回写')}（${wc.supported}）</span>`)
      : '';
    const usedSkills = r.used_skills || [];
    const skTag = usedSkills.length
      ? `<span class="tag ok">${t('已参考本机技能')}：${esc(usedSkills.map((s) => s.id).join('、'))}</span>`
      : '';
    const sample = (tr.sample || []).map((e) => `<tr>
      <td class="mono" style="font-size:11px">${esc(e.key)}</td>
      <td>${esc(e.original)}</td>
      <td class="dim" style="font-size:11px">${esc(e.context || '')}</td>
    </tr>`).join('');
    out.innerHTML = `
      <div style="margin-top:12px;border-top:1px solid var(--border);padding-top:10px">
        <div class="row" style="gap:8px;margin-bottom:8px">
          <b style="font-size:13px">结果</b>
          <span class="tag ok">${esc(r.extractor.id)}</span>
          ${tr.ok
            ? `<span class="tag ok">提取 ${tr.entries || 0} 条 · ${tr.duration_ms || 0}ms</span>`
            : '<span class="tag w">试跑失败</span>'}
          ${wcTag}
          ${skTag}
          ${st.error_count ? `<span class="tag w">${st.error_count} 错误</span>` : ''}
          ${st.warning_count ? `<span class="tag">${st.warning_count} 警告</span>` : ''}
        </div>
        ${tr.ok ? '' : `<pre class="result" style="color:var(--err)">${esc(tr.error || '')}</pre>`}
        ${wc && wc.unsupported && (wc.unsupported_samples || []).length
          ? `<div class="notice warn" style="font-size:11.5px;margin-top:6px">
               ${t('以下 key 无法被回写引擎识别，建议让 Agent 改用 RFC 6901（/a/0/b）或行号（L行）格式：')}<br>
               <span class="mono">${esc(wc.unsupported_samples.join(' · '))}</span>
             </div>` : ''}
        ${sample ? `<div style="max-height:220px;overflow:auto;margin-top:6px">
          <table><thead><tr><th style="width:36%">key</th><th>原文</th>
            <th style="width:20%">上下文</th></tr></thead><tbody>${sample}</tbody></table>
        </div>` : (tr.ok ? '<div class="dim" style="font-size:12px">这次试跑没有提取到词条</div>' : '')}
        ${tr.ok && tr.job_id
          ? `<div class="row" style="margin-top:8px">
               <button class="btn sm" id="ag_view">查看全部词条</button>
             </div>` : ''}
      </div>`;
    const vb = $('#ag_view', el);
    if (vb) vb.onclick = () => { close(); showExtractionDetail(main, tr.job_id); };
  };

  $('#ag_go', el).onclick = async () => {
    const gameDir = ($('#ag_game', el).value || '').trim();
    if (!gameDir) return toast('先填游戏目录', true);
    const hint = ($('#ag_hint', el).value || '').trim();

    // 生成/改进都要把目录样例发给模型，风险确认里必须写明这一条
    const agreed = await confirmRisk(
      isGen ? { name: 'Agent 生成的脚本', sends_samples: true }
            : { ...(ext || {}), sends_samples: true }
    );
    if (!agreed) return;

    const btn = $('#ag_go', el);
    btn.disabled = true;
    msg.innerHTML = '<span class="dim">已提交…</span>';
    try {
      const url = isGen
        ? '/api/extractors/generate'
        : `/api/extractors/${encodeURIComponent(ext.id)}/improve`;
      const payload = isGen
        ? { game_dir: gameDir, hint, accept_risk: true }
        : { game_dir: gameDir, feedback: hint, accept_risk: true };
      const r = await api('POST', url, payload);
      const jid = r.job.id;

      for (let i = 0; i < 600; i++) {
        if (aborted) return;   // 弹窗已关：立刻停，别空跑 10 分钟
        await new Promise((res) => setTimeout(res, 1000));
        if (aborted) return;
        const j = (await api('GET', `/api/jobs/${jid}`)).job;
        if (j.status === 'done') {
          msg.innerHTML = '<span style="color:var(--ok)">✓ 完成</span>';
          renderResult(j.result || {});
          btn.disabled = false;
          btn.textContent = isGen ? '再生成一个' : '再改一版';
          return;
        }
        if (j.status === 'failed') {
          msg.innerHTML = `<span style="color:var(--err)">✗ ${esc((j.error || '').slice(0, 200))}</span>`;
          out.innerHTML = `<pre class="result" style="color:var(--err);margin-top:10px">${esc(j.error || '')}</pre>`;
          btn.disabled = false;
          return;
        }
        const last = (j.logs || []).slice(-1)[0];
        msg.innerHTML = `<span class="dim">${esc(last ? last.msg : '运行中…')}</span>`;
      }
      msg.innerHTML = '<span style="color:var(--warn)">等待超时，去「提取记录」看结果</span>';
      btn.disabled = false;
    } catch (e) {
      msg.innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
      btn.disabled = false;
    }
  };
}

async function renderExtract(main) {
  const ep = renderEpoch;
  let d;
  try {
    d = await api('GET', '/api/extractors');
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = pageHead('提取', '读取失败') +
      `<div class="card"><span style="color:var(--err)">${esc(e.message)}</span></div>`;
    return;
  }
  const tab = state.extractTab || 'run';
  const list = d.extractors || [];
  if (!list.some((x) => x.id === state.selExtractor)) {
    state.selExtractor = list.length ? list[0].id : '';
  }
  const sel = list.find((x) => x.id === state.selExtractor) || null;
  const jobs = state.extractJobs || [];
  if (ep !== renderEpoch) return;

  main.innerHTML = `
    ${pageHead(
      '提取',
      `${list.length} 个提取器 · ${t('从游戏文件抽词条 → 校验 → 导入平台')}`,
      '<button class="btn primary" id="addExtractor">+ 导入提取器</button>'
    )}
    <div class="subtabs">
      <button data-xtab="run" class="${tab === 'run' ? 'on' : ''}">提取器</button>
      <button data-xtab="jobs" class="${tab === 'jobs' ? 'on' : ''}">提取记录</button>
    </div>
    ${tab === 'run' ? extractRunView(list, sel) : extractJobsView(jobs)}
    <div id="extractOut"></div>`;

  main.querySelectorAll('[data-xtab]').forEach((b) => {
    b.onclick = async () => {
      state.extractTab = b.dataset.xtab;
      if (b.dataset.xtab === 'jobs') await loadExtractJobs();
      renderExtract(main);
    };
  });
  $('#addExtractor').onclick = () => {
    const el = document.createElement('div');
    el.className = 'modal';
    el.innerHTML = `
      <div class="modal-box" style="width:min(580px,94vw)">
        <div class="modal-head"><b>${t('导入提取器')}</b></div>
        <div class="modal-body">
          <div class="formrow">
            <label class="lbl">${t('提取器目录（需含 extractor.yaml 与入口脚本）')}</label>
            <div class="row">
              <input class="field" id="imp_ext_dir" style="flex:1" placeholder="例如 D:\\Tools\\my-extractor">
              ${browseBtnHtml('#imp_ext_dir', { title: '选择提取器目录' })}
            </div>
          </div>
        </div>
        <div class="modal-foot">
          <div class="spacer"></div>
          <button class="btn" id="imp_ext_cancel">${t('取消')}</button>
          <button class="btn primary" id="imp_ext_do">${t('导入')}</button>
        </div>
      </div>`;
    document.body.appendChild(el);
    el.onclick = (ev) => { if (ev.target === el) el.remove(); };
    $('#imp_ext_cancel', el).onclick = () => el.remove();
    wireBrowseButtons(el);
    $('#imp_ext_do', el).onclick = () => {
      const p = ($('#imp_ext_dir', el).value || '').trim();
      if (!p) return toast(t('先填目录路径'), true);
      api('POST', '/api/extractors', { path: p })
        .then(() => { el.remove(); toast('已导入'); renderExtract(main); })
        .catch((e) => toast(e.message, true));
    };
  };

  if (tab === 'run' && sel) bindExtractRun(main, sel);
  if (tab === 'jobs') bindExtractJobs(main);
}

function extractItem(x, sel) {
  return `<button class="mitem ${sel && x.id === sel.id ? 'on' : ''}" data-eid="${esc(x.id)}">
    <span class="mdot ${x.enabled === false ? '' : 'ok'}"></span>
    <span class="mi-main">
      <b>${esc(L(x, 'name'))}</b>
      <span class="mono dim">${esc(x.engine)} · v${esc(x.version)}</span>
    </span>
    ${x.source === 'agent' ? '<span class="tag ok">Agent</span>' : ''}
    ${x.builtin ? '<span class="tag">内置</span>' : ''}
  </button>`;
}

function extractRunView(list, sel) {
  const agentMade = list.filter((x) => x.source === 'agent');
  const others = list.filter((x) => x.source !== 'agent');

  const group = (title, arr, hint) => `
    <div class="navsep" style="padding:10px 4px 4px">${title}（${arr.length}）</div>
    ${arr.length ? arr.map((x) => extractItem(x, sel)).join('')
      : `<div class="dim" style="font-size:11.5px;padding:2px 6px 6px">${hint}</div>`}`;

  return `<div class="msplit">
    <div class="mlist">
      <button class="btn primary" id="agentNew" style="margin-bottom:8px">
        🤖 让 Agent 写一个
      </button>
      ${group('Agent 生成', agentMade, '还没有 —— 点上面按钮，让 Agent 分析游戏目录后自动写')}
      ${group('导入 / 内置', others, '没有导入的脚本')}
    </div>
    <div class="mdetail">${sel ? extractForm(sel) : '<div class="card"><div class="empty">选一个提取器</div></div>'}</div>
  </div>`;
}

function extractForm(x) {
  const args = (x.args || []).map((a) => {
    const isFileArg = a.name === 'rules' || /_file$/i.test(a.name || '');
    const argId = `x_arg_${String(a.name || '').replace(/[^A-Za-z0-9_-]/g, '_')}`;
    const fieldHtml = isFileArg
      ? `<div class="row">
           <input class="field x_arg" id="${esc(argId)}" style="flex:1" data-arg="${esc(a.name)}" value="${esc(a.default || '')}">
           ${browseBtnHtml('#' + argId, { kind: 'file', title: '选择规则文件', exts: a.name === 'rules' ? '.json' : '' })}
         </div>`
      : `<input class="field x_arg" data-arg="${esc(a.name)}" value="${esc(a.default || '')}">`;
    return `
    <div class="formrow">
      <label class="lbl">${esc(L(a, 'label') || a.name)}${(L(a, 'hint')) ? `<span class="dim" style="font-weight:400"> · ${esc(L(a, 'hint'))}</span>` : ''}</label>
      ${fieldHtml}
    </div>`;
  }).join('');

  return `
  <div class="notice warn" style="margin-bottom:12px">
    <b>${t('⚠ 提取器会在本机执行代码')}</b>
    <div style="margin-top:4px">${t('下方脚本以当前用户权限运行，可读写任意文件、访问网络。')}</div>
    <div>${t('只运行你自己写的或来源可信的提取器，执行后果由使用者自行承担。')}</div>
  </div>
  <div class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:10px">
      <div class="row" style="gap:6px">
        <b style="font-size:14px">${esc(L(x, 'name'))}</b>
        <span class="mono dim">${esc(x.id)}</span>
        <span class="tag">${esc(x.engine)}</span>
        ${x.source === 'agent' ? '<span class="tag ok">Agent 生成</span>' : ''}
        ${x.builtin ? '<span class="tag">内置</span>' : ''}
      </div>
      <div class="row">
        <button class="btn sm" id="improveExtractor">🤖 ${t('让 Agent 改进')}</button>
        ${x.builtin ? '' : '<button class="btn danger sm" id="delExtractor">删除</button>'}
      </div>
    </div>
    <div class="muted" style="font-size:12px;margin-bottom:10px">${esc(L(x, 'desc'))}</div>
    ${L(x, 'input_hint') ? `<div class="dim" style="font-size:11.5px;margin-bottom:10px">${esc(isEn() ? 'Input: ' : '输入：')}${esc(L(x, 'input_hint'))}</div>` : ''}

    <div class="formrow">
      <label class="lbl">游戏目录（绝对路径）</label>
      <div class="row">
        <input class="field" id="x_game" style="flex:1" placeholder="例如 D:\\Games\\MyGame" value="${esc(state._extractGameDir || '')}">
        ${browseBtnHtml('#x_game', { title: '选择游戏目录' })}
        <button class="btn" id="x_analyze">分析目录</button>
      </div>
    </div>

    <div class="grid c2">${args}</div>

    <div class="row" style="margin-top:8px">
      <span class="dim" id="x_msg" style="font-size:11.5px"></span>
      <div class="spacer"></div>
      <button class="btn primary" id="x_run">开始提取</button>
    </div>
  </div>
  <div id="x_analyze_out"></div>`;
}

function bindExtractRun(main, x) {
  main.querySelectorAll('.mitem').forEach((b) => {
    b.onclick = () => {
      // 切提取器时把已填的游戏目录带上，别让用户每次重填
      const g = $('#x_game');
      if (g) state._extractGameDir = g.value;
      state.selExtractor = b.dataset.eid;
      renderExtract(main);
    };
  });

  const gameDir = () => ($('#x_game').value || '').trim();
  const options = () => {
    const o = {};
    main.querySelectorAll('.x_arg').forEach((el) => {
      if (el.value.trim()) o[el.dataset.arg] = el.value.trim();
    });
    return o;
  };

  const newBtn = $('#agentNew');
  if (newBtn) newBtn.onclick = () => agentScriptDialog('generate', null, main);

  const impBtn = $('#improveExtractor');
  if (impBtn) impBtn.onclick = () => agentScriptDialog('improve', x, main);
  wireBrowseButtons(main);

  $('#x_analyze').onclick = async () => {
    const out = $('#x_analyze_out');
    if (!gameDir()) return toast('先填游戏目录', true);
    out.innerHTML = '<div class="dim" style="margin-top:10px">分析中…</div>';
    try {
      const r = await api('POST', '/api/extract/analyze', { game_dir: gameDir() });
      const ext = Object.entries(r.by_ext || {})
        .map(([k, v]) => `<span class="tag">${esc(k)} × ${v}</span>`).join(' ');
      const jsSchema = r.json_schema || {};
      const jsPats = jsSchema.patterns || [];
      const schemaHtml = jsPats.length ? `
        <details open style="margin-top:10px">
          <summary style="font-size:12px;cursor:pointer">
            <b>JSON 路径模式探测</b>
            <span class="dim" style="margin-left:6px">扫描 ${jsSchema.scanned_files || 0} 个 JSON · 发现 ${jsSchema.total_patterns || jsPats.length} 种模式</span>
          </summary>
          <div style="max-height:240px;overflow:auto;margin-top:6px">
            <table>
              <thead><tr>
                <th style="width:34%">路径模式</th>
                <th class="num" style="width:60px">条数</th>
                <th class="num" style="width:60px">文件</th>
                <th style="width:86px">判定</th>
                <th>样例</th>
              </tr></thead>
              <tbody>${jsPats.slice(0, 40).map((p) => `<tr>
                <td class="mono" style="font-size:11px">${esc(p.pattern)}</td>
                <td class="num">${p.count}</td>
                <td class="num">${p.file_count}</td>
                <td>${p.likely_control
                  ? '<span class="tag w">疑似控制键</span>'
                  : '<span class="tag ok">展示文本</span>'}</td>
                <td class="dim" style="font-size:11px">${esc((p.samples || []).slice(0, 2).join(' / '))}</td>
              </tr>`).join('')}</tbody>
            </table>
          </div>
        </details>` : '';
      out.innerHTML = `
        <div class="card" style="margin-top:12px">
          <div class="row" style="gap:8px;margin-bottom:8px">
            <b>目录画像</b>
            <span class="tag ${r.engine_guess === 'unknown' ? 'w' : 'ok'}">
              猜测引擎：${esc(r.engine_guess)}</span>
            <span class="dim" style="font-size:11.5px">${r.files} 个文件${r.truncated ? '（已截断）' : ''}</span>
          </div>
          <div class="row" style="gap:4px;margin-bottom:8px">${ext || '<span class="dim">无扩展名统计</span>'}</div>
          ${(r.markers || []).length ? `<div class="dim" style="font-size:11.5px">命中特征：${r.markers.map(esc).join(' · ')}</div>` : ''}
          ${schemaHtml}
          <details style="margin-top:8px">
            <summary class="dim" style="font-size:11.5px;cursor:pointer">文件样例（${(r.sample || []).length}）</summary>
            <pre class="result">${esc((r.sample || []).join('\n'))}</pre>
          </details>
        </div>`;
    } catch (e) {
      out.innerHTML = `<div style="color:var(--err);margin-top:10px;font-size:12px">${esc(e.message)}</div>`;
    }
  };

  $('#x_run').onclick = async () => {
    if (!gameDir()) return toast('先填游戏目录', true);
    if (state._extractRunning) return toast('已有提取任务在跑，等它结束再提交', true);
    const agreed = await confirmRisk(x);
    if (!agreed) return;
    state._extractRunning = true;
    const runBtn = $('#x_run');
    if (runBtn) { runBtn.disabled = true; runBtn.textContent = '运行中…'; }
    const msg = $('#x_msg');
    msg.innerHTML = '<span class="dim">已提交，跑完自动加载结果…</span>';
    try {
      const r = await api('POST', `/api/extractors/${encodeURIComponent(x.id)}/run`,
        { game_dir: gameDir(), options: options(), accept_risk: true });
      const jid = r.job.id;
      for (let i = 0; i < 400; i++) {
        await new Promise((res) => setTimeout(res, 500));
        const j = await api('GET', `/api/jobs/${jid}`);
        const job = j.job;
        if (job.status === 'done') {
          const jr = job.result || {};
          msg.innerHTML = `<span style="color:var(--ok)">✓ 提取 ${jr.entries || 0} 条（${jr.duration_ms || 0}ms）</span>`;
          toast(`提取完成：${jr.entries || 0} 条`);
          state.extractLastJob = jr.job_id;
          await showExtractionDetail(main, jr.job_id);
          return;
        }
        if (job.status === 'failed') {
          msg.innerHTML = `<span style="color:var(--err)">✗ ${esc(job.error || '失败')}</span>`;
          return;
        }
        msg.innerHTML = `<span class="dim">运行中… ${job.status}</span>`;
      }
      msg.innerHTML = '<span style="color:var(--warn)">等待超时，去「提取记录」看结果</span>';
    } catch (e) {
      msg.innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    } finally {
      // 成功 / 失败 / 400（目录填错）都要解锁并把按钮放回来，
      // 否则用户按提示改好目录后再点，只会一直撞「已有提取任务在跑」。
      state._extractRunning = false;
      if (runBtn) { runBtn.disabled = false; runBtn.textContent = '开始提取'; }
    }
  };

  const del = $('#delExtractor');
  if (del) {
    del.onclick = async () => {
      if (!(await askConfirm(isEn()
        ? `Delete extractor "${L(x, 'name')}"?`
        : `删除提取器「${x.name}」？`))) return;
      try {
        await api('DELETE', `/api/extractors/${encodeURIComponent(x.id)}`);
        toast('已删除');
        renderExtract(main);
      } catch (e) { toast(e.message, true); }
    };
  }
}

async function loadExtractJobs() {
  try {
    const r = await api('GET', '/api/extractions?limit=50');
    state.extractJobs = r.rows || [];
  } catch { state.extractJobs = []; }
}

function confirmDeleteExtractionDialog(title, detail) {
  return new Promise((resolve) => {
    const el = document.createElement('div');
    el.className = 'modal';
    el.innerHTML = `
      <div class="modal-box" style="width:min(480px,92vw)">
        <div class="modal-head" style="color:var(--err)">
          <b>${esc(title)}</b>
        </div>
        <div class="modal-body">
          <div style="font-size:12.5px;line-height:1.6">${esc(detail)}</div>
          <label class="switch" style="margin-top:12px">
            <input type="checkbox" id="dx_with_wb" checked>
            <span>${t('同时删除关联的回写报告、问题明细与本地原地备份')}</span>
          </label>
          <div class="dim" style="font-size:11px;margin-top:6px">
            ${t('提示：这仅删除本软件状态目录中的本地缓存与备份，不会改动游戏目录或 ParaTranz 平台数据。')}
          </div>
        </div>
        <div class="modal-foot">
          <div class="spacer"></div>
          <button class="btn" id="dx_cancel">${t('取消')}</button>
          <button class="btn danger" id="dx_ok">${t('确认删除')}</button>
        </div>
      </div>`;
    document.body.appendChild(el);
    const close = (val) => { el.remove(); resolve(val); };
    el.onclick = (ev) => { if (ev.target === el) close(null); };
    $('#dx_cancel', el).onclick = () => close(null);
    $('#dx_ok', el).onclick = () => close({
      confirmed: true,
      with_writeback: !!$('#dx_with_wb', el).checked,
    });
  });
}

function extractJobsView(jobs) {
  if (!jobs.length) {
    return `<div class="card"><div class="empty">还没有提取记录</div></div>`;
  }
  const totalBytes = jobs.reduce((acc, j) => acc + (Number(j.storage_bytes) || 0), 0);
  const failedCount = jobs.filter((j) => j.status !== 'done').length;
  return `<div class="card tight">
    <div class="row" style="padding:10px 12px;border-bottom:1px solid var(--border);gap:8px;flex-wrap:wrap">
      <span class="dim" style="font-size:12px">
        ${t('共')} <b>${jobs.length}</b> ${t('条记录')}
        ${totalBytes ? ` · ${t('本地占用')} <b>${esc(fmtBytes(totalBytes))}</b>` : ''}
      </span>
      <span class="dim" id="xj_sel_info" style="font-size:11.5px"></span>
      <div class="spacer"></div>
      <button class="btn sm" id="xj_sel_all">${t('全选')}</button>
      <button class="btn sm" id="xj_sel_inv">${t('反选')}</button>
      <button class="btn sm" id="xj_sel_clear" disabled>${t('清空选择')}</button>
      <button class="btn sm danger" id="xj_batch_del" disabled>${t('删除所选')}</button>
      ${failedCount ? `<button class="btn sm" id="xj_clean_failed">${t('清理失败记录')} (${failedCount})</button>` : ''}
      <button class="btn sm" id="xj_refresh">${t('刷新')}</button>
    </div>
    <table>
      <thead><tr>
        <th style="width:28px"><input type="checkbox" id="xj_chk_all" title="${t('全选 / 取消全选')}"></th>
        <th>时间</th><th>提取器</th><th class="num">词条</th>
        <th class="num">${t('占用')}</th><th class="num">耗时</th><th>状态</th><th></th>
      </tr></thead>
      <tbody>
        ${jobs.map((j, idx) => `<tr>
          <td><input type="checkbox" class="xj_chk" data-jid="${esc(j.job_id)}" data-idx="${idx}"></td>
          <td class="mono">${esc(String(j.job_id).slice(0, 15))}</td>
          <td>${esc((j.extractor || {}).name || j.extractor_id)}</td>
          <td class="num">${j.entries || 0}</td>
          <td class="num dim" style="font-size:11.5px">${j.storage_bytes != null ? esc(fmtBytes(j.storage_bytes)) : '—'}</td>
          <td class="num">${j.duration_ms || 0}ms</td>
          <td>${j.status === 'done'
            ? '<span class="status done">完成</span>'
            : `<span class="status failed" title="${esc(j.error || '')}">失败</span>`}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn sm j_view" data-jid="${esc(j.job_id)}">查看</button>
            ${j.status === 'done'
              ? `<button class="btn sm wb_open" data-jid="${esc(j.job_id)}">回写译文</button>`
              : '<button class="btn sm" disabled title="提取未成功，没有可回写的 key">回写译文</button>'}
            <button class="btn sm danger j_del" data-jid="${esc(j.job_id)}">${t('删除')}</button>
          </td>
        </tr>`).join('')}
      </tbody>
    </table>
  </div>`;
}

function bindExtractJobs(main) {
  const chks = Array.from(main.querySelectorAll('.xj_chk'));
  const allChk = $('#xj_chk_all');
  const selAllBtn = $('#xj_sel_all');
  const selInvBtn = $('#xj_sel_inv');
  const selClearBtn = $('#xj_sel_clear');
  const delBatchBtn = $('#xj_batch_del');
  const selInfo = $('#xj_sel_info');
  let lastIdx = -1;

  const syncSel = () => {
    const picked = chks.filter((c) => c.checked).map((c) => c.dataset.jid);
    if (delBatchBtn) delBatchBtn.disabled = picked.length === 0;
    if (selClearBtn) selClearBtn.disabled = picked.length === 0;
    if (selInfo) selInfo.textContent = picked.length ? `${t('已选')} ${picked.length} ${t('条')}` : '';
    if (allChk) {
      allChk.checked = chks.length > 0 && picked.length === chks.length;
      allChk.indeterminate = picked.length > 0 && picked.length < chks.length;
    }
    return picked;
  };

  if (allChk) {
    allChk.onchange = () => {
      chks.forEach((c) => { c.checked = !!allChk.checked; });
      syncSel();
    };
  }
  if (selAllBtn) {
    selAllBtn.onclick = () => {
      chks.forEach((c) => { c.checked = true; });
      syncSel();
    };
  }
  if (selInvBtn) {
    selInvBtn.onclick = () => {
      chks.forEach((c) => { c.checked = !c.checked; });
      syncSel();
    };
  }
  if (selClearBtn) {
    selClearBtn.onclick = () => {
      chks.forEach((c) => { c.checked = false; });
      syncSel();
    };
  }
  chks.forEach((c, idx) => {
    c.onclick = (ev) => {
      if (ev.shiftKey && lastIdx >= 0 && lastIdx !== idx) {
        const lo = Math.min(lastIdx, idx);
        const hi = Math.max(lastIdx, idx);
        for (let i = lo; i <= hi; i += 1) chks[i].checked = c.checked;
      }
      lastIdx = idx;
      syncSel();
    };
  });

  const reloadJobs = async () => {
    await loadExtractJobs();
    renderExtract(main);
  };

  const refBtn = $('#xj_refresh');
  if (refBtn) refBtn.onclick = reloadJobs;

  if (delBatchBtn) {
    delBatchBtn.onclick = async () => {
      const picked = syncSel();
      if (!picked.length) return;
      const ans = await confirmDeleteExtractionDialog(
        t('批量删除提取记录'),
        isEn()
          ? `Delete ${picked.length} selected extraction record(s) from local disk?`
          : `确认从本地磁盘删除选中的 ${picked.length} 条提取记录？`
      );
      if (!ans || !ans.confirmed) return;
      try {
        const r = await api('POST', '/api/extractions/batch-delete', {
          ids: picked,
          with_writeback: ans.with_writeback,
        });
        const freed = fmtBytes(r.freed_bytes || 0);
        const busyNote = (r.skipped_busy && r.skipped_busy.length)
          ? `（${t('跳过运行中')} ${r.skipped_busy.length}）` : '';
        toast(`${t('已删除')} ${r.deleted_count || 0} ${t('条记录')} · ${t('释放')} ${freed}${busyNote}`);
        if (picked.includes(state.wbSel)) state.wbSel = '';
        await reloadJobs();
      } catch (e) { toast(e.message, true); }
    };
  }

  const cleanFailBtn = $('#xj_clean_failed');
  if (cleanFailBtn) {
    cleanFailBtn.onclick = async () => {
      const ans = await confirmDeleteExtractionDialog(
        t('清理失败的提取记录'),
        t('将删除全部状态为「失败」的旧提取记录，释放磁盘空间。')
      );
      if (!ans || !ans.confirmed) return;
      try {
        const r = await api('POST', '/api/extractions/batch-delete', {
          failed_only: true,
          with_writeback: ans.with_writeback,
        });
        toast(`${t('已清理')} ${r.deleted_count || 0} ${t('条失败记录')} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
        await reloadJobs();
      } catch (e) { toast(e.message, true); }
    };
  }

  main.querySelectorAll('.j_view').forEach((b) => {
    b.onclick = () => showExtractionDetail(main, b.dataset.jid);
  });
  // 反向链路：回写是最终产成品，行内按钮直接把人带到「回写」页并选中这条记录
  main.querySelectorAll('.wb_open').forEach((b) => {
    b.onclick = () => {
      state.wbSel = b.dataset.jid;
      switchView('writeback');
    };
  });
  main.querySelectorAll('.j_del').forEach((b) => {
    b.onclick = async () => {
      const jid = b.dataset.jid;
      const ans = await confirmDeleteExtractionDialog(
        t('删除提取记录'),
        isEn()
          ? `Delete extraction record "${jid}" from local disk?`
          : `确认删除本地提取记录「${jid}」？`
      );
      if (!ans || !ans.confirmed) return;
      try {
        const r = await api(
          'DELETE',
          `/api/extractions/${encodeURIComponent(jid)}?with_writeback=${ans.with_writeback ? 'true' : 'false'}`
        );
        toast(`${t('已删除')} ${jid} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
        if (state.wbSel === jid) state.wbSel = '';
        await reloadJobs();
      } catch (e) { toast(e.message, true); }
    };
  });
}

async function showExtractionDetail(main, jid) {
  const out = $('#extractOut') || main;
  out.innerHTML = '<div class="dim" style="margin-top:12px">加载中…</div>';
  try {
    const [detail, report] = await Promise.all([
      api('GET', `/api/extractions/${jid}?limit=80`),
      api('POST', `/api/extractions/${jid}/validate`),
    ]);
    const files = state.files || [];
    const st = report.stats || {};
    const rows = (detail.entries || []).map((e) => `<tr>
      <td class="mono" style="font-size:11px">${esc(e.key)}</td>
      <td>${esc(e.original)}</td>
      <td class="dim" style="font-size:11px">${esc(e.context || '')}</td>
    </tr>`).join('');

    out.innerHTML = `
      <div class="card" style="margin-top:14px">
        <div class="row" style="justify-content:space-between;margin-bottom:10px">
          <div class="row" style="gap:8px">
            <b>提取结果</b>
            <span class="mono dim">${esc(jid)}</span>
            <span class="tag ok">${st.total || 0} 条</span>
            ${st.error_count ? `<span class="tag w">${st.error_count} 错误</span>` : ''}
            ${st.warning_count ? `<span class="tag">${st.warning_count} 警告</span>` : ''}
          </div>
          <div class="row">
            <button class="btn sm" id="x_copy">复制 JSON</button>
            <button class="btn sm" id="x_export_mirror"
                    title="按原游戏目录 1:1 镜像导出为本地 ParaTranz 5 字段 JSON 文件树">1:1 镜像导出</button>
            <button class="btn sm" id="x_import">导入平台</button>
            <button class="btn sm" id="x_upload"
                    title="把这份提取结果上传为平台上的新文件（支持单文件或按原目录 1:1 镜像）">上传为新文件</button>
            <button class="btn sm primary" id="x_sync"
                    title="游戏版本更新或提取器重构后，与平台增/减量对齐、无损迁移译文并可选更新项目版本号">版本同步</button>
            <button class="btn sm" id="x_writeback"
                    title="把平台上已达门槛的译文按这些 key 写回游戏文件">回写译文</button>
            <button class="btn sm danger" id="x_del_job"
                    title="从本地删除这条提取记录以释放空间">${t('删除记录')}</button>
          </div>
        </div>

        ${(report.errors || []).length ? `
          <details open style="margin-bottom:8px">
            <summary style="color:var(--err);font-size:12px;cursor:pointer">
              错误 ${report.errors.length} 条</summary>
            <pre class="result">${esc(report.errors.slice(0, 30)
              .map((e) => `第${e.row}行 ${e.rule}: ${e.msg}${e.key ? ' [' + e.key + ']' : ''}`)
              .join('\n'))}</pre>
          </details>` : ''}
        ${(report.warnings || []).length ? `
          <details style="margin-bottom:8px">
            <summary style="color:var(--warn);font-size:12px;cursor:pointer">
              警告 ${report.warnings.length} 条</summary>
            <pre class="result">${esc(report.warnings.slice(0, 30)
              .map((e) => `第${e.row}行 ${e.rule}: ${e.msg}${e.key ? ' [' + e.key + ']' : ''}`)
              .join('\n'))}</pre>
          </details>` : ''}

        <div style="max-height:420px;overflow:auto">
          <table>
            <thead><tr><th style="width:38%">key</th><th>原文</th>
              <th style="width:20%">上下文</th></tr></thead>
            <tbody>${rows || '<tr><td colspan="3" class="empty">没有词条</td></tr>'}</tbody>
          </table>
        </div>
        <div class="dim" style="font-size:11.5px;margin-top:6px">
          显示前 ${(detail.entries || []).length} / ${detail.total} 条
        </div>
      </div>`;

    $('#x_copy').onclick = async () => {
      try {
        const r = await api('POST', `/api/extractions/${jid}/export`, {});
        await navigator.clipboard.writeText(JSON.stringify(r.items, null, 2));
        toast(`已复制 ${r.count} 条`);
      } catch (e) { toast(e.message, true); }
    };

    const wbBtn = $('#x_writeback');
    if (wbBtn) wbBtn.onclick = () => openWritebackDialog(jid);

    const delJobBtn = $('#x_del_job');
    if (delJobBtn) {
      delJobBtn.onclick = async () => {
        const ans = await confirmDeleteExtractionDialog(
          t('删除提取记录'),
          isEn()
            ? `Delete extraction record "${jid}" from local disk?`
            : `确认删除本地提取记录「${jid}」？`
        );
        if (!ans || !ans.confirmed) return;
        try {
          const r = await api(
            'DELETE',
            `/api/extractions/${encodeURIComponent(jid)}?with_writeback=${ans.with_writeback ? 'true' : 'false'}`
          );
          toast(`${t('已删除')} ${jid} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
          if (state.wbSel === jid) state.wbSel = '';
          out.innerHTML = '';
          await loadExtractJobs();
          if (state.extractTab === 'jobs') renderExtract(main);
        } catch (e) { toast(e.message, true); }
      };
    }

    const syncBtn = $('#x_sync');
    if (syncBtn) syncBtn.onclick = () => openVersionSyncDialog(jid, files);

    const emBtn = $('#x_export_mirror');
    if (emBtn) {
      emBtn.onclick = () => {
        const el = document.createElement('div');
        el.className = 'modal';
        el.innerHTML = `
          <div class="modal-box" style="width:min(620px,94vw)">
            <div class="modal-head"><b>${t('按原目录 1:1 镜像导出')}</b></div>
            <div class="modal-body">
              <div class="formrow"><label class="lbl">${t('导出目录路径')}</label>
                <div class="row">
                  <input class="field" id="em_out" style="flex:1" placeholder="${t('例如 D:\\Work\\MyGame\\02-paratranz\\convert')}">
                  ${browseBtnHtml('#em_out', { title: '选择镜像导出目录' })}
                </div></div>
              <label class="switch"><input type="checkbox" id="em_clean">
                <span>${t('导出前清理目标目录旧 .json')}</span></label>
              <div class="notice" style="font-size:11.5px;margin-top:8px">
                ${t('严格镜像原游戏目录层级，每个源文件独立生成一个 <原文件名>.json（标准 5 字段 ParaTranz 数组，含 context），零词条文件自动跳过。')}
              </div>
            </div>
            <div id="em_preview"></div>
            <div class="modal-foot">
              <span class="dim" id="em_msg" style="font-size:11.5px"></span>
              <div class="spacer"></div>
              <button class="btn" id="em_cancel">${t('取消')}</button>
              <button class="btn" id="em_preview_btn">${t('仅预览')}</button>
              <button class="btn primary" id="em_do">${t('开始导出')}</button>
            </div>
          </div>`;
        document.body.appendChild(el);
        el.onclick = (ev) => { if (ev.target === el) el.remove(); };
        $('#em_cancel', el).onclick = () => el.remove();
        wireBrowseButtons(el);
        const runMirror = async (dry) => {
          const outDir = ($('#em_out', el).value || '').trim();
          if (!outDir) return toast(t('先填导出目录路径'), true);
          const box = $('#em_preview', el);
          box.innerHTML = `<div class="dim" style="font-size:11.5px;margin-top:8px">${dry ? t('生成预览…') : t('导出中…')}</div>`;
          try {
            const r = await api('POST', `/api/extractions/${jid}/export-mirror`, {
              out_dir: outDir,
              clean: $('#em_clean', el).checked,
              dry_run: dry,
            });
            const list = (r.files || []).slice(0, 30).map((f) =>
              `${f.source}  -->  ${f.target}  (${f.entries})`
            ).join('\n');
            box.innerHTML = `
              <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:8px">
                <div class="row" style="gap:8px;margin-bottom:6px">
                  <b style="font-size:12.5px">${dry ? t('预览') : t('导出完成')}</b>
                  <span class="tag ok">${r.file_count} ${t('个文件')}</span>
                  <span class="tag">${r.total_entries} ${t('条词条')}</span>
                  ${r.skipped_ungrouped ? `<span class="tag w">${t('未归类')} ${r.skipped_ungrouped}</span>` : ''}
                </div>
                <pre class="result" style="max-height:200px;overflow:auto">${esc(list || t('没有可导出的文件'))}</pre>
              </div>`;
            if (!dry) toast(`${t('已导出')} ${r.file_count} ${t('个文件')}`);
          } catch (e) {
            box.innerHTML = `<div style="color:var(--err);font-size:11.5px;margin-top:8px">${esc(e.message)}</div>`;
          }
        };
        $('#em_preview_btn', el).onclick = () => runMirror(true);
        $('#em_do', el).onclick = () => runMirror(false);
      };
    }

    // 上传为新文件：支持「单文件合并」与「按原目录 1:1 镜像批量上传」两种布局。
    $('#x_upload').onclick = () => {
      const el = document.createElement('div');
      el.className = 'modal';
      el.innerHTML = `
        <div class="modal-box" style="width:min(620px,94vw)">
          <div class="modal-head"><b>${t('上传为新文件')}</b></div>
          <div class="modal-body">
            <div class="formrow"><label class="lbl">${t('上传布局')}</label>
              <select class="field" id="up_layout">
                <option value="mirror">${t('按原目录 1:1 镜像（推荐，保留 context）')}</option>
                <option value="single">${t('合并为单个 JSON 文件')}</option>
              </select></div>
            <div class="formrow" id="up_name_row" style="display:none"><label class="lbl">${t('文件名（须 .json 结尾）')}</label>
              <input class="field" id="up_name" value="extract-${esc(jid)}.json"></div>
            <div class="formrow"><label class="lbl">${t('目标目录（可选，如 locale/）')}</label>
              <input class="field" id="up_path" placeholder="${t('留空 = 项目根目录')}"></div>
            <label class="switch"><input type="checkbox" id="up_force">
              <span>${t('强制上传（跳过校验错误）')}</span></label>
            <div class="notice" style="font-size:11.5px;margin-top:8px">
              ${t('上传会真的改平台数据、且不可撤回。1:1 镜像模式使用标准 5 字段 ParaTranz JSON 数组上传（保留上下文，已存在文件自动跳过）——务必先点「仅预览」确认。')}
            </div>
          </div>
          <div id="up_preview"></div>
          <div class="modal-foot">
            <span class="dim" id="up_msg" style="font-size:11.5px"></span>
            <div class="spacer"></div>
            <button class="btn" id="up_cancel">${t('取消')}</button>
            <button class="btn" id="up_preview_btn">${t('仅预览')}</button>
            <button class="btn primary" id="up_do">${t('上传')}</button>
          </div>
        </div>`;
      document.body.appendChild(el);
      el.onclick = (ev) => { if (ev.target === el) el.remove(); };
      $('#up_cancel', el).onclick = () => el.remove();
      const syncLayout = () => {
        const isSingle = $('#up_layout', el).value === 'single';
        $('#up_name_row', el).style.display = isSingle ? '' : 'none';
      };
      $('#up_layout', el).onchange = syncLayout;
      syncLayout();
      const payload = () => ({
        layout: $('#up_layout', el).value || 'single',
        filename: $('#up_name', el).value.trim() || 'extract.json',
        path: $('#up_path', el).value.trim(),
        force: $('#up_force', el).checked,
      });

      $('#up_preview_btn', el).onclick = async () => {
        const box = $('#up_preview', el);
        box.innerHTML = `<div class="dim" style="font-size:11.5px;margin-top:8px">${t('生成预览…')}</div>`;
        try {
          const r = await api('POST', `/api/extractions/${jid}/upload`,
            { ...payload(), dry_run: true });
          const fileList = (r.files || []).length
            ? `<pre class="result" style="max-height:130px;overflow:auto;margin-bottom:6px">${esc(
                r.files.slice(0, 30).map((f) => `${f.full_name} (${f.count})`).join('\n')
              )}</pre>` : '';
          box.innerHTML = `
            <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:8px">
              <div class="row" style="gap:8px;margin-bottom:6px">
                <b style="font-size:12.5px">${t('预览')}</b>
                ${r.file_count != null ? `<span class="tag ok">${r.file_count} ${t('个文件')}</span>` : ''}
                <span class="tag ok">${r.count} ${t('条词条')}</span>
                <span class="tag">${r.bytes} ${t('字节')}</span>
                <span class="dim" style="font-size:11px">${t('不会写入平台')}</span>
              </div>
              ${fileList}
              <pre class="result" style="max-height:200px;overflow:auto">${esc((r.preview || []).join('\n'))}</pre>
              <div class="dim" style="font-size:11px;margin-top:4px">${esc(L(r, 'note'))}</div>
            </div>`;
        } catch (e) {
          box.innerHTML = `<div style="color:var(--err);font-size:11.5px;margin-top:8px">${esc(e.message)}</div>`;
        }
      };

      $('#up_do', el).onclick = async (ev) => {
        // 连点会提交两个 job（第二个把第一个的结果覆盖掉，看着像"上传成功但没生效"）
        const btn = ev.currentTarget;
        if (btn.disabled) return;
        btn.disabled = true;
        $('#up_msg', el).textContent = t('上传中…');
        try {
          const r = await api('POST', `/api/extractions/${jid}/upload`, payload());
          el.remove();
          toast(t('已提交上传任务') + ` ${r.job ? r.job.id : ''}`
            + t('，跑完自动加载结果…')
            + ((state.settings || {}).dry_run ? t('（演练模式：只算不写）') : ''));
        } catch (e) {
          btn.disabled = false;
          $('#up_msg', el).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
        }
      };
    };

    $('#x_import').onclick = async () => {
      if (!files.length) {
        toast('先在「文件」页刷新，拿到平台文件列表', true);
        return;
      }
      const opts = files.map((f) =>
        `<option value="${f.id}">${esc(f.name)}</option>`).join('');
      const el = document.createElement('div');
      el.className = 'modal';
      el.innerHTML = `
        <div class="modal-box" style="width:min(520px,92vw)">
          <div class="modal-head"><b>导入到平台文件</b></div>
          <div class="modal-body">
            <div class="formrow"><label class="lbl">目标文件</label>
              <select class="field" id="imp_file">${opts}</select></div>
            <div class="formrow"><label class="lbl">文件名（传给平台）</label>
              <input class="field" id="imp_name" value="extract.json"></div>
            <label class="switch"><input type="checkbox" id="imp_force">
              <span>强制导入（忽略空译文/已人工翻译的保护）</span></label>
            <div class="dim" style="font-size:11.5px;margin-top:8px">
              平台只会创建缺失的 key、更新空译文；已有译文默认不覆盖。
            </div>
          </div>
          <div id="imp_preview"></div>
          <div class="modal-foot">
            <span class="dim" id="imp_msg" style="font-size:11.5px"></span>
            <div class="spacer"></div>
            <button class="btn" id="imp_cancel">取消</button>
            <button class="btn" id="imp_preview_btn">仅预览</button>
            <button class="btn primary" id="imp_do">导入</button>
          </div>
        </div>`;
      document.body.appendChild(el);
      el.onclick = (ev) => { if (ev.target === el) el.remove(); };
      $('#imp_cancel', el).onclick = () => el.remove();
      const payload = () => ({
        file_id: Number($('#imp_file', el).value),
        filename: $('#imp_name', el).value.trim() || 'extract.json',
        force: $('#imp_force', el).checked,
      });

      $('#imp_preview_btn', el).onclick = async () => {
        const box = $('#imp_preview', el);
        box.innerHTML = '<div class="dim" style="font-size:11.5px;margin-top:8px">生成预览…</div>';
        try {
          const r = await api('POST', `/api/extractions/${jid}/import`,
            { ...payload(), dry_run: true });
          const rows = (r.sample || []).map((it) => `<tr>
            <td class="mono" style="font-size:11px">${esc(it.key)}</td>
            <td>${esc(it.original)}</td>
            <td class="dim" style="font-size:11px">${esc(it.context || '')}</td>
          </tr>`).join('');
          const st = (r.report && r.report.stats) || {};
          box.innerHTML = `
            <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:8px">
              <div class="row" style="gap:8px;margin-bottom:6px">
                <b style="font-size:12.5px">预览</b>
                <span class="tag ok">将发送 ${r.count} 条</span>
                <span class="tag">目标文件 #${r.file_id}</span>
                ${st.error_count ? `<span class="tag w">${st.error_count} 错误</span>` : ''}
                <span class="dim" style="font-size:11px">不会写入平台</span>
              </div>
              <div style="max-height:180px;overflow:auto">
                <table><thead><tr><th style="width:36%">key</th><th>原文</th>
                  <th style="width:22%">上下文</th></tr></thead>
                  <tbody>${rows || '<tr><td colspan="3" class="empty">没有词条</td></tr>'}</tbody>
                </table>
              </div>
              ${r.count > (r.sample || []).length
                ? `<div class="dim" style="font-size:11px;margin-top:4px">
                     仅显示前 ${(r.sample || []).length} 条</div>` : ''}
            </div>`;
        } catch (e) {
          box.innerHTML = `<div style="color:var(--err);font-size:11.5px;margin-top:8px">${esc(e.message)}</div>`;
        }
      };

      $('#imp_do', el).onclick = async (ev) => {
        const btn = ev.currentTarget;
        if (btn.disabled) return;   // 同上传：连点会提交两个 job
        btn.disabled = true;
        $('#imp_msg', el).textContent = '导入中…';
        try {
          const r = await api('POST', `/api/extractions/${jid}/import`, payload());
          el.remove();
          // 正式导入只提交 job，取材/校验/写入都在 job 里做一次；
          // 条数由任务结果给出（原先接口返回的 sent 是路由自己算的重复 prep）
          toast(`已提交导入任务 ${r.job ? r.job.id : ''}，跑完自动加载结果…`
            + ((state.settings || {}).dry_run ? '（演练模式：只算不写）' : ''));
        } catch (e) {
          btn.disabled = false;
          $('#imp_msg', el).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
        }
      };
    };
  } catch (e) {
    out.innerHTML = `<div style="color:var(--err);margin-top:12px">${esc(e.message)}</div>`;
  }
}

/* ---- 同步平台高质量译文到本地 FTS5 TM ---- */
function openSyncTmDialog(triggerBtn) {
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box" style="width:min(480px,92vw)">
      <div class="modal-head"><b>${t('从平台同步高质量 TM')}</b></div>
      <div class="modal-body">
        <div class="formrow">
          <label class="lbl">${t('最低同步阶段')}</label>
          <select class="field" id="tm_sync_stage">
            <option value="3" selected>${t('3 已检查及以上（推荐：已检查 + 已审核）')}</option>
            <option value="5">${t('5 仅已审核（最高纯度）')}</option>
            <option value="1">${t('1 含已翻译（全量预热，权重按阶段分层）')}</option>
          </select>
        </div>
        <div class="formrow">
          <label class="lbl">${t('限定目录或文件（可选，逗号分隔）')}</label>
          <input class="field" id="tm_sync_files" placeholder="${t('留空 = 同步全项目')}">
        </div>
        <div class="dim" style="font-size:11.5px;margin-top:6px">
          ${t('仅只读拉取平台译文并写入本地 agent.db 的 FTS5 模糊翻译记忆库，绝不改动平台数据；同步前自动过滤占位符异常译文。')}
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn" id="tm_sync_cancel">${t('取消')}</button>
        <button class="btn primary" id="tm_sync_go">${t('开始同步')}</button>
      </div>
    </div>`;
  document.body.appendChild(el);
  const close = () => el.remove();
  $('#tm_sync_cancel', el).onclick = close;
  el.onclick = (e) => { if (e.target === el) close(); };
  $('#tm_sync_go', el).onclick = async () => {
    const minStage = Number($('#tm_sync_stage', el).value) || 3;
    const filesVal = ($('#tm_sync_files', el).value || '').trim();
    close();
    if (triggerBtn && triggerBtn.disabled) return;
    const oldText = triggerBtn ? triggerBtn.textContent : '';
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = t('同步中…');
    }
    try {
      const payload = { min_stage: minStage };
      if (filesVal) payload.files = filesVal;
      const r = await api('POST', '/api/tm/sync', payload);
      const jobId = r.job_id || (r.job && r.job.id);
      toast(t('已提交同步 TM 任务，等待完成…'));
      if (jobId) {
        for (let i = 0; i < 300; i++) {
          await new Promise((res) => setTimeout(res, 1000));
          const j = (await api('GET', `/api/jobs/${encodeURIComponent(jobId)}`)).job;
          if (j.status === 'done') {
            const res = j.result || {};
            toast(`${t('TM 同步完成')}：${res.stored || 0} ${t('条入库')}（${t('高质')} ${res.tm_verified || 0}）`);
            await refreshAll();
            break;
          }
          if (j.status === 'failed' || j.status === 'cancelled') {
            toast(j.error || t('同步 TM 失败'), true);
            break;
          }
        }
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      if (triggerBtn && triggerBtn.isConnected) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = oldText || t('同步 TM');
      }
    }
  };
}

/* ---- 一键修复平台文件统计进度 ---- */
async function triggerSyncProgress(btn) {
  if (btn && btn.disabled) return;
  const oldText = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = t('修复中…');
  }
  try {
    const r = await api('POST', '/api/files/sync-progress', {});
    const jobId = r.job_id || (r.job && r.job.id);
    toast(t('已提交修复文件进度任务，等待完成…'));
    if (jobId) {
      for (let i = 0; i < 180; i++) {
        await new Promise((res) => setTimeout(res, 1000));
        const j = (await api('GET', `/api/jobs/${encodeURIComponent(jobId)}`)).job;
        if (j.status === 'done') {
          const res = j.result || {};
          toast(`${t('文件进度已修复')}：${res.synced || 0}/${res.total || 0}`);
          await refreshAll();
          if (state.view === 'files') await loadFiles(true);
          break;
        }
        if (j.status === 'failed' || j.status === 'cancelled') {
          toast(j.error || t('修复进度失败'), true);
          break;
        }
      }
    }
  } catch (e) {
    toast(e.message, true);
  } finally {
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.textContent = oldText || t('修复进度');
    }
  }
}

/* ---- 项目版本号维护 & 游戏版本更新增/减量同步 ---- */
function openProjectVersionDialog(proj) {
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box" style="width:min(480px,92vw)">
      <div class="modal-head"><b>${t('维护平台项目版本号')}</b></div>
      <div class="modal-body">
        <div class="formrow"><label class="lbl">${t('兼容的游戏版本（extra.compatible）')}</label>
          <input class="field" id="pv_game" value="${esc(proj.game_version || '')}" placeholder="${t('例如 v1.4.2')}"></div>
        <div class="formrow"><label class="lbl">${t('当前项目版本号（extra.version）')}</label>
          <input class="field" id="pv_proj" value="${esc(proj.project_version || '')}" placeholder="${t('例如 zh-1.4.2-r1')}"></div>
        <div class="dim" style="font-size:11.5px;margin-top:6px">
          ${t('直接同步写入 ParaTranz 项目概览设置，其他项目配置保持不变。')}
        </div>
      </div>
      <div class="modal-foot">
        <span class="dim" id="pv_msg" style="font-size:11.5px"></span>
        <div class="spacer"></div>
        <button class="btn" id="pv_cancel">${t('取消')}</button>
        <button class="btn primary" id="pv_save">${t('保存版本')}</button>
      </div>
    </div>`;
  document.body.appendChild(el);
  el.onclick = (ev) => { if (ev.target === el) el.remove(); };
  $('#pv_cancel', el).onclick = () => el.remove();
  $('#pv_save', el).onclick = async (ev) => {
    const btn = ev.currentTarget;
    if (btn.disabled) return;
    btn.disabled = true;
    $('#pv_msg', el).textContent = t('保存中…');
    try {
      const r = await api('PUT', '/api/project/version', {
        game_version: $('#pv_game', el).value.trim(),
        project_version: $('#pv_proj', el).value.trim(),
      });
      el.remove();
      toast(r.dry_run ? t('演练模式：已预览版本号更新，未写入平台') : t('已更新平台项目版本号'));
      if (!r.dry_run) refreshAll();
    } catch (e) {
      btn.disabled = false;
      $('#pv_msg', el).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };
}

function confirmSyncRisk(summaryText) {
  return new Promise((resolve) => {
    const el = document.createElement('div');
    el.className = 'modal';
    el.innerHTML = `
      <div class="modal-box" style="width:min(540px,92vw)">
        <div class="modal-head" style="color:var(--err)">
          <b>${t('⚠ 减量同步将不可逆删除平台词条或文件')}</b>
        </div>
        <div class="modal-body">
          <div class="notice warn" style="margin-bottom:10px;font-size:12.5px;line-height:1.7">
            <div>${esc(summaryText)}</div>
            <div>${t('执行前系统会自动将受影响词条的既有译文备份到本地 TM，但平台上的删除操作本身不可撤销。')}</div>
          </div>
          <label class="switch" style="margin-top:10px">
            <input type="checkbox" id="sr_ok">
            <span>${t('我已阅读并了解上述风险，确认执行')}</span>
          </label>
        </div>
        <div class="modal-foot">
          <div class="spacer"></div>
          <button class="btn" id="sr_cancel">${t('取消')}</button>
          <button class="btn danger" id="sr_go" disabled>${countdownText(5)}</button>
        </div>
      </div>`;
    document.body.appendChild(el);
    const go = $('#sr_go', el);
    const chk = $('#sr_ok', el);
    let left = 5;
    const timer = setInterval(() => {
      left -= 1;
      if (left > 0) {
        go.textContent = countdownText(left);
        return;
      }
      clearInterval(timer);
      go.textContent = t('确认执行');
      go.disabled = !chk.checked;
    }, 1000);
    chk.onchange = () => { if (left <= 0) go.disabled = !chk.checked; };
    const close = (val) => { clearInterval(timer); el.remove(); resolve(val); };
    el.onclick = (ev) => { if (ev.target === el) close(false); };
    $('#sr_cancel', el).onclick = () => close(false);
    go.onclick = () => close(true);
  });
}

function openVersionSyncDialog(jid, files) {
  const curProj = (state.project && state.project.project) || {};
  const extractDirs = (list) => {
    const dirs = new Set();
    (list || []).forEach((f) => {
      const n = String(f.name || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
      const parts = n.split('/');
      for (let i = 1; i < parts.length; i += 1) {
        dirs.add(parts.slice(0, i).join('/'));
      }
    });
    return Array.from(dirs).sort();
  };
  const fileOpts = (files || []).map((f) => `<option value="${f.id}">${esc(f.name)}</option>`).join('');
  const dirOpts = extractDirs(files).map((d) => `<option value="${esc(d)}"></option>`).join('');
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box" style="width:min(740px,95vw)">
      <div class="modal-head">
        <b>${t('游戏版本更新同步')}</b>
        <span class="mono dim">${esc(jid)}</span>
      </div>
      <div class="modal-body" style="max-height:72vh;overflow:auto">
        <div class="row" style="gap:10px;flex-wrap:wrap">
          <div class="formrow" style="flex:1;min-width:220px"><label class="lbl">${t('同步模式')}</label>
            <select class="field" id="vs_mode">
              <option value="incremental">${t('增量同步（仅新增/更新，不删旧词条）')}</option>
              <option value="sync">${t('全量同步（新增/更新 + 删除消失词条）')}</option>
            </select></div>
          <div class="formrow" style="flex:1;min-width:220px"><label class="lbl">${t('文件布局')}</label>
            <select class="field" id="vs_layout">
              <option value="mirror">${t('按原目录 1:1 镜像（推荐）')}</option>
              <option value="single">${t('单文件对齐（指定平台文件）')}</option>
            </select></div>
        </div>
        <div id="vs_mirror_scope">
          <div class="row" style="gap:10px;flex-wrap:wrap">
            <div class="formrow" style="flex:1;min-width:220px"><label class="lbl">${t('同步范围')}</label>
              <select class="field" id="vs_scope_mode">
                <option value="all">${t('全部目录（含子目录）')}</option>
                <option value="root_only">${t('仅根目录直属文件（不含任何子目录）')}</option>
                <option value="dir_recursive">${t('指定目录（含子目录）')}</option>
                <option value="dir_only">${t('仅指定目录当前层（不含子目录）')}</option>
              </select></div>
            <div class="formrow" id="vs_scope_dir_wrap" style="flex:1;min-width:220px;display:none">
              <label class="lbl">${t('限定范围目录')}</label>
              <input class="field" id="vs_scope_dir" list="vs_scope_dirs" placeholder="${t('例如 data 或 js/addons')}">
              <datalist id="vs_scope_dirs">${dirOpts}</datalist>
            </div>
          </div>
          <div class="row" style="gap:10px;flex-wrap:wrap">
            <div class="formrow" style="flex:1;min-width:220px"><label class="lbl">${t('限定具体文件（可选）')}</label>
              <input class="field" id="vs_only_files" placeholder="${t('留空 = 范围内全部；逗号分隔如 index.html, data/ui.json')}"></div>
            <div class="formrow" id="vs_path_row" style="flex:1;min-width:220px"><label class="lbl">${t('平台目标目录前缀（写入时附加，可选）')}</label>
              <input class="field" id="vs_path" list="vs_scope_dirs" placeholder="${t('留空 = 直接对齐平台根目录')}"></div>
          </div>
          <div class="dim" id="vs_path_hint" style="font-size:11px;margin-bottom:6px;display:none"></div>
        </div>
        <div class="formrow" id="vs_file_row" style="display:none"><label class="lbl">${t('目标平台文件')}</label>
          <select class="field" id="vs_file">${fileOpts || '<option value="">（无文件，请先刷新文件列表）</option>'}</select></div>

        <div class="row" style="gap:10px;flex-wrap:wrap">
          <div class="formrow" style="flex:1;min-width:200px"><label class="lbl">${t('跨 Key 无损译文迁移（重构提取器防丢）')}</label>
            <select class="field" id="vs_mig">
              <option value="cross_file">${t('跨文件精确原文迁移（推荐）')}</option>
              <option value="same_file">${t('仅同文件精确原文迁移')}</option>
              <option value="off">${t('关闭译文迁移')}</option>
            </select></div>
          <div class="formrow" style="flex:1;min-width:160px"><label class="lbl">${t('迁移后词条状态')}</label>
            <select class="field" id="vs_mstage">
              <option value="preserve">${t('保留原阶段（最高已审核）')}</option>
              <option value="translated">${t('统一降为已翻译待校对')}</option>
            </select></div>
          <div class="formrow" style="flex:1;min-width:200px"><label class="lbl">${t('同 Key 原文变更处理')}</label>
            <select class="field" id="vs_opolicy">
              <option value="keep_disputed">${t('保留旧译文并标有疑问（推荐）')}</option>
              <option value="reset_untranslated">${t('清空旧译文重置为未翻译')}</option>
              <option value="keep_untranslated">${t('保留旧译文但重置为未翻译')}</option>
            </select></div>
        </div>

        <div class="row" style="gap:10px;flex-wrap:wrap;margin-top:4px">
          <div class="formrow" style="flex:1;min-width:220px"><label class="lbl">${t('同步后更新游戏版本（可选）')}</label>
            <input class="field" id="vs_gver" value="${esc(curProj.game_version || '')}" placeholder="${t('留空 = 不修改 compatible')}"></div>
          <div class="formrow" style="flex:1;min-width:220px"><label class="lbl">${t('同步后更新项目版本（可选）')}</label>
            <input class="field" id="vs_pver" value="${esc(curProj.project_version || '')}" placeholder="${t('留空 = 不修改 version')}"></div>
        </div>
        <div class="dim" id="vs_ver_hint" style="font-size:11px;margin-bottom:6px"></div>

        <div class="row" style="gap:16px;flex-wrap:wrap;margin-top:4px">
          <label class="switch" id="vs_del_wrap"><input type="checkbox" id="vs_del_files">
            <span style="color:var(--warn)">${t('同时删除新版中已移除的平台文件（危险）')}</span></label>
          <label class="switch"><input type="checkbox" id="vs_force">
            <span>${t('强制同步（跳过提取校验错误）')}</span></label>
        </div>

        <div class="notice" style="font-size:11.5px;margin-top:8px">
          ${t('建议先点「分析差异（仅预览）」核对增删与迁移数量（预览后紧接「开始同步」会自动复用平台快照缓存提速）。所有被删减或变更的旧译文在落盘前都会自动沉淀到本地 TM，且仅当全部文件同步成功时才更新项目版本号。')}
        </div>
        <div id="vs_preview"></div>
      </div>
      <div class="modal-foot">
        <span class="dim" id="vs_msg" style="font-size:11.5px"></span>
        <div class="spacer"></div>
        <button class="btn" id="vs_cancel">${t('取消')}</button>
        <button class="btn" id="vs_preview_btn">${t('分析差异（仅预览）')}</button>
        <button class="btn primary" id="vs_do">${t('开始同步')}</button>
      </div>
    </div>`;
  document.body.appendChild(el);
  el.onclick = (ev) => { if (ev.target === el) el.remove(); };
  $('#vs_cancel', el).onclick = () => el.remove();

  const syncScopeUi = () => {
    const sm = $('#vs_scope_mode', el).value;
    const needDir = sm === 'dir_recursive' || sm === 'dir_only';
    $('#vs_scope_dir_wrap', el).style.display = needDir ? '' : 'none';
  };
  const syncLayout = () => {
    const isSingle = $('#vs_layout', el).value === 'single';
    $('#vs_mirror_scope', el).style.display = isSingle ? 'none' : '';
    $('#vs_file_row', el).style.display = isSingle ? '' : 'none';
    $('#vs_del_wrap', el).style.display = isSingle ? 'none' : '';
    if (!isSingle) syncScopeUi();
  };
  $('#vs_layout', el).onchange = syncLayout;
  $('#vs_scope_mode', el).onchange = syncScopeUi;
  syncLayout();

  // 冷启动兜底：用户未先访问「文件」页时，按需拉取平台文件列表供单文件与目录补全使用
  if (!(files && files.length)) {
    api('GET', '/api/files').then((r) => {
      const list = (r && r.files) || [];
      if (list.length) state.files = list;
      const sel = $('#vs_file', el);
      if (sel && el.isConnected && list.length) {
        sel.innerHTML = list.map((f) => `<option value="${f.id}">${esc(f.name)}</option>`).join('');
      }
      const dl = $('#vs_scope_dirs', el);
      if (dl && el.isConnected && list.length) {
        dl.innerHTML = extractDirs(list).map((d) => `<option value="${esc(d)}"></option>`).join('');
      }
    }).catch(() => {});
  }

  // 自动探测子目录提取对应的平台目录前缀（如提取目录是子目录，但平台文件在 js/core/ 下）
  api('GET', `/api/extractions/${encodeURIComponent(jid)}/sync-hint`).then((hint) => {
    if (!el.isConnected || !hint || !hint.suggested_prefix) return;
    const pathInp = $('#vs_path', el);
    const hintEl = $('#vs_path_hint', el);
    if (pathInp && !pathInp.value.trim()) {
      pathInp.value = hint.suggested_prefix;
      if (hintEl) {
        hintEl.style.display = '';
        hintEl.style.color = 'var(--ok)';
        hintEl.textContent = `${t('已自动匹配平台目录前缀')}「${hint.suggested_prefix}」（${hint.matched}/${hint.total} ${t('个文件与平台既有文件同名；如需同步到其他目录可直接修改或清空')}）`;
      }
    }
  }).catch(() => {});

  const payload = () => {
    const isSingle = $('#vs_layout', el).value === 'single';
    const sm = $('#vs_scope_mode', el).value || 'all';
    let scopeDir = '';
    let includeSubdirs = true;
    if (!isSingle) {
      if (sm === 'root_only') {
        scopeDir = '';
        includeSubdirs = false;
      } else if (sm === 'dir_recursive') {
        scopeDir = $('#vs_scope_dir', el).value.trim();
        includeSubdirs = true;
      } else if (sm === 'dir_only') {
        scopeDir = $('#vs_scope_dir', el).value.trim();
        includeSubdirs = false;
      }
    }
    const onlyFiles = isSingle ? '' : $('#vs_only_files', el).value.trim();
    return {
      mode: $('#vs_mode', el).value || 'incremental',
      layout: $('#vs_layout', el).value || 'mirror',
      path: isSingle ? '' : $('#vs_path', el).value.trim(),
      scope_dir: scopeDir,
      include_subdirs: includeSubdirs,
      only_files: onlyFiles || null,
      file_id: isSingle ? (Number($('#vs_file', el).value) || null) : null,
      migrate_translations: $('#vs_mig', el).value || 'cross_file',
      migrated_stage: $('#vs_mstage', el).value || 'preserve',
      original_change_policy: $('#vs_opolicy', el).value || 'keep_disputed',
      delete_removed_files: isSingle ? false : $('#vs_del_files', el).checked,
      game_version: $('#vs_gver', el).value.trim() || null,
      project_version: $('#vs_pver', el).value.trim() || null,
      force: $('#vs_force', el).checked,
    };
  };

  $('#vs_preview_btn', el).onclick = async (ev) => {
    const pbtn = ev.currentTarget;
    if (pbtn.disabled) return;
    const sm = $('#vs_scope_mode', el).value;
    if ($('#vs_layout', el).value !== 'single' && (sm === 'dir_recursive' || sm === 'dir_only') && !$('#vs_scope_dir', el).value.trim()) {
      toast(t('请填写要限定的目录路径'), true);
      return;
    }
    const box = $('#vs_preview', el);
    pbtn.disabled = true;
    box.innerHTML = `<div class="dim" style="font-size:11.5px;margin-top:8px">${t('正在拉取平台现状并计算差异…')}</div>`;
    try {
      const r = await api('POST', `/api/extractions/${jid}/sync`, { ...payload(), dry_run: true });
      const dv = r.detected_version || {};
      if (dv.version) {
        const gInp = $('#vs_gver', el);
        if (gInp && !gInp.value.trim()) gInp.value = dv.version;
        $('#vs_ver_hint', el).textContent = `${t('从游戏目录探测到版本号：')}${dv.version}（${dv.source || ''}）`;
      }
      const tot = r.totals || {};
      const perf = r.perf || {};
      const stratMap = {
        cache: t('缓存命中'),
        bulk_pages: t('批量并发分页'),
        per_file: t('并发逐文件'),
        none: t('免拉取'),
      };
      const perfBits = [];
      if (perf.elapsed_seconds != null) perfBits.push(`${perf.elapsed_seconds}s`);
      if (perf.fetch_strategy && stratMap[perf.fetch_strategy]) perfBits.push(stratMap[perf.fetch_strategy]);
      if (perf.hash_skipped) perfBits.push(`${t('哈希跳过')} ${perf.hash_skipped}`);
      if (perf.cache_hits) perfBits.push(`${t('缓存')} ${perf.cache_hits}`);
      const flist = (r.files || []).slice(0, 40).map((f) => {
        const act = ({ create: '[新建]', update: '[更新]', remove: '[已移除]', unchanged: '[无变化]' })[f.action] || f.action;
        return `${act} ${f.full_name}  (+${f.added} / 改${f.changed_original} / 失${f.removed} / 迁${f.migrated}${f.ambiguous ? ' / 歧义' + f.ambiguous : ''})`;
      }).join('\n');
      const smp = r.samples || {};
      const migList = (smp.migrated || []).slice(0, 15).map((m) =>
        `${m.file} :: ${m.key}  [${m.source}]  ${m.original}  =>  ${m.translation}`
      ).join('\n');
      const chgList = (smp.changed_originals || []).slice(0, 15).map((c) =>
        `${c.file} :: ${c.key}\n  旧: ${c.old_original}\n  新: ${c.new_original}`
      ).join('\n');
      const ambList = (smp.ambiguous || []).slice(0, 15).map((a) =>
        `${a.file} :: ${a.key}  (${a.original})`
      ).join('\n');

      const warnList = Array.isArray(r.warnings) ? r.warnings.filter(Boolean) : [];
      const sugPref = (r.suggested_prefix && r.suggested_prefix.prefix) || '';
      const curPathVal = ($('#vs_path', el) && $('#vs_path', el).value.trim()) || '';
      const warnHtml = warnList.length
        ? `<div class="notice warn" style="font-size:11.5px;margin-bottom:8px;line-height:1.6">
             ${warnList.map((w) => `<div>${esc(w)}</div>`).join('')}
             ${sugPref && sugPref !== curPathVal
               ? `<div style="margin-top:6px"><button class="btn sm primary" id="vs_apply_sug_pref">${t('改用前缀')} ${esc(sugPref)} ${t('重新分析')}</button></div>`
               : ''}
           </div>`
        : '';

      box.innerHTML = `
        <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:8px">
          ${warnHtml}
          <div class="row" style="gap:6px;flex-wrap:wrap;margin-bottom:6px">
            <b style="font-size:12.5px">${t('差异分析结果')}</b>
            ${perfBits.length ? `<span class="dim" style="font-size:11px">(${esc(perfBits.join(' · '))})</span>` : ''}
            <span class="tag ok">${t('新建文件')} ${tot.files_create || 0}</span>
            <span class="tag">${t('更新文件')} ${tot.files_update || 0}</span>
            <span class="tag ${tot.files_removed ? 'w' : ''}">${t('已移除文件')} ${tot.files_removed || 0}</span>
            <span class="tag ok">${t('新增词条')} ${tot.strings_added || 0}</span>
            <span class="tag ${tot.strings_changed_original ? 'w' : ''}">${t('原文变更')} ${tot.strings_changed_original || 0}</span>
            <span class="tag ${tot.strings_removed ? 'w' : ''}">${t('消失词条')} ${tot.strings_removed || 0}</span>
            <span class="tag ok">${t('无损迁移')} ${tot.strings_migrated || 0}</span>
            ${tot.strings_ambiguous ? `<span class="tag w">${t('歧义跳过')} ${tot.strings_ambiguous}</span>` : ''}
            ${tot.tm_backup_candidates ? `<span class="tag">${t('将入 TM 备份')} ${tot.tm_backup_candidates}</span>` : ''}
            ${r.skipped_out_of_scope_files ? `<span class="tag">${t('范围外跳过')} ${r.skipped_out_of_scope_files}</span>` : ''}
          </div>
          <pre class="result" style="max-height:170px;overflow:auto">${esc(flist || t('没有任何变化'))}</pre>
          ${migList ? `<details style="margin-top:6px"><summary style="font-size:11.5px;cursor:pointer;color:var(--ok)">${t('无损译文迁移样例')} (${(smp.migrated || []).length})</summary><pre class="result" style="max-height:130px;overflow:auto">${esc(migList)}</pre></details>` : ''}
          ${chgList ? `<details style="margin-top:6px"><summary style="font-size:11.5px;cursor:pointer;color:var(--warn)">${t('原文变更样例')} (${(smp.changed_originals || []).length})</summary><pre class="result" style="max-height:130px;overflow:auto">${esc(chgList)}</pre></details>` : ''}
          ${ambList ? `<details style="margin-top:6px"><summary style="font-size:11.5px;cursor:pointer;color:var(--warn)">${t('一原文多译文歧义样例（不自动迁移）')} (${(smp.ambiguous || []).length})</summary><pre class="result" style="max-height:120px;overflow:auto">${esc(ambList)}</pre></details>` : ''}
        </div>`;
      const applySugBtn = $('#vs_apply_sug_pref', box);
      if (applySugBtn && sugPref) {
        applySugBtn.onclick = () => {
          const pathInp = $('#vs_path', el);
          if (pathInp) pathInp.value = sugPref;
          $('#vs_preview_btn', el).click();
        };
      }
    } catch (e) {
      box.innerHTML = `<div style="color:var(--err);font-size:11.5px;margin-top:8px">${esc(e.message)}</div>`;
    } finally {
      if (pbtn.isConnected) pbtn.disabled = false;
    }
  };

  $('#vs_do', el).onclick = async (ev) => {
    const btn = ev.currentTarget;
    if (btn.disabled) return;
    const sm = $('#vs_scope_mode', el).value;
    if ($('#vs_layout', el).value !== 'single' && (sm === 'dir_recursive' || sm === 'dir_only') && !$('#vs_scope_dir', el).value.trim()) {
      toast(t('请填写要限定的目录路径'), true);
      return;
    }
    const p = payload();
    const isDryGlobal = !!(state.settings && state.settings.dry_run);
    let acceptRisk = false;
    if (!isDryGlobal && (p.mode === 'sync' || p.delete_removed_files)) {
      const parts = [];
      if (p.mode === 'sync') parts.push(t('全量同步模式会删除新版中不存在的平台词条'));
      if (p.delete_removed_files) parts.push(t('已勾选删除新版中已移除的平台文件'));
      const ok = await confirmSyncRisk(parts.join('；'));
      if (!ok) return;
      acceptRisk = true;
    }
    btn.disabled = true;
    $('#vs_msg', el).textContent = t('提交同步任务中…');
    try {
      const r = await api('POST', `/api/extractions/${jid}/sync`, { ...p, accept_risk: acceptRisk });
      el.remove();
      toast(t('已提交版本同步任务') + ` ${r.job ? r.job.id : ''}`
        + t('，跑完自动加载结果…')
        + (isDryGlobal ? t('（演练模式：只算不写）') : ''));
    } catch (e) {
      btn.disabled = false;
      $('#vs_msg', el).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };
}

/* ---- 回写：把平台上已达门槛的译文写回游戏文件 ---- */
// 反向链路。in_place 会直接覆盖游戏文件（后端会先备份到
// <state-dir>/writeback/<提取记录 id>/backup-<时间戳>/，同秒重复运行会各占一个目录），
// 危险等级和「执行提取器」同级，所以沿用 confirmRisk 那套做法：
// 醒目警示 + 显式勾选确认 + 5 秒倒计时，倒计时结束前提交按钮禁用。
const WB_STAGES = [
  { v: 1, label: '已翻译' },
  { v: 3, label: '已检查' },
  { v: 5, label: '已审核' },
];
// 回写形式：mirror = 目标目录是一份完整可跑的游戏（未改动文件原样复制），
// patch = 只放被改动的文件（原行为，留着先比对用）。
const WB_MODES = [
  { v: 'mirror', label: '整包镜像（完整可跑）' },
  { v: 'patch', label: '仅改动文件' },
];
const WB_PH_MODES = [
  { v: 'safe', label: '安全放行（默认：与待复核口径对齐，允许无害重复代词省略）' },
  { v: 'strict', label: '严格一致（任何增删/大小写错均拦截）' },
  { v: 'off', label: '关闭占位符拦截' },
];
const WB_DEFAULT_STAGE = 3;
const WB_DEFAULT_MODE = 'mirror';
const WB_DEFAULT_PH_MODE = 'safe';
const WB_COUNTDOWN_SEC = 5;

function wbStageOptions(cur) {
  return WB_STAGES.map(
    (s) => `<option value="${s.v}"${s.v === cur ? ' selected' : ''}>${esc(s.label)}</option>`
  ).join('');
}

function wbModeOptions(cur) {
  return WB_MODES.map((m) => `<option value="${esc(m.v)}"${
    m.v === cur ? ' selected' : ''}>${esc(m.label)}</option>`).join('');
}

function wbPhModeOptions(cur) {
  const val = WB_PH_MODES.some((m) => m.v === cur) ? cur : WB_DEFAULT_PH_MODE;
  return WB_PH_MODES.map((m) => `<option value="${esc(m.v)}"${
    m.v === val ? ' selected' : ''}>${esc(m.label)}</option>`).join('');
}

function wbModeLabel(mode) {
  const hit = WB_MODES.find((m) => m.v === mode);
  return (hit || WB_MODES[0]).label;
}

/* 设置页的回写默认值（拿不到就用兜底） */
function wbDefaults() {
  const s = state.settings || {};
  const mode = WB_MODES.some((m) => m.v === s.writeback_mode)
    ? String(s.writeback_mode) : WB_DEFAULT_MODE;
  const stage = WB_STAGES.some((x) => x.v === Number(s.writeback_min_stage))
    ? Number(s.writeback_min_stage) : WB_DEFAULT_STAGE;
  const ph = WB_PH_MODES.some((m) => m.v === s.writeback_placeholder_mode)
    ? String(s.writeback_placeholder_mode) : WB_DEFAULT_PH_MODE;
  return { out: String(s.writeback_out_dir || '').trim(), mode, stage, ph };
}

function wbReportHtml(r) {
  // 后端落盘的是 {saved_at, report}；契约里写的是裸 report —— 两种都吃
  const wrap = r || {};
  const d = wrap.report || wrap;
  const savedAt = wrap.saved_at ? fmtTime(wrap.saved_at) : '';
  const num = (k) => Number(d[k] || 0);
  const colored = (k, color) =>
    `<td class="num"${num(k) ? ` style="color:${color}"` : ''}>${num(k)}</td>`;
  const errors = d.errors || [];
  const details = d.details || [];
  const mode = String(d.mode || WB_DEFAULT_MODE);
  // 「没写进去」的条数：这些不是 0 就不能说「无错误」，否则整包镜像时
  // 几百条静默没写，界面却看着全绿。
  const notWritten = num('mismatched') + num('missing') + num('unsupported')
    + num('skipped_no_original') + num('skipped_placeholder') + num('failed_files');
  const errTag = errors.length
    ? `<span class="tag w">${errors.length} 处错误</span>`
    : (notWritten
        ? `<span class="tag w">${notWritten} 条没写进去</span>`
        : '<span class="tag ok">无错误</span>');
  return `
    <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:8px">
      <div class="row" style="gap:8px;margin-bottom:6px">
        <b style="font-size:12.5px">回写报告</b>
        <span class="tag ok">${esc(wbModeLabel(mode))}</span>
        ${d.placeholder_mode ? `<span class="tag">${esc(
          ({ strict: '占位符·严格', safe: '占位符·安全放行', off: '占位符·关闭' })[d.placeholder_mode] || d.placeholder_mode
        )}</span>` : ''}
        ${d.dry_run
          ? '<span class="tag w">仅预览 · 未落盘</span>'
          : '<span class="tag ok">已落盘</span>'}
        ${errTag}
        ${savedAt ? `<span class="dim" style="font-size:11px">${esc(savedAt)}</span>` : ''}
        <div class="spacer"></div>
        <button class="btn sm${notWritten || errors.length ? ' primary' : ''}" id="wb_analyze_btn"
                title="让 Agent 只读查阅游戏源码与词条文件，分析未写入原因并给出可审批修复方案">Agent 分析回写报告</button>
        <button class="btn sm" id="wb_clear_report_btn"
                title="${t('仅清除这条记录缓存的回写报告、问题明细与分析报告（不删原地备份）')}">${t('清除报告')}</button>
      </div>
      <table>
        <thead><tr>
          <th class="num">写入</th><th class="num">跳过·空译文</th>
          <th class="num">跳过·门槛</th><th class="num">原文不一致</th>
          <th class="num">缺失</th><th class="num">已复制文件</th><th class="num">写入文件</th>
        </tr></thead>
        <tbody><tr>
          <td class="num">${num('written')}</td>
          <td class="num">${num('skipped_empty')}</td>
          <td class="num">${num('skipped_stage')}</td>
          ${colored('mismatched', 'var(--warn)')}
          ${colored('missing', 'var(--err)')}
          <td class="num">${num('copied')}</td>
          <td class="num">${num('files')}</td>
        </tr></tbody>
      </table>
      <div class="dim" style="font-size:11.5px;margin-top:6px">
        其余没写的：无原文 <b>${num('skipped_no_original')}</b>
        · 平台无此 key <b>${num('skipped_untracked')}</b>
        · 有疑问（校对打回） <b>${num('skipped_disputed')}</b>
        · 占位符拦截 <b>${num('skipped_placeholder')}</b>
        · 格式未支持 <b>${num('unsupported')}</b>
        · 失败文件 <b>${num('failed_files')}</b>
        ${num('special_copied') ? `· 特例文件 <b>${num('special_copied')}</b>` : ''}
        <span style="opacity:.75">（条目数 / 文件数）</span>
      </div>
      <div class="dim" style="font-size:11.5px;margin-top:2px">
        输出目录 <span class="mono">${esc(d.out_dir || '—')}</span>
      </div>
      ${d.backup_dir ? `<div class="dim" style="font-size:11.5px;margin-top:2px">
        备份 <span class="mono">${esc(d.backup_dir)}</span></div>` : ''}
      ${mode === 'mirror' && !d.dry_run ? `
        <div class="dim" style="font-size:11.5px;margin-top:2px">
          整包镜像：输出目录里是一份完整游戏，可直接替换游戏目录
        </div>` : ''}
      ${details.length ? `
        <details style="margin-top:6px">
          <summary style="color:var(--warn);font-size:11.5px;cursor:pointer">
            未写入明细 ${details.length} 条</summary>
          <table>
            <thead><tr><th style="width:80px">类型</th><th style="width:40%">key</th>
              <th>原因</th></tr></thead>
            <tbody>${details.slice(0, 20).map((x) => `<tr>
              <td class="mono" style="font-size:11px">${esc(String((x || {}).kind || ''))}</td>
              <td class="mono" style="font-size:11px">${esc(String((x || {}).key || ''))}</td>
              <td style="font-size:11.5px">${esc(String((x || {}).reason || ''))}</td>
            </tr>`).join('')}</tbody>
          </table>
          ${details.length > 20
            ? `<div class="dim" style="font-size:11px;margin-top:4px">
                 只列前 20 条，其余见任务日志</div>`
            : ''}
        </details>` : ''}
      ${errors.length ? `
        <details style="margin-top:6px">
          <summary style="color:var(--err);font-size:11.5px;cursor:pointer">
            错误 ${errors.length} 条</summary>
          <pre class="result">${esc(errors.slice(0, 20).map((e) =>
            typeof e === 'string' ? e : JSON.stringify(e)).join('\n'))}</pre>
        </details>` : ''}
    </div>`;
}

/* 回写参数区的 HTML：弹窗与「回写」页共用。
   两处 id 相同（#wb_stage/#wb_mode/#wb_out…），但查找全部限定在各自容器里，不冲突。 */
function wbParamsHtml() {
  const def = wbDefaults();
  return `
    <div class="grid c2">
      <div class="formrow">
        <label class="lbl">译文门槛</label>
        <select class="field" id="wb_stage">${wbStageOptions(def.stage)}</select>
      </div>
      <div class="formrow">
        <label class="lbl">回写形式</label>
        <select class="field" id="wb_mode">${wbModeOptions(def.mode)}</select>
        <div class="dim" style="font-size:11px;margin-top:3px" id="wb_modehint"></div>
      </div>
    </div>
    <div class="formrow">
      <label class="lbl">输出目录（可空，这一次有效）</label>
      <div class="row">
        <input class="field" id="wb_out" style="flex:1" value="${esc(def.out)}"
               placeholder="留空 = 游戏目录旁的 &lt;游戏目录&gt;_cn">
        ${browseBtnHtml('#wb_out', { title: '选择回写输出目录' })}
      </div>
    </div>
    <div class="formrow">
      <label class="lbl">静态特例目录（可选：字体 / 汉化图片）</label>
      <div class="row">
        <input class="field" id="wb_special" style="flex:1" value=""
               placeholder="留空不合并；填写后在回写末尾按相对路径覆盖复制">
        ${browseBtnHtml('#wb_special', { title: '选择静态特例目录' })}
      </div>
    </div>
    <label class="switch"><input type="checkbox" id="wb_dry" checked>
      <span>仅预览（不落盘，只出报告）</span></label>
    <div class="grid c2" style="margin-top:8px;align-items:end">
      <div class="formrow" style="margin:0">
        <label class="lbl">占位符校验模式</label>
        <select class="field" id="wb_ph_mode">
          ${wbPhModeOptions(def.ph)}
        </select>
      </div>
      <div class="formrow" style="margin:0;padding-bottom:6px">
        <label class="switch"><input type="checkbox" id="wb_syntax" checked>
          <span>回写后做语法校验</span></label>
      </div>
    </div>
    <label class="switch" style="margin-top:8px">
      <input type="checkbox" id="wb_inplace">
      <span>原地修改游戏文件（危险）</span></label>
    <div id="wb_risk" style="display:none">
      <div class="notice warn" style="margin-top:10px">
        <b>⚠ 会直接覆盖游戏文件</b><br>
        回写会按提取记录里的 key 改写<b>游戏目录中的原始文件</b>。
        覆盖前会自动备份到 <code>&lt;state-dir&gt;/writeback/&lt;提取记录 id&gt;/backup-&lt;时间戳&gt;/</code>，但备份仅用于回滚，
        本工具不对回写结果做任何担保，
        <b style="color:var(--warn)">因原地回写造成的一切后果由使用者自行承担</b>。
      </div>
      <label class="switch" style="margin-top:8px">
        <input type="checkbox" id="wb_ack">
        <span>我已阅读并了解上述风险，确认直接覆盖游戏文件</span></label>
    </div>
    <div class="dim" style="font-size:11.5px;margin-top:8px">
      只动提取记录里出现过的 key；空译文、门槛以下的译文、原文已变（mismatch）的条目都会被跳过。
    </div>
    <div id="wb_msg" style="font-size:11.5px;margin-top:8px;min-height:14px"></div>
    <div id="wb_progress" style="display:none;margin-top:6px">
      <div class="dim" style="font-size:11.5px;margin-bottom:4px">任务日志</div>
      <pre class="result" id="wb_log" style="max-height:170px;overflow:auto;margin:0"></pre>
    </div>
    <div id="wb_report"></div>
    <div id="wb_analysis"></div>`;
}

const WB_ACTION_TYPE_ZH = {
  rerun_writeback: '调整参数重新回写',
  fix_platform_strings: '批量修正平台词条译文',
  enqueue_blocked: '送入本地待复核队列',
  mark_disputed: '标记平台词条为「有疑问」',
};

function wbAnalysisHtml(wrap) {
  const w = wrap || {};
  const a = w.analysis || w;
  if (!a || !a.summary) return '';
  const st = a.stats || {};
  const savedAt = w.saved_at ? fmtTime(w.saved_at) : (a.analyzed_at ? fmtTime(a.analyzed_at) : '');
  const causes = Array.isArray(a.root_causes) ? a.root_causes : [];
  const findings = Array.isArray(a.source_findings) ? a.source_findings : [];
  const files = Array.isArray(a.files_inspected) ? a.files_inspected : [];
  const actions = Array.isArray(a.actions) ? a.actions : [];
  const sevTag = (s) => (s === 'high' ? 'tag w' : (s === 'low' ? 'tag ok' : 'tag'));
  const riskZh = (r) => ({ low: '低风险', medium: '中风险', high: '高风险' }[r] || r || '中风险');
  return `
    <div style="margin-top:12px;border-top:1px solid var(--border);padding-top:10px">
      <div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:6px">
        <b style="font-size:12.5px">${t('Agent 回写诊断报告')}</b>
        ${st.safe_omission_count ? `<span class="tag ok">${t('无害代词省略')} ${st.safe_omission_count}</span>` : ''}
        ${st.unsafe_placeholder_count ? `<span class="tag w">${t('硬占位符问题')} ${st.unsafe_placeholder_count}</span>` : ''}
        ${st.prev_approved_count ? `<span class="tag">${t('曾由待复核放行')} ${st.prev_approved_count}</span>` : ''}
        ${files.length ? `<span class="tag">${t('已查源码/数据文件')} ${files.length}</span>` : ''}
        ${savedAt ? `<span class="dim" style="font-size:11px">${esc(savedAt)}</span>` : ''}
      </div>
      <div class="notice" style="font-size:12px;margin-bottom:8px">${esc(a.summary)}</div>
      ${causes.length ? `
        <details open style="margin-bottom:8px">
          <summary style="font-size:11.5px;cursor:pointer;font-weight:600">${t('根因分析')} (${causes.length})</summary>
          <div style="margin-top:6px;display:flex;flex-direction:column;gap:6px">
            ${causes.map((c) => `
              <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;font-size:12px">
                <div class="row" style="gap:6px;margin-bottom:4px">
                  <b>${esc(c.category || '')}</b>
                  ${c.count != null ? `<span class="tag">${esc(String(c.count))} 条</span>` : ''}
                  <span class="${sevTag(c.severity)}">${esc(riskZh(c.severity))}</span>
                </div>
                <div class="dim" style="font-size:11.5px;line-height:1.5">${esc(c.explanation || '')}</div>
              </div>`).join('')}
          </div>
        </details>` : ''}
      ${findings.length || files.length ? `
        <details style="margin-bottom:8px">
          <summary style="font-size:11.5px;cursor:pointer;font-weight:600">${t('游戏源码与词条查证记录')} (${findings.length})</summary>
          <div style="margin-top:6px;font-size:11.5px;line-height:1.6">
            ${findings.map((f) => `<div style="margin-bottom:4px">
              <span class="mono">${esc(f.file || '')}${f.lines ? ' ' + esc(f.lines) : ''}</span>：${esc(f.finding || '')}
            </div>`).join('')}
            ${files.length ? `<div class="dim" style="margin-top:4px">${t('已读文件：')}<span class="mono">${esc(files.join(', '))}</span></div>` : ''}
          </div>
        </details>` : ''}
      ${actions.length ? `
        <div style="margin-top:8px">
          <div style="font-size:12px;font-weight:600;margin-bottom:6px">${t('建议修复方案（点击后先弹窗确认权限与变更再执行）')}</div>
          <div style="display:flex;flex-direction:column;gap:8px">
            ${actions.map((act, idx) => `
              <div style="padding:9px 11px;border:1px solid var(--border);border-radius:6px">
                <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
                  <b style="font-size:12px">${esc(act.title || act.type)}</b>
                  <span class="${sevTag(act.risk)}">${esc(riskZh(act.risk))}</span>
                  <span class="dim" style="font-size:11px">${esc(WB_ACTION_TYPE_ZH[act.type] || act.type)}</span>
                  <div class="spacer"></div>
                  <button class="btn sm primary" data-wb-apply="${idx}">${t('审查并执行')}</button>
                </div>
                ${act.description ? `<div class="dim" style="font-size:11.5px;margin-top:4px;line-height:1.5">${esc(act.description)}</div>` : ''}
                ${act.impact_summary ? `<div style="font-size:11px;margin-top:3px;color:var(--warn)">${t('影响范围：')}${esc(act.impact_summary)}</div>` : ''}
              </div>`).join('')}
          </div>
        </div>` : `<div class="dim" style="font-size:11.5px">${t('当前无需自动修复操作。')}</div>`}
    </div>`;
}

function confirmWritebackActionDialog(action) {
  return new Promise((resolve) => {
    const p = (action && action.params) || {};
    const needDangerCountdown = action.type === 'rerun_writeback' && !!p.in_place && !p.dry_run;
    let previewText = '';
    if (action.type === 'fix_platform_strings') {
      previewText = (p.edits || []).slice(0, 20).map((ed) =>
        `#${ed.string_id} ${ed.key || ''}\n  原译: ${ed.old_translation || ''}\n  改为: ${ed.new_translation || ''}${ed.reason ? '\n  理由: ' + ed.reason : ''}`
      ).join('\n\n');
    } else if (action.type === 'rerun_writeback') {
      previewText = JSON.stringify(p, null, 2);
    } else if (action.type === 'enqueue_blocked') {
      const ks = p.keys || [];
      previewText = `将送入本地待复核队列 ${ks.length} 条：\n` + ks.slice(0, 25).join('\n');
    } else if (action.type === 'mark_disputed') {
      const sids = p.string_ids || [];
      previewText = `将标为「有疑问」(stage=2) ${sids.length} 条：${sids.slice(0, 40).join(', ')}`;
    }

    const el = document.createElement('div');
    el.className = 'modal';
    el.innerHTML = `
      <div class="modal-box" style="width:min(620px,94vw)">
        <div class="modal-head" style="color:${needDangerCountdown ? 'var(--err)' : 'var(--text)'}">
          <b>${t('⚠ 确认授权执行 Agent 回写修复方案')}</b>
        </div>
        <div class="modal-body" style="max-height:70vh;overflow:auto">
          <div class="notice ${needDangerCountdown ? 'warn' : ''}" style="font-size:12px;line-height:1.65;margin-bottom:10px">
            <div><b>${esc(action.title || '')}</b>（${esc(WB_ACTION_TYPE_ZH[action.type] || action.type)}）</div>
            ${action.description ? `<div style="margin-top:4px">${esc(action.description)}</div>` : ''}
            ${action.impact_summary ? `<div style="margin-top:4px;color:var(--warn)"><b>${t('影响与权限：')}</b>${esc(action.impact_summary)}</div>` : ''}
          </div>
          ${previewText ? `<div class="dim" style="font-size:11.5px;margin-bottom:4px">${t('拟执行参数 / 变更预览')}</div>
            <pre class="result" style="max-height:220px;overflow:auto">${esc(previewText)}</pre>` : ''}
          <label class="switch" style="margin-top:12px">
            <input type="checkbox" id="wba_ok">
            <span>${t('我已审阅上述方案与权限范围，授权系统执行此操作')}</span>
          </label>
        </div>
        <div class="modal-foot">
          <div class="spacer"></div>
          <button class="btn" id="wba_cancel">${t('取消')}</button>
          <button class="btn ${needDangerCountdown ? 'danger' : 'primary'}" id="wba_go" disabled>
            ${needDangerCountdown ? countdownText(5) : t('确认执行')}
          </button>
        </div>
      </div>`;
    document.body.appendChild(el);
    const go = $('#wba_go', el);
    const chk = $('#wba_ok', el);
    let left = needDangerCountdown ? 5 : 0;
    let timer = null;
    if (left > 0) {
      timer = setInterval(() => {
        left -= 1;
        if (left > 0) {
          go.textContent = countdownText(left);
          return;
        }
        clearInterval(timer);
        timer = null;
        go.textContent = t('确认执行');
        go.disabled = !chk.checked;
      }, 1000);
    }
    chk.onchange = () => { if (left <= 0) go.disabled = !chk.checked; };
    const close = (val) => { if (timer) clearInterval(timer); el.remove(); resolve(val); };
    el.onclick = (ev) => { if (ev.target === el) close(null); };
    $('#wba_cancel', el).onclick = () => close(null);
    go.onclick = () => close({ confirm: true, accept_risk: needDangerCountdown });
  });
}

/* 把参数区接起来：倒计时 / 危险确认 / 提交 / 轮询 / 报告。
   opts: { jid, ep, last } —— ep 用来发现「用户切页了」，last 是上次报告（页面先显示）。 */
function wbWire(scope, opts) {
  const o = opts || {};
  const jid = o.jid;
  const ep = o.ep != null ? o.ep : renderEpoch;
  const def = wbDefaults();
  const inEl = (s) => $(s, scope);
  const stage = inEl('#wb_stage');
  const mode = inEl('#wb_mode');
  const modeHint = inEl('#wb_modehint');
  const outDir = inEl('#wb_out');
  const dryRun = inEl('#wb_dry');
  const inPlace = inEl('#wb_inplace');
  const riskBox = inEl('#wb_risk');
  const ack = inEl('#wb_ack');
  const msg = inEl('#wb_msg');
  const prog = inEl('#wb_progress');
  const logPre = inEl('#wb_log');
  const report = inEl('#wb_report');
  const analysisBox = inEl('#wb_analysis');
  const hint = inEl('#wb_hint');
  const defNote = inEl('#wb_defnote');
  const go = inEl('#wb_go');

  let left = 0;          // 倒计时剩余秒数，>0 时禁止提交
  let cdTimer = null;
  let busy = false;
  let stopped = false;
  let currentAnalysis = null;

  // 值 == 设置页默认值时，小字点明「来自设置页」，免得用户以为改这里是永久的
  function syncDefNote() {
    const same = [];
    if ((outDir.value || '').trim() === def.out) same.push('输出目录');
    if (mode.value === def.mode) same.push('回写形式');
    if (Number(stage.value) === def.stage) same.push('门槛');
    defNote.textContent = same.length
      ? `${same.join(' · ')} 来自设置页默认值（改这里只对本次生效）`
      : '';
  }

  function syncModeHint() {
    modeHint.textContent = mode.value === 'mirror'
      ? '未改动的文件原样复制，目标目录可直接替换游戏目录'
      : '只放被改动的文件，适合先比对再合并';
  }

  stage.onchange = syncDefNote;
  mode.onchange = () => { syncModeHint(); syncDefNote(); };
  outDir.oninput = syncDefNote;
  syncModeHint();
  syncDefNote();
  wireBrowseButtons(scope);

  function syncGo() {
    if (busy) {
      go.disabled = true;
      go.textContent = '回写中…';
      return;
    }
    if (inPlace.checked) {
      go.disabled = left > 0 || !ack.checked;
      go.textContent = left > 0 ? `请阅读（${left}s）` : '开始回写（原地）';
    } else {
      go.disabled = false;
      go.textContent = '开始回写';
    }
  }

  function stopCountdown() {
    if (cdTimer) clearInterval(cdTimer);
    cdTimer = null;
    left = 0;
  }

  function startCountdown() {
    stopCountdown();
    left = WB_COUNTDOWN_SEC;
    syncGo();
    cdTimer = setInterval(() => {
      left -= 1;
      if (left <= 0) {
        stopCountdown();
        syncGo();
        return;
      }
      syncGo();
    }, 1000);
  }

  inPlace.onchange = () => {
    const on = !!inPlace.checked;
    riskBox.style.display = on ? '' : 'none';
    ack.checked = false;                 // 每次勾上都要重新确认
    if (on) startCountdown(); else stopCountdown();
    syncGo();
  };
  ack.onchange = () => syncGo();
  syncGo();

  function paintLog(j) {
    const lines = (j.logs || []).slice(-80).map((l) => `[${fmtTime(l.ts)}] ${l.msg}`);
    logPre.textContent = lines.length ? lines.join('\n') : '（等待日志…）';
  }

  async function pollWbJob(jobId) {
    for (let i = 0; i < 900; i++) {
      if (stopped || ep !== renderEpoch) {
        hint.textContent = '轮询已停止（离开页面 / 关闭弹窗）';
        return null;
      }
      await new Promise((res) => setTimeout(res, 1000));
      if (stopped || ep !== renderEpoch) {
        hint.textContent = '轮询已停止（离开页面 / 关闭弹窗）';
        return null;
      }
      const j = (await api('GET', `/api/jobs/${encodeURIComponent(jobId)}`)).job;
      paintLog(j);
      if (j.status === 'done' || j.status === 'failed' || j.status === 'cancelled') {
        return j;
      }
      const lastLine = (j.logs || []).slice(-1)[0];
      hint.textContent = `运行中 · ${lastLine ? lastLine.msg : '…'}`;
    }
    return null;
  }

  function wireAnalysisActions() {
    if (!analysisBox || !currentAnalysis) return;
    const acts = ((currentAnalysis.analysis || currentAnalysis).actions) || [];
    analysisBox.querySelectorAll('[data-wb-apply]').forEach((b) => {
      b.onclick = async () => {
        if (busy || stopped) return;
        const idx = Number(b.dataset.wbApply);
        const act = acts[idx];
        if (!act) return;
        const auth = await confirmWritebackActionDialog(act);
        if (!auth || !auth.confirm) return;
        busy = true;
        syncGo();
        msg.innerHTML = `<span class="dim">${t('正在执行已确认的修复方案…')}</span>`;
        logPre.textContent = '';
        prog.style.display = '';
        try {
          const r = await api('POST', `/api/extractions/${encodeURIComponent(jid)}/writeback/apply`, {
            action_id: act.id,
            action: act,
            confirm: true,
            accept_risk: !!auth.accept_risk,
          });
          const jobId = r.job_id || (r.job && r.job.id);
          const j = jobId ? await pollWbJob(jobId) : null;
          if (j && j.status === 'done') {
            hint.textContent = `完成${j.duration != null ? ` · ${j.duration}s` : ''}`;
            msg.innerHTML = `<span style="color:var(--ok)">${t('修复方案已执行完成')}</span>`;
            await loadReport();
            refreshBlockedBadge();
          } else if (j) {
            msg.innerHTML = `<span style="color:var(--err)">${t('修复执行失败：')}${esc(j.error || '')}</span>`;
          }
        } catch (e) {
          msg.innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
        } finally {
          busy = false;
          if (!stopped) syncGo();
        }
      };
    });
  }

  async function loadAnalysis() {
    if (!analysisBox) return;
    try {
      const a = await api('GET', `/api/extractions/${encodeURIComponent(jid)}/writeback/analysis`);
      if (stopped || ep !== renderEpoch) return;
      currentAnalysis = a;
      analysisBox.innerHTML = wbAnalysisHtml(a);
      wireAnalysisActions();
    } catch {
      currentAnalysis = null;
      analysisBox.innerHTML = '';
    }
  }

  function wireReportButtons() {
    const clearBtn = inEl('#wb_clear_report_btn');
    if (clearBtn) {
      clearBtn.onclick = async () => {
        if (busy || stopped) return;
        if (!(await askConfirm(t('清除这条记录的回写报告与诊断缓存？（保留原地备份）')))) return;
        try {
          const r = await api('DELETE', `/api/extractions/${encodeURIComponent(jid)}/writeback?scope=reports`);
          report.innerHTML = '';
          if (analysisBox) analysisBox.innerHTML = '';
          currentAnalysis = null;
          toast(`${t('已清除回写报告')} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
          if (typeof o.onStorageChanged === 'function') o.onStorageChanged();
        } catch (e) { toast(e.message, true); }
      };
    }
    const ab = inEl('#wb_analyze_btn');
    if (!ab) return;
    ab.onclick = async () => {
      if (busy || stopped) return;
      busy = true;
      syncGo();
      ab.disabled = true;
      msg.innerHTML = `<span class="dim">${t('Agent 正在查阅游戏源码与词条文件并分析拦截原因…')}</span>`;
      logPre.textContent = '';
      prog.style.display = '';
      try {
        const r = await api('POST', `/api/extractions/${encodeURIComponent(jid)}/writeback/analyze`, {});
        const jobId = r.job_id || (r.job && r.job.id);
        const j = jobId ? await pollWbJob(jobId) : null;
        if (j && j.status === 'done') {
          hint.textContent = `分析完成${j.duration != null ? ` · ${j.duration}s` : ''}`;
          msg.innerHTML = `<span style="color:var(--ok)">${t('Agent 分析完成，请审阅下方修复方案')}</span>`;
          await loadAnalysis();
        } else if (j) {
          msg.innerHTML = `<span style="color:var(--err)">${t('分析失败：')}${esc(j.error || '')}</span>`;
        }
      } catch (e) {
        msg.innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
      } finally {
        busy = false;
        if (!stopped) {
          syncGo();
          if (ab.isConnected) ab.disabled = false;
        }
      }
    };
  }

  async function loadReport() {
    try {
      const r = await api('GET',
        `/api/extractions/${encodeURIComponent(jid)}/writeback/last`);
      report.innerHTML = wbReportHtml(r);
      wireReportButtons();
      await loadAnalysis();
    } catch (e) {
      report.innerHTML = `<div class="dim" style="font-size:11.5px;margin-top:8px">
        读不到回写报告：${esc(e.message)}</div>`;
    }
  }

  if (o.last) {
    report.innerHTML = wbReportHtml(o.last);   // 页面进来先给上次结果
    wireReportButtons();
    loadAnalysis();
  }

  go.onclick = async () => {
    if (busy || stopped) return;
    const danger = !!inPlace.checked;
    if (danger && (left > 0 || !ack.checked)) return;   // 双保险，别绕过倒计时
    busy = true;
    syncGo();
    msg.innerHTML = '<span class="dim">已提交，等待任务…</span>';
    report.innerHTML = '';
    if (analysisBox) analysisBox.innerHTML = '';
    logPre.textContent = '';
    prog.style.display = '';
    try {
      const wbBody = {
        min_stage: Number(stage.value) || WB_DEFAULT_STAGE,
        out_dir: (outDir.value || '').trim(),
        mode: mode.value || WB_DEFAULT_MODE,
        in_place: danger,
        accept_risk: danger,          // 危险操作必须显式确认，否则后端 400
        dry_run: !!dryRun.checked,
      };
      const spEl = inEl('#wb_special');
      const spDir = spEl ? (spEl.value || '').trim() : '';
      if (spDir) wbBody.special_dir = spDir;
      const phSel = inEl('#wb_ph_mode');
      const phVal = phSel ? String(phSel.value || def.ph) : def.ph;
      if (phVal !== def.ph) {
        wbBody.check_placeholders = phVal === 'off' ? false : phVal;
      }
      const synEl = inEl('#wb_syntax');
      if (synEl && !synEl.checked) wbBody.syntax_check = false;

      const r = await api('POST',
        `/api/extractions/${encodeURIComponent(jid)}/writeback`, wbBody);
      // 契约是 {job_id}；顺手兼容 {job:{id}}，免得后端两种风格都要改
      const jobId = r.job_id || (r.job && r.job.id);
      if (!jobId) throw new Error('后端没有返回 job_id');
      msg.innerHTML = `<span class="dim">任务 ${esc(jobId)} 运行中…</span>`;

      for (let i = 0; i < 900; i++) {
        if (stopped || ep !== renderEpoch) {
          hint.textContent = '轮询已停止（离开页面 / 关闭弹窗）';
          break;
        }
        await new Promise((res) => setTimeout(res, 1000));
        if (stopped || ep !== renderEpoch) {
          hint.textContent = '轮询已停止（离开页面 / 关闭弹窗）';
          break;
        }
        const j = (await api('GET', `/api/jobs/${encodeURIComponent(jobId)}`)).job;
        paintLog(j);
        if (j.status === 'done') {
          hint.textContent = `完成${j.duration != null ? ` · ${j.duration}s` : ''}`;
          await loadReport();
          break;
        }
        if (j.status === 'failed' || j.status === 'cancelled') {
          msg.innerHTML = `<span style="color:var(--err)">任务${j.status === 'failed'
            ? '失败' : '已取消'}：${esc(j.error || '（无错误信息）')}</span>`;
          await loadReport();
          break;
        }
        const lastLine = (j.logs || []).slice(-1)[0];
        hint.textContent = `运行中 · ${lastLine ? lastLine.msg : '…'}`;
      }
    } catch (e) {
      // 后端 400 的 detail（app.py 走 {"error": ...}，契约写 {"detail": ...}，都显示）
      msg.innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    } finally {
      busy = false;
      if (!stopped) syncGo();
    }
  };

  return {
    stop() {
      stopped = true;
      stopCountdown();
    },
  };
}

function openWritebackDialog(jid) {
  const el = document.createElement('div');
  el.className = 'modal';
  el.id = 'wb_dlg';
  el.innerHTML = `
    <div class="modal-box" style="width:min(660px,94vw)">
      <div class="modal-head">
        <b>回写译文到本地</b>
        <span class="mono dim" style="margin-left:8px;font-size:11px">${esc(jid)}</span>
      </div>
      <div class="modal-body">${wbParamsHtml()}</div>
      <div class="modal-foot">
        <span class="dim" id="wb_defnote" style="font-size:11px"></span>
        <span class="dim" id="wb_hint" style="font-size:11.5px"></span>
        <div class="spacer"></div>
        <button class="btn" id="wb_close">关闭</button>
        <button class="btn primary" id="wb_go">开始回写</button>
      </div>
    </div>`;
  document.body.appendChild(el);

  const ctrl = wbWire(el, { jid, ep: renderEpoch });
  const close = () => { ctrl.stop(); el.remove(); };
  el.onclick = (ev) => { if (ev.target === el) close(); };
  $('#wb_close', el).onclick = close;
}

/* ---- 「回写」页：一级入口，最终产成品在这里出 ---- */
function wbShortDir(p) {
  const parts = String(p || '').split(/[\\/]+/).filter(Boolean);
  return parts.length > 2 ? '…/' + parts.slice(-2).join('/') : String(p || '');
}

// 提取记录 id 形如 20261023-160329-ab12cd，前两段就是时间戳
function wbJobStamp(jobId) {
  const m = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})/.exec(String(jobId || ''));
  return m ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}` : String(jobId || '').slice(0, 15);
}

function wbJobsTable(jobs, sel, storageMap) {
  const cur = sel ? sel.job_id : '';
  const stMap = storageMap || {};
  const totalBytes = jobs.reduce((acc, j) => {
    const wbSt = stMap[j.job_id] || null;
    return acc + (Number(j.storage_bytes) || 0) + (wbSt ? (Number(wbSt.total_bytes) || 0) : 0);
  }, 0);
  return `<div class="card tight" id="wbTable">
    <div class="row" style="padding:10px 12px;border-bottom:1px solid var(--border);gap:8px;flex-wrap:wrap">
      <span class="dim" style="font-size:12px">
        ${t('共')} <b>${jobs.length}</b> ${t('条记录')}
        ${totalBytes ? ` · ${t('本地占用')} <b>${esc(fmtBytes(totalBytes))}</b>` : ''}
      </span>
      <span class="dim" id="wb_j_sel_info" style="font-size:11.5px"></span>
      <div class="spacer"></div>
      <button class="btn sm" id="wb_j_sel_all">${t('全选')}</button>
      <button class="btn sm" id="wb_j_sel_inv">${t('反选')}</button>
      <button class="btn sm" id="wb_j_sel_clear" disabled>${t('清空选择')}</button>
      <button class="btn sm danger" id="wb_j_batch_del" disabled>${t('删除所选')}</button>
    </div>
    <table>
    <thead><tr>
      <th style="width:28px"><input type="checkbox" id="wb_j_chk_all" title="${t('全选 / 取消全选')}"></th>
      <th>记录</th><th>提取器</th><th>游戏目录</th>
      <th class="num">词条</th><th class="num">${t('占用')}</th><th>时间</th><th>状态</th><th></th></tr></thead>
    <tbody>${jobs.map((j, idx) => {
      const wbSt = stMap[j.job_id] || null;
      const extB = Number(j.storage_bytes) || 0;
      const wbB = wbSt ? (Number(wbSt.total_bytes) || 0) : 0;
      const totB = extB + wbB;
      const szTitle = wbSt
        ? `${t('提取')} ${fmtBytes(extB)} + ${t('回写')} ${fmtBytes(wbB)}（${t('备份')} ${wbSt.backup_count || 0}）`
        : `${t('提取')} ${fmtBytes(extB)}`;
      return `<tr>
        <td><input type="checkbox" class="wb_j_chk" data-wb-jid="${esc(j.job_id)}" data-idx="${idx}"></td>
        <td class="mono" style="font-size:11px">${esc(String(j.job_id).slice(0, 15))}</td>
        <td>${esc((j.extractor || {}).name || j.extractor_id || '')}</td>
        <td class="mono dim" style="font-size:11px" title="${esc(j.game_dir)}">${
          esc(wbShortDir(j.game_dir))}</td>
        <td class="num">${j.entries || 0}</td>
        <td class="num dim" style="font-size:11px" title="${esc(szTitle)}">${
          totB ? esc(fmtBytes(totB)) : '—'}${wbSt && wbSt.backup_count ? ` <span class="tag">${t('备份')} ${wbSt.backup_count}</span>` : ''}</td>
        <td class="mono" style="font-size:11.5px">${esc(wbJobStamp(j.job_id))}</td>
        <td>${j.status === 'done'
          ? '<span class="status done">完成</span>'
          : `<span class="status failed" title="${esc(j.error || '')}">失败</span>`}</td>
        <td style="text-align:right;white-space:nowrap">
          <button class="btn sm${j.job_id === cur ? ' primary' : ''}"
            data-jid="${esc(j.job_id)}"
            title="${j.job_id === cur ? '当前正显示这条记录' : '选中并回写这条记录'}">回写</button>
          <button class="btn sm danger" data-del-jid="${esc(j.job_id)}"
            title="${t('删除这条提取记录（可选同时删除关联回写报告与备份）')}">${t('删除')}</button>
        </td>
      </tr>`;
    }).join('')}</tbody>
  </table></div>`;
}

function wbStorageCard(storage) {
  const st = storage || {};
  const items = Array.isArray(st.items) ? st.items : [];
  if (!items.length) return '';
  const totalBytes = Number(st.total_bytes) || 0;
  const backupBytes = Number(st.backup_bytes) || 0;
  const totalBackups = Number(st.total_backups) || 0;
  const orphanCount = Number(st.orphan_count) || 0;
  return `<div class="card" id="wb_storage_card" style="margin-top:14px">
    <div class="row" style="justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
      <div class="row" style="gap:8px;flex-wrap:wrap">
        <b>${t('本地回写存储与原地备份')}</b>
        <span class="tag">${t('共')} ${items.length} ${t('组')}</span>
        <span class="tag">${t('总占用')} ${esc(fmtBytes(totalBytes))}</span>
        ${totalBackups ? `<span class="tag">${t('原地备份')} ${totalBackups} (${esc(fmtBytes(backupBytes))})</span>` : ''}
        ${orphanCount ? `<span class="tag w">${t('孤儿存储')} ${orphanCount}</span>` : ''}
        <span class="dim" id="wb_s_sel_info" style="font-size:11.5px"></span>
      </div>
      <div class="row" style="gap:6px;flex-wrap:wrap">
        <button class="btn sm" id="wb_s_sel_all">${t('全选')}</button>
        <button class="btn sm" id="wb_s_sel_inv">${t('反选')}</button>
        <button class="btn sm" id="wb_s_sel_clear" disabled>${t('清空选择')}</button>
        <button class="btn sm" id="wb_s_batch_reports" disabled>${t('批量清报告')}</button>
        <button class="btn sm" id="wb_s_batch_backups" disabled>${t('批量清备份')}</button>
        <button class="btn sm danger" id="wb_s_batch_del" disabled>${t('批量删除所选')}</button>
        ${orphanCount ? `<button class="btn sm danger" id="wbCleanOrphans">${t('清理孤儿存储')} (${orphanCount})</button>` : ''}
      </div>
    </div>
    <div class="dim" style="font-size:11.5px;margin-bottom:8px">
      ${t('这里管理 .ptz-state/writeback/ 下的回写报告、问题明细、诊断分析与原地覆盖备份；清理后可释放本地硬盘空间，不影响游戏目录与平台。')}
    </div>
    <div style="overflow:auto">
      <table>
        <thead><tr>
          <th style="width:28px"><input type="checkbox" id="wb_s_chk_all" title="${t('全选 / 取消全选')}"></th>
          <th>${t('关联提取记录')}</th>
          <th>${t('内容')}</th>
          <th class="num">${t('报告占用')}</th>
          <th class="num">${t('备份占用')}</th>
          <th class="num">${t('合计')}</th>
          <th></th>
        </tr></thead>
        <tbody>
          ${items.map((it, idx) => {
            const eid = it.extraction_id;
            const tags = [];
            if (!it.extraction_exists) tags.push(`<span class="tag w">${t('孤儿（提取记录已删）')}</span>`);
            if (it.has_report) tags.push(`<span class="tag">${t('报告')}</span>`);
            if (it.has_issues) tags.push(`<span class="tag">${t('明细')}</span>`);
            if (it.has_analysis) tags.push(`<span class="tag">${t('诊断')}</span>`);
            if (it.backup_count) tags.push(`<span class="tag ok">${t('备份')} ×${it.backup_count}</span>`);
            const bList = Array.isArray(it.backups) ? it.backups : [];
            const backupsDetail = bList.length ? `
              <details style="margin-top:4px">
                <summary class="dim" style="font-size:11px;cursor:pointer">${t('展开逐份管理备份')} (${bList.length})</summary>
                <div style="margin-top:4px;display:flex;flex-direction:column;gap:4px">
                  ${bList.map((b) => `<div class="row" style="gap:8px;font-size:11px">
                    <span class="mono">${esc(b.name)}</span>
                    <span class="dim">${b.files || 0} ${t('文件')} · ${esc(fmtBytes(b.size_bytes || 0))}</span>
                    <button class="btn sm danger wb_del_bak"
                      data-eid="${esc(eid)}" data-bname="${esc(b.name)}">${t('删此备份')}</button>
                  </div>`).join('')}
                </div>
              </details>` : '';
            return `<tr>
              <td style="vertical-align:top"><input type="checkbox" class="wb_s_chk" data-wb-eid="${esc(eid)}" data-idx="${idx}"></td>
              <td class="mono" style="font-size:11px;vertical-align:top">${esc(eid)}</td>
              <td style="vertical-align:top"><div class="row" style="gap:4px;flex-wrap:wrap">${tags.join('')}</div>${backupsDetail}</td>
              <td class="num dim" style="font-size:11.5px;vertical-align:top">${it.report_bytes ? esc(fmtBytes(it.report_bytes)) : '—'}</td>
              <td class="num dim" style="font-size:11.5px;vertical-align:top">${it.backup_bytes ? esc(fmtBytes(it.backup_bytes)) : '—'}</td>
              <td class="num" style="font-size:11.5px;vertical-align:top">${esc(fmtBytes(it.total_bytes || 0))}</td>
              <td style="text-align:right;white-space:nowrap;vertical-align:top">
                ${(it.has_report || it.has_issues || it.has_analysis)
                  ? `<button class="btn sm wb_clean_one" data-eid="${esc(eid)}" data-scope="reports">${t('清报告')}</button>` : ''}
                ${it.backup_count
                  ? `<button class="btn sm wb_clean_one" data-eid="${esc(eid)}" data-scope="backups">${t('清备份')}</button>` : ''}
                <button class="btn sm danger wb_clean_one" data-eid="${esc(eid)}" data-scope="all">${t('删除')}</button>
              </td>
            </tr>`;
          }).join('')}
        </tbody>
      </table>
    </div>
  </div>`;
}

function wbPanel(sel) {
  return `<div class="card" id="wb_panel" style="margin-top:14px">
    <div class="row" style="justify-content:space-between;margin-bottom:10px">
      <div class="row" style="gap:8px">
        <b>回写参数</b>
        <span class="mono dim" style="font-size:11px">${esc(sel.job_id)}</span>
        <span class="tag" title="${esc(sel.game_dir)}">${esc(wbShortDir(sel.game_dir))}</span>
        <span class="tag">${esc(String(sel.entries || 0))} 条词条</span>
      </div>
      <span class="dim" style="font-size:11.5px">改这里只影响这一次</span>
    </div>
    ${wbParamsHtml()}
    <div class="row" style="margin-top:12px">
      <button class="btn primary" id="wb_go">开始回写</button>
      <span class="dim" id="wb_defnote" style="font-size:11px"></span>
      <div class="spacer"></div>
      <span class="dim" id="wb_hint" style="font-size:11.5px"></span>
    </div>
  </div>`;
}

async function renderWriteback(main) {
  const ep = renderEpoch;
  if (state._wbStop) { state._wbStop(); state._wbStop = null; }   // 换记录前停掉旧轮询
  let rows;
  let storage = { items: [], total_bytes: 0, backup_bytes: 0, total_backups: 0, orphan_count: 0 };
  try {
    const [extRes, stRes] = await Promise.all([
      api('GET', '/api/extractions?limit=50'),
      api('GET', '/api/writeback/storage').catch(() => ({})),
    ]);
    rows = (extRes && extRes.rows) || [];
    if (stRes && Array.isArray(stRes.items)) storage = stRes;
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = pageHead('回写', '读取提取记录失败') +
      `<div class="card"><span style="color:var(--err)">${esc(e.message)}</span></div>`;
    return;
  }
  if (ep !== renderEpoch) return;

  const storageMap = {};
  (storage.items || []).forEach((it) => { storageMap[it.extraction_id] = it; });

  // 只有「跑成功 + 有游戏目录」的记录能回写（后端也是这么卡）
  const jobs = rows.filter((x) => x.status === 'done' && x.game_dir);
  if (!state.wbSel || !jobs.some((x) => x.job_id === state.wbSel)) {
    state.wbSel = jobs.length ? jobs[0].job_id : '';
  }
  const sel = jobs.find((x) => x.job_id === state.wbSel) || null;

  let last = null;
  if (sel) {
    try {
      last = await api('GET',
        `/api/extractions/${encodeURIComponent(sel.job_id)}/writeback/last`);
    } catch { last = null; }        // 没报告 = 还没回写过，正常
    if (ep !== renderEpoch) return;
  }
  const def = wbDefaults();

  main.innerHTML = `
    ${pageHead('回写', '把平台上确认过的译文按提取记录的 key 写回游戏文件，产出汉化成品',
      '<button class="btn" id="wbRefresh">刷新</button>')}
    <div class="metrics">
      ${metric('可回写记录', jobs.length, { ico: '↺' })}
      ${metric('上次回写', last && last.saved_at ? fmtTime(last.saved_at) : '—',
        { ico: '◷' })}
      ${metric('默认输出目录',
        `<span class="mono" style="font-size:12.5px;font-weight:400">${
          esc(def.out || '<游戏目录>_cn')}</span>`, { ico: '▤' })}
    </div>
    ${jobs.length ? wbJobsTable(jobs, sel, storageMap) : `
      <div class="card"><div class="empty">
        ${t('还没有可回写的提取记录：先去「提取」页扫一遍游戏目录、把词条导入平台，等平台上的译文过了门槛，再回来这里回写成品。')}
        <div style="margin-top:10px">
          <button class="btn" id="wbGoExtract">去提取页</button>
        </div>
      </div></div>`}
    ${sel ? wbPanel(sel) : ''}
    ${wbStorageCard(storage)}`;

  $('#wbRefresh').onclick = () => renderWriteback(main);

  // 绑定本地回写存储与原地备份批量选择与清理按钮（无论是否还有提取记录，孤儿存储都应可清理）
  {
    const sChks = Array.from(main.querySelectorAll('.wb_s_chk'));
    const sAllChk = $('#wb_s_chk_all');
    const sSelAll = $('#wb_s_sel_all');
    const sSelInv = $('#wb_s_sel_inv');
    const sSelClear = $('#wb_s_sel_clear');
    const sBatchReports = $('#wb_s_batch_reports');
    const sBatchBackups = $('#wb_s_batch_backups');
    const sBatchDel = $('#wb_s_batch_del');
    const sSelInfo = $('#wb_s_sel_info');
    let sLastIdx = -1;

    const syncStorageSel = () => {
      const picked = sChks.filter((c) => c.checked).map((c) => c.dataset.wbEid);
      const empty = picked.length === 0;
      if (sSelClear) sSelClear.disabled = empty;
      if (sBatchReports) sBatchReports.disabled = empty;
      if (sBatchBackups) sBatchBackups.disabled = empty;
      if (sBatchDel) sBatchDel.disabled = empty;
      if (sSelInfo) sSelInfo.textContent = picked.length ? `${t('已选')} ${picked.length} ${t('组')}` : '';
      if (sAllChk) {
        sAllChk.checked = sChks.length > 0 && picked.length === sChks.length;
        sAllChk.indeterminate = picked.length > 0 && picked.length < sChks.length;
      }
      return picked;
    };

    if (sAllChk) {
      sAllChk.onchange = () => {
        sChks.forEach((c) => { c.checked = !!sAllChk.checked; });
        syncStorageSel();
      };
    }
    if (sSelAll) sSelAll.onclick = () => { sChks.forEach((c) => { c.checked = true; }); syncStorageSel(); };
    if (sSelInv) sSelInv.onclick = () => { sChks.forEach((c) => { c.checked = !c.checked; }); syncStorageSel(); };
    if (sSelClear) sSelClear.onclick = () => { sChks.forEach((c) => { c.checked = false; }); syncStorageSel(); };
    sChks.forEach((c, idx) => {
      c.onclick = (ev) => {
        if (ev.shiftKey && sLastIdx >= 0 && sLastIdx !== idx) {
          const lo = Math.min(sLastIdx, idx);
          const hi = Math.max(sLastIdx, idx);
          for (let i = lo; i <= hi; i += 1) sChks[i].checked = c.checked;
        }
        sLastIdx = idx;
        syncStorageSel();
      };
    });

    const runBatchStorageClean = async (scope) => {
      const picked = syncStorageSel();
      if (!picked.length) return;
      const msgMap = {
        reports: isEn()
          ? `Clear writeback reports, issues & diagnosis cache for ${picked.length} selected group(s)? (In-place backups will be kept)`
          : `确认批量清除选中的 ${picked.length} 组回写报告、问题明细与诊断缓存？（保留原地备份）`,
        backups: isEn()
          ? `Delete all in-place backups for ${picked.length} selected group(s)? Rollback from these backups will no longer be possible.`
          : `确认批量删除选中的 ${picked.length} 组全部原地覆盖备份？删除后将无法通过这些备份回滚游戏文件。`,
        all: isEn()
          ? `Permanently delete all writeback storage (reports & in-place backups) for ${picked.length} selected group(s)?`
          : `确认批量彻底删除选中的 ${picked.length} 组回写存储（含报告与全部原地备份）？`,
      };
      if (!(await askConfirm(msgMap[scope] || msgMap.all))) return;
      try {
        const r = await api('POST', '/api/writeback/storage/cleanup', { ids: picked, scope });
        const busyNote = (r.skipped_busy && r.skipped_busy.length)
          ? `（${t('跳过运行中')} ${r.skipped_busy.length}）` : '';
        toast(`${t('已清理')} ${r.cleaned_count || 0} ${t('组')} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}${busyNote}`);
        renderWriteback(main);
      } catch (e) { toast(e.message, true); }
    };
    if (sBatchReports) sBatchReports.onclick = () => runBatchStorageClean('reports');
    if (sBatchBackups) sBatchBackups.onclick = () => runBatchStorageClean('backups');
    if (sBatchDel) sBatchDel.onclick = () => runBatchStorageClean('all');
  }

  const cleanOrphansBtn = $('#wbCleanOrphans');
  if (cleanOrphansBtn) {
    cleanOrphansBtn.onclick = async () => {
      if (!(await askConfirm(t('确认清理全部孤儿回写存储（对应提取记录已删除的报告与备份）？')))) return;
      try {
        const r = await api('POST', '/api/writeback/storage/cleanup', { orphans_only: true, scope: 'all' });
        toast(`${t('已清理孤儿存储')} ${r.cleaned_count || 0} ${t('组')} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
        renderWriteback(main);
      } catch (e) { toast(e.message, true); }
    };
  }
  main.querySelectorAll('.wb_clean_one').forEach((b) => {
    b.onclick = async () => {
      const eid = b.dataset.eid;
      const scope = b.dataset.scope || 'all';
      const msgMap = {
        reports: t('确认清除这条记录的回写报告、问题明细与诊断缓存？（保留原地备份）'),
        backups: t('确认删除这条记录的全部原地覆盖备份？删除后将无法通过这些备份回滚游戏文件。'),
        all: t('确认彻底删除这条记录的全部回写存储（含报告与全部原地备份）？'),
      };
      if (!(await askConfirm(`${msgMap[scope] || msgMap.all}\n\n${eid}`))) return;
      try {
        const r = await api('DELETE', `/api/extractions/${encodeURIComponent(eid)}/writeback?scope=${encodeURIComponent(scope)}`);
        toast(`${t('已清理')} ${eid} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
        renderWriteback(main);
      } catch (e) { toast(e.message, true); }
    };
  });
  main.querySelectorAll('.wb_del_bak').forEach((b) => {
    b.onclick = async () => {
      const eid = b.dataset.eid;
      const bname = b.dataset.bname;
      if (!(await askConfirm(isEn()
        ? `Delete in-place backup "${bname}" for ${eid}?`
        : `确认删除原地备份「${bname}」？（删除后不可恢复）`))) return;
      try {
        const r = await api(
          'DELETE',
          `/api/extractions/${encodeURIComponent(eid)}/writeback/backups/${encodeURIComponent(bname)}`
        );
        toast(`${t('已删除备份')} ${bname} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
        renderWriteback(main);
      } catch (e) { toast(e.message, true); }
    };
  });

  if (!jobs.length) {
    $('#wbGoExtract').onclick = () => switchView('extract');
    return;
  }

  // 绑定可回写提取记录表的批量选择与批量删除
  {
    const jChks = Array.from(main.querySelectorAll('.wb_j_chk'));
    const jAllChk = $('#wb_j_chk_all');
    const jSelAll = $('#wb_j_sel_all');
    const jSelInv = $('#wb_j_sel_inv');
    const jSelClear = $('#wb_j_sel_clear');
    const jBatchDel = $('#wb_j_batch_del');
    const jSelInfo = $('#wb_j_sel_info');
    let jLastIdx = -1;

    const syncJobSel = () => {
      const picked = jChks.filter((c) => c.checked).map((c) => c.dataset.wbJid);
      const empty = picked.length === 0;
      if (jSelClear) jSelClear.disabled = empty;
      if (jBatchDel) jBatchDel.disabled = empty;
      if (jSelInfo) jSelInfo.textContent = picked.length ? `${t('已选')} ${picked.length} ${t('条')}` : '';
      if (jAllChk) {
        jAllChk.checked = jChks.length > 0 && picked.length === jChks.length;
        jAllChk.indeterminate = picked.length > 0 && picked.length < jChks.length;
      }
      return picked;
    };

    if (jAllChk) {
      jAllChk.onchange = () => {
        jChks.forEach((c) => { c.checked = !!jAllChk.checked; });
        syncJobSel();
      };
    }
    if (jSelAll) jSelAll.onclick = () => { jChks.forEach((c) => { c.checked = true; }); syncJobSel(); };
    if (jSelInv) jSelInv.onclick = () => { jChks.forEach((c) => { c.checked = !c.checked; }); syncJobSel(); };
    if (jSelClear) jSelClear.onclick = () => { jChks.forEach((c) => { c.checked = false; }); syncJobSel(); };
    jChks.forEach((c, idx) => {
      c.onclick = (ev) => {
        if (ev.shiftKey && jLastIdx >= 0 && jLastIdx !== idx) {
          const lo = Math.min(jLastIdx, idx);
          const hi = Math.max(jLastIdx, idx);
          for (let i = lo; i <= hi; i += 1) jChks[i].checked = c.checked;
        }
        jLastIdx = idx;
        syncJobSel();
      };
    });
    if (jBatchDel) {
      jBatchDel.onclick = async () => {
        const picked = syncJobSel();
        if (!picked.length) return;
        const ans = await confirmDeleteExtractionDialog(
          t('批量删除提取记录'),
          isEn()
            ? `Delete ${picked.length} selected extraction record(s) from local disk?`
            : `确认从本地磁盘删除选中的 ${picked.length} 条提取记录？`
        );
        if (!ans || !ans.confirmed) return;
        try {
          const r = await api('POST', '/api/extractions/batch-delete', {
            ids: picked,
            with_writeback: ans.with_writeback,
          });
          const freed = fmtBytes(r.freed_bytes || 0);
          const busyNote = (r.skipped_busy && r.skipped_busy.length)
            ? `（${t('跳过运行中')} ${r.skipped_busy.length}）` : '';
          toast(`${t('已删除')} ${r.deleted_count || 0} ${t('条记录')} · ${t('释放')} ${freed}${busyNote}`);
          if (picked.includes(state.wbSel)) state.wbSel = '';
          renderWriteback(main);
        } catch (e) { toast(e.message, true); }
      };
    }
  }

  // 记录表用事件委托：点「回写」切记录，点「删除」删记录
  $('#wbTable').onclick = async (ev) => {
    const tgt = ev && ev.target;
    const ds = (tgt && tgt.dataset) || {};
    if (ds.delJid) {
      const delJid = ds.delJid;
      const ans = await confirmDeleteExtractionDialog(
        t('删除提取记录'),
        isEn()
          ? `Delete extraction record "${delJid}" from local disk?`
          : `确认删除本地提取记录「${delJid}」？`
      );
      if (!ans || !ans.confirmed) return undefined;
      try {
        const r = await api(
          'DELETE',
          `/api/extractions/${encodeURIComponent(delJid)}?with_writeback=${ans.with_writeback ? 'true' : 'false'}`
        );
        toast(`${t('已删除')} ${delJid} · ${t('释放')} ${fmtBytes(r.freed_bytes || 0)}`);
        if (state.wbSel === delJid) state.wbSel = '';
        return renderWriteback(main);
      } catch (e) {
        toast(e.message, true);
        return undefined;
      }
    }
    const jid = ds.jid || '';
    if (!jid || jid === state.wbSel) return undefined;
    state.wbSel = jid;
    return renderWriteback(main);
  };

  if (sel) {
    const ctrl = wbWire($('#wb_panel'), {
      jid: sel.job_id,
      ep,
      last,
      onStorageChanged: () => renderWriteback(main),
    });
    state._wbStop = ctrl.stop;
  }
}

/* ================================================================== 提示词 */
async function renderPrompts(main) {
  const ep = renderEpoch;
  let d;
  try {
    d = await api('GET', '/api/prompts');
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = pageHead('提示词', '读取失败') +
      `<div class="card"><span style="color:var(--err)">${esc(e.message)}</span></div>`;
    return;
  }
  if (ep !== renderEpoch) return;   // 切页了就别再往 #main 画
  const tab = state.promptTab || 'translate';
  const p = d.prompts || {};
  const defs = d.defaults || {};
  const customCount = (d.tasks || []).filter((t) => (p[t.id] || '').trim()).length;
  const prefixOn = (p.prefix || '').trim().length > 0;

  main.innerHTML = `
    ${pageHead(
      '提示词',
      `${(d.tasks || []).length} 个环节 · ${customCount} 个已自定义 · 总前置${prefixOn ? '已启用' : '未设置'}`,
      '<button class="btn primary" id="savePrompt">保存</button>'
    )}

    <div class="notice ${prefixOn ? 'safe' : ''}">
      <b>${t('总前置提示词')}</b>
      <div style="margin-top:4px">${t('会注入到所有环节的 system prompt 最前面。')}</div>
      <div>${t('适合放全局约定，例如「本项目是 RPG Maker MV 游戏，控制符必须原样保留」。')}</div>
    </div>
    <div class="card" style="margin-bottom:14px">
      <textarea class="field" id="p_prefix" rows="4"
        placeholder="留空则不注入。例如：本项目为 RPG Maker MV 游戏，\\N[1] 这类控制符必须原样保留。">${esc(p.prefix || '')}</textarea>
      <div class="row" style="margin-top:6px">
        <span class="dim" id="prefixMsg" style="font-size:11.5px"></span>
        <div class="spacer"></div>
        <button class="btn sm" id="resetPrefix">清空</button>
      </div>
    </div>

    <div class="subtabs">
      ${(d.tasks || []).map((t) => `
        <button data-ptab="${esc(t.id)}" class="${tab === t.id ? 'on' : ''}">
          ${esc(L(t, 'label'))}${(p[t.id] || '').trim() ? ' ●' : ''}
        </button>`).join('')}
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <div class="row" style="gap:6px">
          <b>${esc((d.tasks.find((t) => t.id === tab) || {}).label || tab)}</b>
          <span class="mono dim">${esc(tab)}</span>
          ${(p[tab] || '').trim()
            ? '<span class="tag ok">已自定义</span>'
            : '<span class="tag">使用内置默认</span>'}
        </div>
        <div class="row">
          <button class="btn sm" id="fillDefault">填入默认值</button>
          <button class="btn sm" id="resetTask">恢复默认</button>
        </div>
      </div>
      <textarea class="field" id="p_task" rows="14"
        placeholder="${esc((defs[tab] || '').slice(0, 200))}…">${esc(p[tab] || '')}</textarea>
      <div class="dim" style="font-size:11.5px;margin-top:6px">
        留空 = 使用内置默认（下方「填入默认值」可把当前默认内容复制进来再改）。
      </div>
    </div>

    <div class="row" style="margin-top:12px">
      <span class="dim" id="promptMsg" style="font-size:11.5px"></span>
      <div class="spacer"></div>
      <button class="btn" id="resetAll">全部恢复默认</button>
      <button class="btn primary" id="savePrompt2">保存</button>
    </div>`;

  main.querySelectorAll('[data-ptab]').forEach((b) => {
    b.onclick = () => { state.promptTab = b.dataset.ptab; renderPrompts(main); };
  });

  const save = async (extra) => {
    const body = {
      prefix: $('#p_prefix').value,
      [tab]: $('#p_task').value,
      ...(extra || {}),
    };
    try {
      await api('PUT', '/api/prompts', body);
      toast('已保存');
      renderPrompts(main);
    } catch (e) {
      $('#promptMsg').innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    }
  };

  $('#savePrompt').onclick = () => save();
  $('#savePrompt2').onclick = () => save();
  $('#resetPrefix').onclick = async () => {
    $('#p_prefix').value = '';
    await save({ prefix: '' });
  };
  $('#fillDefault').onclick = () => {
    $('#p_task').value = defs[tab] || '';
    toast('已填入默认值，改完记得保存');
  };
  $('#resetTask').onclick = async () => {
    try {
      await api('POST', '/api/prompts/reset', { task: tab });
      toast('已恢复默认');
      renderPrompts(main);
    } catch (e) { toast(e.message, true); }
  };
  $('#resetAll').onclick = async () => {
    if (!(await askConfirm(isEn()
      ? `Reset all ${(d.tasks || []).length} stages and the global prefix to defaults?`
      : `把 ${(d.tasks || []).length} 个环节与总前置全部恢复默认？`))) return;
    try {
      await api('POST', '/api/prompts/reset', {});
      toast('已全部恢复默认');
      renderPrompts(main);
    } catch (e) { toast(e.message, true); }
  };
}

/* ============================================================== 扩展 */
async function openExtContentModal(kind, extId, onChanged) {
  const el = document.createElement('div');
  el.className = 'modal';
  el.innerHTML = `
    <div class="modal-box" style="width:min(760px,95vw)">
      <div class="modal-head">
        <b>${esc(extId)}</b>
        <span class="tag">${esc(kind === 'skill' ? 'SKILL' : t('插件'))}</span>
      </div>
      <div class="modal-body"><div class="empty">${t('读取中…')}</div></div>
      <div class="modal-foot">
        <div class="spacer"></div>
        <button class="btn" id="extDocClose">${t('关闭')}</button>
      </div>
    </div>`;
  document.body.appendChild(el);
  const close = () => el.remove();
  el.onclick = (ev) => { if (ev.target === el) close(); };
  $('#extDocClose', el).onclick = close;

  try {
    const r = await api('GET', `/api/extensions/${encodeURIComponent(kind)}/${encodeURIComponent(extId)}/content`);
    const ext = r.extension || {};
    const files = r.files || {};
    const scripts = files.scripts || [];
    const refs = files.references || [];
    const body = $('.modal-body', el);
    body.innerHTML = `
      <div class="row" style="gap:6px;flex-wrap:wrap;margin-bottom:8px">
        <span class="tag ${ext.source === 'discovered' ? 'ok' : ''}">${ext.source === 'discovered' ? t('动态链接（零拷贝）') : t('已导入副本')}</span>
        ${r.doc_file ? `<span class="tag mono">${esc(r.doc_file)}</span>` : ''}
        ${r.truncated ? `<span class="tag w">${t('已截断预览')}</span>` : ''}
        ${scripts.length ? `<span class="tag">${t('脚本')} ${scripts.length}</span>` : ''}
        ${refs.length ? `<span class="tag">${t('参考')} ${refs.length}</span>` : ''}
      </div>
      <div class="mono dim" style="font-size:11px;word-break:break-all;margin-bottom:6px">
        ${esc(ext.path || '')}
        ${ext.target_path ? `<div style="margin-top:2px">→ ${esc(ext.target_path)}</div>` : ''}
      </div>
      ${(scripts.length || refs.length) ? `
        <div class="dim" style="font-size:11.5px;margin-bottom:8px">
          ${scripts.length ? `<div><b>scripts:</b> <span class="mono">${esc(scripts.join(', '))}</span></div>` : ''}
          ${refs.length ? `<div><b>references:</b> <span class="mono">${esc(refs.join(', '))}</span></div>` : ''}
        </div>` : ''}
      <pre class="result" style="max-height:420px;overflow:auto;white-space:pre-wrap;margin:0">${esc(r.content || t('（无正文内容）'))}</pre>`;
    if (ext.source === 'discovered' && !ext.imported) {
      const foot = $('.modal-foot', el);
      const impBtn = document.createElement('button');
      impBtn.className = 'btn primary';
      impBtn.textContent = t('导入为本地副本');
      impBtn.onclick = async () => {
        try {
          await api('POST', '/api/extensions/install', { kind, ext_id: extId });
          toast(t('已导入为本地副本'));
          close();
          if (typeof onChanged === 'function') onChanged();
        } catch (e) { toast(e.message, true); }
      };
      foot.insertBefore(impBtn, $('#extDocClose', el));
    }
  } catch (e) {
    $('.modal-body', el).innerHTML = `<div style="color:var(--err)">${esc(e.message)}</div>`;
  }
}

async function renderExtensions(main) {
  const ep = renderEpoch;
  main.innerHTML = '<div class="empty">加载中…</div>';
  let d;
  try {
    d = await api('GET', '/api/extensions');
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = pageHead('插件与技能', '读取失败') +
      `<div class="card"><span style="color:var(--err)">${esc(e.message)}</span></div>`;
    return;
  }
  if (ep !== renderEpoch) return;   // 切页了就别再往 #main 画

  const exts = d.extensions || { plugins: [], skills: [], mcp: [] };
  const disc = d.discovered || { plugins: [], skills: [] };
  const cfg = d.config || {
    auto_discover: true,
    inject_discovered_skills: true,
    inject_discovered_plugins: true,
    extra_skill_dirs: [],
    extra_plugin_dirs: [],
    scan_roots: { skills: [], plugins: [] },
  };
  const act = d.active_summary || { skills: 0, plugins: 0 };

  if (!state.extTab) {
    state.extTab = (disc.skills.length || exts.skills.length) ? 'skill' : 'plugin';
  }
  const tab = state.extTab;
  const q = (state.extQuery || '').toLowerCase();
  const matchQ = (x) => !q
    || (x.name || '').toLowerCase().includes(q)
    || (x.id || '').toLowerCase().includes(q)
    || (x.desc || '').toLowerCase().includes(q);

  const MAP = {
    skill: {
      imported: exts.skills || [],
      discovered: disc.skills || [],
      injectOn: !!(cfg.auto_discover && cfg.inject_discovered_skills),
      label: 'SKILL',
      hint: '支持零拷贝动态注入本机 SKILL（Agent 按需读取 SKILL.md），也可按需导入独立副本',
    },
    plugin: {
      imported: exts.plugins || [],
      discovered: disc.plugins || [],
      injectOn: !!(cfg.auto_discover && cfg.inject_discovered_plugins),
      label: '插件',
      hint: '支持探测本机插件元信息与附带技能（metadata.yaml / plugin.json / main.py）并按需注入或导入',
    },
    mcp: {
      imported: exts.mcp || [],
      discovered: [],
      injectOn: false,
      label: 'MCP',
      hint: '标准 MCP 配置：command / args / env / enabled',
    },
  };
  const cur = MAP[tab] || MAP.skill;
  const impList = cur.imported.filter(matchQ);
  const discList = cur.discovered.filter(matchQ);

  // 批量选择状态：按当前 tab 维护已选键 `kind|source|id`
  if (!state.extSel) state.extSel = new Set();
  const selKey = (kind, source, id) => `${kind}|${source}|${id}`;
  const visibleItems = tab === 'mcp'
    ? impList.map((x) => ({ kind: 'mcp', source: 'imported', id: x.id, imported: true, enabled: !!x.enabled }))
    : [
        ...discList
          .filter((x) => !x.imported)
          .map((x) => ({ kind: tab, source: 'discovered', id: x.id, imported: false, enabled: !!x.enabled })),
        ...impList.map((x) => ({ kind: tab, source: 'imported', id: x.id, imported: true, enabled: !!x.enabled })),
      ];
  const validAllKeys = new Set(
    (tab === 'mcp'
      ? cur.imported.map((x) => selKey('mcp', 'imported', x.id))
      : [
          ...cur.discovered.filter((x) => !x.imported).map((x) => selKey(tab, 'discovered', x.id)),
          ...cur.imported.map((x) => selKey(tab, 'imported', x.id)),
        ])
  );
  // 清理已不存在或不属于当前 tab 的旧选择
  Array.from(state.extSel).forEach((k) => {
    if (!validAllKeys.has(k)) state.extSel.delete(k);
  });

  const scanSkills = (cfg.scan_roots && cfg.scan_roots.skills) || [];
  const scanPlugins = (cfg.scan_roots && cfg.scan_roots.plugins) || [];
  const extraSkills = cfg.extra_skill_dirs || [];
  const extraPlugins = cfg.extra_plugin_dirs || [];
  const rootsOpen = !!state._extRootsOpen;

  const rootRow = (kind, p, isExtra) => `
    <div class="ext-root-row">
      <span class="tag">${kind === 'skill' ? 'SKILL' : t('插件')}</span>
      <span class="mono" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(p)}">${esc(p)}</span>
      ${isExtra
        ? `<button class="btn sm danger" data-rm-root="${esc(kind)}|${esc(p)}">${t('移除')}</button>`
        : `<span class="dim" style="font-size:11px">${t('标准路径')}</span>`}
    </div>`;

  const extraSkillSet = new Set(extraSkills);
  const extraPluginSet = new Set(extraPlugins);
  const rootRowsHtml = [
    ...extraSkills.map((p) => rootRow('skill', p, true)),
    ...scanSkills.filter((p) => !extraSkillSet.has(p)).map((p) => rootRow('skill', p, false)),
    ...extraPlugins.map((p) => rootRow('plugin', p, true)),
    ...scanPlugins.filter((p) => !extraPluginSet.has(p)).map((p) => rootRow('plugin', p, false)),
  ].join('');

  main.innerHTML = `
    ${pageHead(
      '插件与技能',
      `${t('Agent 已动态注入')}：SKILL ${act.skills} · ${t('插件')} ${act.plugins} · ${t('本机探测')} ${disc.skills.length + disc.plugins.length} · ${t('已导入')} ${exts.skills.length + exts.plugins.length} · MCP ${exts.mcp.length}`,
      `<button class="btn" id="extRefresh">${t('重新扫描')}</button>
       <button class="btn primary" id="extImport">+ ${t('手动导入')}</button>`
    )}

    <div class="card ext-ctrl">
      <div class="row" style="gap:8px;flex-wrap:wrap">
        <b style="font-size:13px">${t('本机自动探测与动态链接注入')}</b>
        <span class="tag ok">${t('Agent 当前可用')}：${act.skills} SKILL · ${act.plugins} ${t('插件')}</span>
        <span class="dim" style="font-size:11.5px">
          ${t('无需复制导入即可把本机技能/插件轻量目录注入 Agent，由 Agent 按需读取全文调用')}
        </span>
      </div>
      <div class="ext-ctrl-switches">
        <label class="switch">
          <input type="checkbox" id="cfg_auto_disc" ${cfg.auto_discover ? 'checked' : ''}>
          <span>${t('自动探测本机插件与技能')}</span>
        </label>
        <label class="switch">
          <input type="checkbox" id="cfg_inj_skill" ${cfg.inject_discovered_skills ? 'checked' : ''} ${cfg.auto_discover ? '' : 'disabled'}>
          <span>${t('直接动态注入本机 SKILL（不导入）')}</span>
        </label>
        <label class="switch">
          <input type="checkbox" id="cfg_inj_plugin" ${cfg.inject_discovered_plugins ? 'checked' : ''} ${cfg.auto_discover ? '' : 'disabled'}>
          <span>${t('直接动态注入本机插件（不导入）')}</span>
        </label>
      </div>
      <details id="extRootsDetails" ${rootsOpen ? 'open' : ''}>
        <summary style="font-size:12px;cursor:pointer;color:var(--muted)">
          ${t('扫描目录管理')}（${scanSkills.length + scanPlugins.length} ${t('个已探测目录')}）
        </summary>
        <div class="ext-roots-list">
          ${rootRowsHtml || `<div class="dim" style="font-size:11.5px">${t('当前未命中任何标准本机目录，可下方添加自定义目录或设置环境变量 PTZ_SKILL_DIRS / PTZ_PLUGIN_DIRS')}</div>`}
        </div>
        <div class="row" style="margin-top:8px">
          <select class="field" id="extDirKind" style="width:130px">
            <option value="skill">${t('SKILL 根目录')}</option>
            <option value="plugin">${t('插件根目录')}</option>
          </select>
          <input class="field" id="extDirPath" style="flex:1"
                 placeholder="${t('添加自定义本机扫描目录（其下子目录为各个技能或插件）')}">
          ${browseBtnHtml('#extDirPath', { title: '选择自定义扫描根目录' })}
          <button class="btn" id="extDirAdd">${t('添加目录')}</button>
        </div>
      </details>
    </div>

    <div class="subtabs">
      ${Object.entries(MAP).map(([k, v]) => {
        const badge = k === 'mcp'
          ? `${v.imported.length}`
          : `${v.discovered.length + v.imported.length}`;
        return `<button data-etab="${k}" class="${tab === k ? 'on' : ''}">${v.label} (${badge})</button>`;
      }).join('')}
    </div>

    <div class="row" style="margin-bottom:10px">
      <span class="dim" style="font-size:12px">${esc(t(cur.hint))}</span>
      <div class="spacer"></div>
      <input class="field" id="extSearch" placeholder="${t('搜索名称、ID 或描述…')}" style="width:220px"
             value="${esc(state.extQuery || '')}">
    </div>

    <div id="extBatchBar" class="ext-batch-bar"></div>
    <div id="extImportBox"></div>

    ${tab !== 'mcp' ? `
      <div class="ext-sec-head">
        <h3>${t('本机自动探测')}（${discList.length}）</h3>
        ${cfg.auto_discover
          ? (cur.injectOn
              ? `<span class="tag ok">${t('动态注入已开启：启用项自动注入 Agent')}</span>`
              : `<span class="tag">${t('未自动注入：可按需点击「导入副本」或在上方开启直接注入')}</span>`)
          : `<span class="tag w">${t('自动探测已关闭')}</span>`}
        ${discList.length ? `
          <div class="spacer"></div>
          <button class="btn sm" data-sec-sel="discovered|all">${t('全选本区')}</button>
          <button class="btn sm" data-sec-sel="discovered|none">${t('取消本区')}</button>` : ''}
      </div>
      <div class="extgrid">
        ${discList.length
          ? discList.map((x) => extCard(x, tab, {
              discovered: true,
              injectOn: cur.injectOn,
              selected: state.extSel.has(selKey(tab, 'discovered', x.id)),
            })).join('')
          : `<div class="empty">${cfg.auto_discover
              ? (q ? t('没有匹配搜索的本机探测项') : t('未在本机扫描目录发现此类扩展'))
              : t('已关闭本机自动探测')}</div>`}
      </div>

      <div class="ext-sec-head" style="margin-top:20px">
        <h3>${t('已导入（本地副本）')}（${impList.length}）</h3>
        <span class="dim" style="font-size:11.5px">${t('存于 .ptz-state/，同 ID 优先于本机探测项')}</span>
        ${impList.length ? `
          <div class="spacer"></div>
          <button class="btn sm" data-sec-sel="imported|all">${t('全选本区')}</button>
          <button class="btn sm" data-sec-sel="imported|none">${t('取消本区')}</button>` : ''}
      </div>
      <div class="extgrid">
        ${impList.length
          ? impList.map((x) => extCard(x, tab, {
              discovered: false,
              injectOn: true,
              selected: state.extSel.has(selKey(tab, 'imported', x.id)),
            })).join('')
          : `<div class="empty">${q ? t('没有匹配搜索的已导入项') : t('尚未导入本地副本（开启上方动态注入即可直接使用本机项，也可按需导入）')}</div>`}
      </div>
    ` : `
      <div class="extgrid">
        ${impList.length
          ? impList.map((x) => extCard(x, tab, {
              discovered: false,
              injectOn: true,
              selected: state.extSel.has(selKey('mcp', 'imported', x.id)),
            })).join('')
          : `<div class="empty">还没有${cur.label}${q ? '匹配搜索' : ''}</div>`}
      </div>
      ${mcpAddForm()}
    `}
  `;

  wireBrowseButtons(main);

  // ---- 批量工具条（原地更新，不重绘列表、不丢滚动位置）
  const parseSelEntries = () => {
    const out = [];
    state.extSel.forEach((k) => {
      const i1 = k.indexOf('|');
      const i2 = k.indexOf('|', i1 + 1);
      if (i1 < 0 || i2 < 0) return;
      const knd = k.slice(0, i1);
      const src = k.slice(i1 + 1, i2);
      const id = k.slice(i2 + 1);
      if (knd === tab && id) out.push({ id, source: src });
    });
    return out;
  };

  const runBatch = async (action, targetItems) => {
    if (!targetItems || !targetItems.length) return toast(t('当前没有可操作的条目'), true);
    if (action === 'remove') {
      const msg = isEn()
        ? `Remove ${targetItems.length} selected ${cur.label} item(s)?`
        : `确定批量移除选中的 ${targetItems.length} 个${cur.label}？（动态链接的本机源文件不会被删除）`;
      if (!(await askConfirm(msg))) return;
    }
    try {
      const r = await api('POST', '/api/extensions/batch', {
        kind: tab,
        action,
        items: targetItems,
      });
      const verbMap = {
        enable: t('已启用'),
        disable: t('已停用'),
        import: t('已导入副本'),
        remove: t('已移除'),
      };
      const parts = [`${verbMap[action] || action} ${r.count || 0} ${t('项')}`];
      if ((r.skipped || []).length) parts.push(`${t('跳过')} ${r.skipped.length}`);
      if ((r.failed || []).length) parts.push(`${t('失败')} ${r.failed.length}`);
      toast(parts.join(' · '), !r.count && (r.failed || []).length > 0);
      if (action === 'remove' || action === 'import') state.extSel.clear();
      renderExtensions(main);
    } catch (e) { toast(e.message, true); }
  };

  const syncBatchUI = () => {
    const bar = $('#extBatchBar');
    if (!bar) return;
    const picked = parseSelEntries();
    const n = picked.length;
    const totalVis = visibleItems.length;
    const hasDiscUnimported = tab !== 'mcp' && picked.some((it) => {
      if (it.source !== 'discovered') return false;
      const item = cur.discovered.find((x) => x.id === it.id);
      return item && !item.imported;
    });
    const hasRemovable = tab === 'mcp'
      ? n > 0
      : picked.some((it) => it.source === 'imported');

    bar.className = `ext-batch-bar${n ? ' has-sel' : ''}`;
    bar.innerHTML = `
      <span class="tag ${n ? 'ok' : ''}">${n ? `${t('已选')} ${n}` : `${t('批量管理')} · ${totalVis} ${t('项')}`}</span>
      <button class="btn sm" id="extSelAll" ${totalVis ? '' : 'disabled'}>${t('全选当前')}</button>
      <button class="btn sm" id="extSelInv" ${totalVis ? '' : 'disabled'}>${t('反选')}</button>
      ${n ? `<button class="btn sm" id="extSelClear">${t('清空选择')}</button>` : ''}
      <div class="spacer"></div>
      ${n ? `
        <button class="btn sm" id="extBatchEnable">${t('批量启用')} (${n})</button>
        <button class="btn sm" id="extBatchDisable">${t('批量停用')} (${n})</button>
        ${hasDiscUnimported ? `<button class="btn sm primary" id="extBatchImport">${t('批量导入副本')}</button>` : ''}
        ${hasRemovable ? `<button class="btn sm danger" id="extBatchRemove">${t('批量移除')}</button>` : ''}
      ` : `
        <button class="btn sm" id="extAllEnable" ${totalVis ? '' : 'disabled'}>${t('全部启用')}</button>
        <button class="btn sm" id="extAllDisable" ${totalVis ? '' : 'disabled'}>${t('全部停用')}</button>
      `}`;

    main.querySelectorAll('.ec-chk[data-sel]').forEach((chk) => {
      const checked = state.extSel.has(chk.dataset.sel);
      chk.checked = checked;
      const card = chk.closest('.extcard2');
      if (card) card.classList.toggle('selected', checked);
    });

    const bAll = $('#extSelAll');
    if (bAll) {
      bAll.onclick = () => {
        visibleItems.forEach((it) => state.extSel.add(selKey(it.kind, it.source, it.id)));
        syncBatchUI();
      };
    }
    const bInv = $('#extSelInv');
    if (bInv) {
      bInv.onclick = () => {
        visibleItems.forEach((it) => {
          const k = selKey(it.kind, it.source, it.id);
          if (state.extSel.has(k)) state.extSel.delete(k);
          else state.extSel.add(k);
        });
        syncBatchUI();
      };
    }
    const bClr = $('#extSelClear');
    if (bClr) {
      bClr.onclick = () => { state.extSel.clear(); syncBatchUI(); };
    }
    const bEn = $('#extBatchEnable');
    if (bEn) bEn.onclick = () => runBatch('enable', picked);
    const bDis = $('#extBatchDisable');
    if (bDis) bDis.onclick = () => runBatch('disable', picked);
    const bImp = $('#extBatchImport');
    if (bImp) {
      bImp.onclick = () => runBatch(
        'import',
        picked.filter((it) => it.source === 'discovered')
      );
    }
    const bRm = $('#extBatchRemove');
    if (bRm) {
      bRm.onclick = () => runBatch(
        'remove',
        tab === 'mcp' ? picked : picked.filter((it) => it.source === 'imported')
      );
    }
    const bAllEn = $('#extAllEnable');
    if (bAllEn) {
      bAllEn.onclick = () => runBatch(
        'enable',
        visibleItems.map((it) => ({ id: it.id, source: it.source }))
      );
    }
    const bAllDis = $('#extAllDisable');
    if (bAllDis) {
      bAllDis.onclick = () => runBatch(
        'disable',
        visibleItems.map((it) => ({ id: it.id, source: it.source }))
      );
    }
  };

  syncBatchUI();

  let extLastIdx = -1;
  const extChecks = [...main.querySelectorAll('.ec-chk[data-sel]')];
  extChecks.forEach((chk, idx) => {
    chk.onclick = (ev) => {
      if (ev.shiftKey && extLastIdx >= 0 && extLastIdx !== idx) {
        const lo = Math.min(extLastIdx, idx);
        const hi = Math.max(extLastIdx, idx);
        const want = chk.checked;
        for (let i = lo; i <= hi; i++) {
          const k = extChecks[i].dataset.sel;
          if (want) state.extSel.add(k);
          else state.extSel.delete(k);
        }
        syncBatchUI();
      }
      extLastIdx = idx;
    };
    chk.onchange = () => {
      if (chk.checked) state.extSel.add(chk.dataset.sel);
      else state.extSel.delete(chk.dataset.sel);
      syncBatchUI();
    };
  });
  main.querySelectorAll('[data-sec-sel]').forEach((b) => {
    b.onclick = () => {
      const [sec, mode] = b.dataset.secSel.split('|');
      const rows = sec === 'discovered' ? discList.filter((x) => !x.imported) : impList;
      rows.forEach((x) => {
        const k = selKey(tab, sec, x.id);
        if (mode === 'all') state.extSel.add(k);
        else state.extSel.delete(k);
      });
      syncBatchUI();
    };
  });

  const detailsEl = $('#extRootsDetails');
  if (detailsEl) detailsEl.ontoggle = () => { state._extRootsOpen = detailsEl.open; };

  const saveCfg = async (patch) => {
    try {
      await api('PUT', '/api/extensions/config', patch);
      renderExtensions(main);
    } catch (e) { toast(e.message, true); }
  };
  const cAuto = $('#cfg_auto_disc');
  const cSkill = $('#cfg_inj_skill');
  const cPlugin = $('#cfg_inj_plugin');
  if (cAuto) cAuto.onchange = () => saveCfg({ auto_discover: cAuto.checked });
  if (cSkill) cSkill.onchange = () => saveCfg({ inject_discovered_skills: cSkill.checked });
  if (cPlugin) cPlugin.onchange = () => saveCfg({ inject_discovered_plugins: cPlugin.checked });

  const addDirBtn = $('#extDirAdd');
  if (addDirBtn) {
    addDirBtn.onclick = () => {
      const k = $('#extDirKind').value;
      const p = ($('#extDirPath').value || '').trim();
      if (!p) return toast(t('先填目录路径'), true);
      state._extRootsOpen = true;
      const key = k === 'plugin' ? 'extra_plugin_dirs' : 'extra_skill_dirs';
      const next = [...(k === 'plugin' ? extraPlugins : extraSkills)];
      if (!next.includes(p)) next.push(p);
      saveCfg({ [key]: next });
    };
  }
  main.querySelectorAll('[data-rm-root]').forEach((b) => {
    b.onclick = () => {
      const sep = b.dataset.rmRoot.indexOf('|');
      const k = b.dataset.rmRoot.slice(0, sep);
      const p = b.dataset.rmRoot.slice(sep + 1);
      state._extRootsOpen = true;
      const key = k === 'plugin' ? 'extra_plugin_dirs' : 'extra_skill_dirs';
      const next = (k === 'plugin' ? extraPlugins : extraSkills).filter((x) => x !== p);
      saveCfg({ [key]: next });
    };
  });

  $('#extRefresh').onclick = () => renderExtensions(main);

  main.querySelectorAll('[data-etab]').forEach((b) => {
    b.onclick = () => {
      state.extTab = b.dataset.etab;
      state.extQuery = '';
      if (state.extSel) state.extSel.clear();
      renderExtensions(main);
    };
  });
  const search = $('#extSearch');
  search.oninput = () => {
    state.extQuery = search.value;
    clearTimeout(state._extTimer);
    state._extTimer = setTimeout(() => renderExtensions(main), 300);
  };

  $('#extImport').onclick = () => {
    const box = $('#extImportBox');
    box.innerHTML = `
      <div class="card" style="margin-bottom:12px">
        <div class="row">
          <select class="field" id="x_kind" style="width:130px">
            <option value="skill" ${tab === 'skill' ? 'selected' : ''}>SKILL</option>
            <option value="plugin" ${tab === 'plugin' ? 'selected' : ''}>插件</option>
          </select>
          <input class="field" id="x_path" style="flex:1"
                 placeholder="本地目录绝对路径（插件需 metadata.yaml / plugin.json / main.py；SKILL 需 SKILL.md）">
          ${browseBtnHtml('#x_path', { title: '选择扩展目录' })}
          <button class="btn primary" id="x_do">导入</button>
          <button class="btn" id="x_cancel">取消</button>
        </div>
        <div class="dim" style="font-size:11.5px;margin-top:6px">
          目录约定：<code>.ptz-state/plugins/&lt;id&gt;/metadata.yaml</code> ·
          <code>.ptz-state/skills/&lt;id&gt;/SKILL.md</code> · <code>.ptz-state/mcp.json</code>
        </div>
      </div>`;
    wireBrowseButtons(box);
    $('#x_cancel').onclick = () => { box.innerHTML = ''; };
    $('#x_do').onclick = async () => {
      const kind = $('#x_kind').value;
      const path = $('#x_path').value.trim();
      if (!path) return toast('填目录路径', true);
      try {
        const r = await api('POST', '/api/extensions/install', { kind, path });
        toast(`已导入 ${r.extension.name || r.extension.id}`);
        renderExtensions(main);
      } catch (e) { toast(e.message, true); }
    };
  };

  main.querySelectorAll('[data-toggle]').forEach((b) => {
    b.onclick = async () => {
      const [kind, id, enabled, source] = b.dataset.toggle.split('|');
      try {
        await api('POST', `/api/extensions/${kind}/${encodeURIComponent(id)}/toggle`,
          { enabled: enabled === '1', source: source || '' });
        renderExtensions(main);
      } catch (e) { toast(e.message, true); }
    };
  });
  main.querySelectorAll('[data-ext-view]').forEach((b) => {
    b.onclick = () => {
      const [kind, id] = b.dataset.extView.split('|');
      openExtContentModal(kind, id, () => renderExtensions(main));
    };
  });
  main.querySelectorAll('[data-ext-import]').forEach((b) => {
    b.onclick = async () => {
      const [kind, id] = b.dataset.extImport.split('|');
      try {
        const r = await api('POST', '/api/extensions/install', { kind, ext_id: id });
        toast(`已导入 ${r.extension.name || r.extension.id}`);
        renderExtensions(main);
      } catch (e) { toast(e.message, true); }
    };
  });
  main.querySelectorAll('[data-del]').forEach((b) => {
    b.onclick = async () => {
      const [kind, id] = b.dataset.del.split('|');
      if (!(await askConfirm(isEn() ? `Remove ${kind} "${id}"?` : `确定移除 ${kind}「${id}」？`))) return;
      try {
        await api('DELETE', `/api/extensions/${kind}/${encodeURIComponent(id)}`);
        toast('已移除');
        renderExtensions(main);
      } catch (e) { toast(e.message, true); }
    };
  });

  if (tab === 'mcp') {
    $('#mcpAdd').onclick = async () => {
      const name = $('#mcp_name').value.trim();
      const cmd = $('#mcp_cmd').value.trim();
      if (!name || !cmd) return toast('名称和命令必填', true);
      const args = $('#mcp_args').value.trim().split(/\s+/).filter(Boolean);
      try {
        await api('PUT', `/api/extensions/mcp/${encodeURIComponent(name)}`,
          { command: cmd, args, enabled: true });
        toast('已添加');
        renderExtensions(main);
      } catch (e) { toast(e.message, true); }
    };
  }
}

function extCard(x, kind, opts) {
  const o = opts || {};
  const isDisc = !!o.discovered;
  const isSel = !!o.selected;
  const injectOn = o.injectOn !== false;
  const srcKey = isDisc ? 'discovered' : 'imported';
  const selVal = `${kind}|${srcKey}|${x.id}`;
  const initial = (x.name || x.id).slice(0, 1).toUpperCase();
  const kindLabel = { plugin: '插件', skill: 'SKILL', mcp: 'MCP' }[kind] || kind;

  let statusTag;
  if (isDisc && x.imported) {
    statusTag = `<span class="tag ok">${t('已导入副本')}</span>`;
  } else if (isDisc && x.enabled && injectOn) {
    statusTag = `<span class="tag ok">${t('动态注入中')}</span>`;
  } else if (isDisc && x.enabled) {
    statusTag = `<span class="tag">${t('仅探测')}</span>`;
  } else if (x.enabled) {
    statusTag = '<span class="tag ok">已启用</span>';
  } else {
    statusTag = '<span class="tag w">已停用</span>';
  }

  const toggleHtml = (isDisc && x.imported)
    ? `<span class="dim" style="font-size:11px" title="${t('已导入本地副本，请到下方已导入区启停')}">${t('副本接管')}</span>`
    : `<label class="switch" title="${t('启用/停用')}">
         <input type="checkbox" data-toggle="${esc(kind)}|${esc(x.id)}|${x.enabled ? 0 : 1}|${srcKey}"
                ${x.enabled ? 'checked' : ''}>
       </label>`;

  const pathTip = x.target_path ? `${x.path}\n→ ${x.target_path}` : (x.path || x.id);
  const footBtns = kind === 'mcp'
    ? `<button class="btn sm danger" data-del="${esc(kind)}|${esc(x.id)}">移除</button>`
    : (isDisc
        ? `<button class="btn sm" data-ext-view="${esc(kind)}|${esc(x.id)}">${t('查看')}</button>
           ${x.imported
             ? ''
             : `<button class="btn sm primary" data-ext-import="${esc(kind)}|${esc(x.id)}">${t('导入副本')}</button>`}`
        : `<button class="btn sm" data-ext-view="${esc(kind)}|${esc(x.id)}">${t('查看')}</button>
           <button class="btn sm danger" data-del="${esc(kind)}|${esc(x.id)}">移除</button>`);

  const chkHtml = (isDisc && x.imported)
    ? `<input type="checkbox" class="ec-chk" disabled title="${t('已导入本地副本，请到下方已导入区勾选')}">`
    : `<input type="checkbox" class="ec-chk" data-sel="${esc(selVal)}" ${isSel ? 'checked' : ''}
              title="${t('勾选以参与批量操作')}">`;

  return `
  <div class="extcard2${isSel ? ' selected' : ''}">
    <div class="ec-top">
      ${chkHtml}
      <div class="ec-icon">${esc(initial)}</div>
      <div class="ec-head">
        <div class="ec-title">
          <b>${esc(L(x, 'name') || x.id)}</b>
          ${x.version ? `<span class="dim">${esc(x.version)}</span>` : ''}
          ${statusTag}
        </div>
        <div class="ec-meta">
          <span class="tag">${esc(kindLabel)}</span>
          ${isDisc ? `<span class="tag">${t('动态链接')}</span>` : ''}
          ${x.target_path ? `<span class="tag" title="${esc(x.target_path)}">${t('符号链接')}</span>` : ''}
          ${x.has_scripts ? `<span class="tag">${t('含脚本')}</span>` : ''}
          ${x.author ? `<span class="dim" style="font-size:11px">${esc(x.author)}</span>` : ''}
          ${x.runtime === 'pending' ? '<span class="tag w">运行引擎待接入</span>' : ''}
        </div>
      </div>
      ${toggleHtml}
    </div>
    <div class="ec-desc" title="${esc(L(x, 'desc') || '')}">${esc(L(x, 'desc') || t('（无描述）'))}</div>
    <div class="ec-foot">
      <span class="mono dim" style="font-size:10.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(pathTip)}">
        ${esc(x.path || x.id)}
      </span>
      <div class="spacer"></div>
      ${footBtns}
    </div>
  </div>`;
}

function mcpAddForm() {
  return `
  <div class="card" style="margin-top:12px">
    <h3 style="margin-top:0">新增 MCP 服务器</h3>
    <div class="row">
      <input class="field" id="mcp_name" placeholder="名称" style="width:150px">
      <input class="field" id="mcp_cmd" placeholder="命令，如 npx" style="width:150px">
      <input class="field" id="mcp_args" style="flex:1"
             placeholder="参数，空格分隔，如 -y @modelcontextprotocol/server-filesystem C:\\tmp">
      <button class="btn" id="mcpAdd">添加</button>
    </div>
  </div>`;
}

/* ------------------------------------------------------------------ 启动 */
async function boot() {
  // 主题：首帧已经由 index.html 定好，这里只把 dataset 对齐（含 system 解析）
  applyTheme(themePref(), false);

  // 日志抽屉
  $('#logHead').onclick = () => {
    const p = $('#logPanel');
    p.classList.toggle('collapsed');
    $('#logToggle').textContent = p.classList.contains('collapsed') ? t('展开') : t('收起');
  };

  // 演练模式
  $('#dryRun').onchange = async (e) => {
    const next = e.target.checked;
    try {
      await api('PUT', '/api/settings', { dry_run: next });
      if (state.settings) state.settings.dry_run = next;
      toast(next ? '演练模式：只预览不写平台' : '已关闭演练模式：将真实写入平台');
    } catch (err) {
      e.target.checked = !next;   // 失败要回滚，否则开关与后端不一致
      toast(err.message, true);
    }
  };

  // 导航
  $('#nav').onclick = (e) => {
    const b = e.target.closest('button[data-view]');
    if (b) switchView(b.dataset.view);
  };

  let configured = false;
  let mockMode = false;
  try {
    const [sres, tres, health] = await Promise.all([
      api('GET', '/api/settings'),
      api('GET', '/api/tools'),
      api('GET', '/api/health'),
    ]);
    state.settings = sres.settings;
    state.tools = tres.tools;
    $('#dryRun').checked = !!state.settings.dry_run;
    configured = !!health.configured;
    mockMode = !!health.mock;
    state.health = health;
    state.llmReady = !!health.llm;
    // 侧栏页脚与「关于」都读后端版本，避免和 pyproject 脱节
    const foot = $('#verFoot');
    if (foot) foot.textContent = health.version ? 'v' + health.version : '—';
    if (mockMode) {
      document.querySelector('.brand').title = '演示模式：内置假平台，不碰真实项目';
      document.querySelector('.brand').insertAdjacentHTML(
        'beforeend', ' <span class="tag" style="font-size:10px">DEMO</span>');
    }
  } catch (e) {
    toast('后端不可达：' + e.message, true);
  }

  // 首次启动的免费声明：只在这台机器第一次打开时弹一次
  try {
    const notice = await api('GET', '/api/notice');
    if (notice && notice.pending) freeNoticeDialog(notice);
  } catch { /* 拉不到就不弹，不挡用户 */ }

  // 静态区（侧栏 / 顶栏 / 日志面板）的英文替换
  applyChromeLang();
  // 异步渲染出来的节点靠观察器兜底
  if (typeof startI18nWatcher === 'function') startI18nWatcher();

  connectSSE();
  pushLog({ msg: '控制台已连接，等待操作…', level: 'info' });

  if (configured) {
    await refreshAll();
  } else {
    setConn(false, '未配置');
    refreshBlockedBadge();
    render();
  }
  if (typeof refreshHubBadge === 'function') refreshHubBadge();

  // 定时刷新：任务每 8 秒一次；项目统计另按 15 秒节流（一次要打 4 个平台接口）。
  // 以前只刷任务，于是「已翻译 / 待翻译」从打开页面那一刻起就不再变了。
  let lastProjPull = Date.now();
  setInterval(() => {
    if (state.view === 'overview' || state.view === 'jobs') refreshJobs();
    if (state.view === 'overview' && Date.now() - lastProjPull > 15000 && canAutoRefresh()) {
      lastProjPull = Date.now();
      loadProject(false);
    }
  }, 8000);
}

document.addEventListener('DOMContentLoaded', boot);
