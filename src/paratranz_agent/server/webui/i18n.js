/* Paratranz Agent —— 国际化（i18n）
 *
 * 设计取舍：源码里**保留中文原文**，英文通过「中文 → 英文」字典在 DOM 边界统一替换。
 * 理由：WebUI 是零构建的原生 JS，渲染代码有三千多行、上百个模板字符串；
 * 若改成 t('key') 全量改写，改动面覆盖每个渲染函数，回归风险远高于收益。
 * DOM 级替换只依赖「文本节点 + 少量属性」，字典漏译也只是回落成中文，不会白屏。
 *
 * 覆盖范围：界面外壳（导航、页面标题、按钮、表头、标签、空状态、提示语）。
 * 不覆盖：服务端返回的数据（项目名、词条原文、日志正文）与用户输入 —— 这些本来就该保持原样。
 */
'use strict';

window.I18N = window.I18N || { zh: {}, en: {} };

const LANG_KEY = 'ptz-lang';
const LANGS = ['zh', 'en'];

/* 语言选择：显式选择 > 浏览器语言 > 中文 */
function currentLang() {
  let saved = null;
  try { saved = localStorage.getItem(LANG_KEY); } catch { saved = null; }
  if (LANGS.indexOf(saved) >= 0) return saved;
  const nav = String((navigator && navigator.language) || 'zh').toLowerCase();
  return nav.indexOf('zh') === 0 ? 'zh' : 'en';
}

function isEn() {
  return currentLang() === 'en';
}

/* 新代码用 t('中文')：英文环境查字典，查不到回落中文 */
function t(zh) {
  if (!isEn()) return zh;
  const dict = window.I18N.en || {};
  return Object.prototype.hasOwnProperty.call(dict, zh) ? dict[zh] : zh;
}

/* 动态文案规则：模板里带数字/变量，无法整串命中字典，用正则兜底。
 * 每条是 [正则, 替换串 | 函数]，只在英文环境下生效。
 * 函数式替换用于「同一个模板里按值变词」的情况（如 已开启/未开启）。 */
const LANG_RULES = [
  // 概览页副标题：`en → zh-CN · 任务功能已开启 · 校对等级 1 · 平台任务 0 个进行中`
  [/^(.+?)\s*·\s*任务功能(已开启|未开启)\s*·\s*校对等级\s*(\d+)\s*·\s*平台任务\s*(\d+)\s*个进行中$/,
    (m) => `${m[1]} · Tasks ${m[2] === '已开启' ? 'enabled' : 'disabled'}`
      + ` · Review level ${m[3]} · ${m[4]} platform tasks in progress`],
  // 概览页「还不能执行任务」提示被 <b>/<a> 拆成三段文本节点
  [/^：尚未配置模型 API。翻译、校对、术语、规范都要调用模型，\s*请先到$/,
    ': no model API is configured. Translation, review, glossary and style guide all call a model. Go to'],
  [/^页填写 API 地址、模型名与 API Key。$/,
    'and fill in the API base URL, model name and API key.'],
  [/^(\d+) 个文件$/, '$1 files'],
  [/^(\d+) 个目录$/, '$1 directories'],
  [/^(\d+) 个进行中$/, '$1 in progress'],
  [/^(\d+) 名成员$/, '$1 members'],
  [/^(\d+) 个模型$/, '$1 models'],
  [/^(\d+) 个源$/, '$1 providers'],
  [/^(\d+) 个已配置$/, '$1 configured'],
  [/^(\d+) 个环节$/, '$1 stages'],
  [/^(\d+) 个提取器$/, '$1 extractors'],
  [/^(\d+) 个已启用$/, '$1 enabled'],
  [/^(\d+) 条$/, '$1 strings'],
  [/^(\d+) 条词条$/, '$1 strings'],
  [/^(\d+) 个$/, '$1'],
  [/^共 (\d+) 条$/, '$1 strings in total'],
  [/^共 (\d+) 项$/, '$1 items in total'],
  [/^已提交 (\d+) 条$/, 'Submitted $1 strings'],
  [/^已复制 (\d+) 条$/, 'Copied $1 strings'],
  [/^已提交 (\d+) 个任务$/, 'Submitted $1 jobs'],
  [/^已添加 (\d+) 个模型$/, 'Added $1 models'],
  [/^已导入 (\d+) 条$/, 'Imported $1 strings'],
  [/^将发送 (\d+) 条$/, '$1 strings will be sent'],
  [/^显示前 (\d+) \/ (\d+) 条$/, 'Showing $1 of $2'],
  [/^(\d+) 处错误$/, '$1 errors'],
  [/^(\d+) 条没写进去$/, '$1 not written'],
  [/^写入 (\d+) 条 \/ (\d+) 个文件$/, '$1 strings written to $2 files'],
  [/^缓冲 (\d+) 条$/, 'Buffer: $1 entries'],
  [/^提取完成：(\d+) 条$/, 'Extraction finished: $1 strings'],
  [/^(\d+) 个动作需要你手动确认风险后再执行$/, '$1 actions need your confirmation before running'],
  [/^(.+) 条词条$/, '$1 strings'],
  [/^(.+) 个文件$/, '$1 files'],
  // —— 页头副标题里的分段（配合下面的「按 · 拆段」逻辑） ——
  [/^共 (\d+) 个$/, '$1 in total'],
  [/^运行中 (\d+) 个$/, '$1 running'],
  [/^共 (\d+) 文件$/, '$1 files'],
  [/^(\d+) 词条$/, '$1 strings'],
  [/^（(\d+) 个源已配 Key）$/, '($1 providers with a key)'],
  [/^(\d+) 个已自定义$/, '$1 customised'],
  [/^插件 (\d+)$/, 'Plugins $1'],
  [/^累计 (.+) tokens$/, '$1 tokens total'],
  [/^当前模型 ([^·]+)$/, 'Current model $1'],
  [/^今日 (\$[\d.]+)$/, 'Today $1'],
  [/^磁盘 (\d+) 个文件 (.+)$/, '$1 files on disk, $2'],
  [/^(\d+) 个文件 · (.+)$/, '$1 files · $2'],
  [/^(\d+) 个模型（(\d+) 个源已配 Key）$/, '$1 models ($2 providers with a key)'],
  // —— 词条工作台（整句带插值，进不了字典，只能走规则） ——
  [/^(\d+) 条 · 第 (\d+) \/ (\d+) 页 · 点任意行查看原文、上下文与处理记录$/,
    (m) => `${m[1]} strings · page ${m[2]} / ${m[3]} · click a row for original, context and records`],
  [/^本页匹配 (\d+) 条$/, '$1 matching on this page'],
  [/^本页过滤后 (\d+) 条$/, '$1 matching on this page'],
  [/^（待翻 (\d+)）$/, ' ($1 untranslated)'],
  // 文件下拉的 option 是一整个文本节点「路径（待翻 12）」，只能整串匹配
  [/^(.+)（待翻 (\d+)）$/, '$1 ($2 untranslated)'],
  [/^(\d+) 条\/页$/, '$1 / page'],
  [/^本机处理记录（(\d+) 条）—— 我们的流水线对这条做过什么$/,
    (m) => `Local processing log (${m[1]}) — what our pipelines did to this string`],
  [/^平台人工改动记录（(\d+) 条）$/, 'Manual changes on the platform ($1)'],
  // 文件页：展开词条面板
  [/^(\d+) 个文件 · (\d+) 个目录 · 点文件行展开该文件的全部词条，可就地改译文$/,
    (m) => `${m[1]} files · ${m[2]} directories · click a file row to expand all its strings and edit in place`],
  [/^共 (\d+) 条 · 本页匹配 (\d+)$/, '$1 strings · $2 matching on this page'],
  [/^(\d+) \/ (\d+)$/, '$1 / $2'],
  [/^已选 (\d+) 条$/, '$1 selected'],
  // 概览页的任务口径（未结项 ≠ 正在处理）
  [/^平台任务 (\d+) 个未结项 · (\d+) 个还有待翻译（(\d+) 条）$/,
    '$1 open tasks · $2 with untranslated strings ($3)'],
  [/^平台任务 (\d+) 个未结项 · 均无待翻译词条$/, '$1 open tasks · none has untranslated strings'],
  [/^平台任务 (\d+) 个未结项$/, '$1 open tasks'],
  [/^平台任务 0 个$/, 'No platform tasks'],
  [/^数据更新于 (.+)$/, 'Updated $1'],
  [/^已提交 (\d+) 条，平台确认 (\d+) 条$/, 'Submitted $1, platform confirmed $2'],
  // 实时面板的计数行：`处理中 3 · 已产出 40 · 已写入 40`
  [/^((?:处理中|已产出|记忆命中|校对通过|打回|被拦|未判定|失败|已写入|未回结果) \d+(?: · (?:处理中|已产出|记忆命中|校对通过|打回|被拦|未判定|失败|已写入|未回结果) \d+)*)$/,
    (m) => m[1]
      .replace(/处理中/g, 'in flight').replace(/已产出/g, 'produced')
      .replace(/记忆命中/g, 'TM hit').replace(/校对通过/g, 'passed')
      .replace(/打回/g, 'disputed').replace(/被拦/g, 'blocked')
      .replace(/未判定/g, 'skipped').replace(/失败/g, 'failed')
      .replace(/已写入/g, 'written').replace(/未回结果/g, 'no result')],
  // 词条跨页检索状态提示与概览一致性提示
  [/^整文件检索「(.+)」：扫描 (\d+) 条，命中 (\d+) 条$/,
    'Full-file search "$1": scanned $2, matched $3'],
  [/^跨页扫描「(.+)」：已扫 (\d+) 条（已达扫描上限，选定文件可整文件检索），命中 (\d+) 条$/,
    'Cross-page scan "$1": scanned $2 (limit reached; pick a file for full scan), matched $3'],
  [/^跨页扫描「(.+)」：已扫 (\d+) 条，命中 (\d+) 条$/,
    'Cross-page scan "$1": scanned $2, matched $3'],
  [/^目录汇总待翻译（(\d+)）与总览（(\d+)）存在差异，请点刷新$/,
    'Directory pending sum ($1) differs from overview ($2) — click Refresh'],
  // 词条页：仅本机翻译上传筛选提示
  [/^平台未返回 (\d+) 条账本记录对应的词条，结果可能不完整$/,
    'The platform did not return strings for $1 ledger entries. Results may be incomplete.'],
  [/^仅本机翻译上传（共 (\d+) 条，按最近上传倒序）$/,
    'Local uploads only ($1 total, newest first)'],
  [/^仅本机翻译 · 检索「(.+)」命中 (\d+) 条$/,
    'Local uploads · search "$1": $2 matched'],
  [/^仅本机翻译 · 已扫 (\d+) 条（已达扫描上限，选定文件可精确筛选），命中 (\d+) 条$/,
    'Local uploads · scanned $1 (limit reached; pick a file for exact filter), $2 matched'],
  [/^仅本机翻译 · 已扫 (\d+) 条，命中 (\d+) 条$/,
    'Local uploads · scanned $1, $2 matched'],
  // 待复核页：分类筛选、快捷按钮、送复核上限与跨页强制放行确认框
  [/^护栏拦截：Agent 判定自然省略 \((\d+)\)$/, 'Guard: Agent natural omission ($1)'],
  [/^护栏拦截：link 链接本地化 \((\d+)\)$/, 'Guard: link text localized ($1)'],
  [/^link 链接本地化（含未复核） \((\d+)\)$/, 'Link text localized (incl. unreviewed) ($1)'],
  [/^安全护栏拦截（全部） \((\d+)\)$/, 'Guard blocked (all) ($1)'],
  [/^Agent 判定自然省略 \((\d+)\)$/, 'Agent: natural omission ($1)'],
  [/^护栏 link 误拦 \((\d+)\)$/, 'Guard link false positive ($1)'],
  [/^勾选本页自然省略 \((\d+)\)$/, 'Select natural omissions on page ($1)'],
  [/^强制放行全部筛选 \((\d+)\)$/, 'Force-approve all filtered ($1)'],
  [/^全部\((\d+)\)$/, 'All ($1)'],
  [/^确认强制放行当前筛选命中的全部 (\d+) 条待复核记录并写入平台？（已核验仅涉及 link 链接显示文本本地化，目标与其余占位符一致）(.*)$/,
    (m) => `Force-approve all ${m[1]} filtered pending records to platform? (Verified: link display text only; targets and other placeholders match.)${m[2] ? m[2].replace(/（注意：已达单次 (\d+) 条拉取上限，仅处理前 (\d+) 条，剩余 (\d+) 条请再次执行）/, ' (Note: reached the $1-item batch cap; only the first $2 will be processed. Run again for the remaining $3.)') : ''}`],
  [/^确认强制放行当前筛选命中的全部 (\d+) 条待复核记录并写入平台？（均为 Agent 复核建议放行、标注自然省略\/语法替代且零多余占位符的条目；占位符差异仍可能影响游戏运行，建议先抽查）(.*)$/,
    (m) => `Force-approve all ${m[1]} filtered pending records to platform? (All marked by Agent as natural omission/substitution with no extra placeholders; differences may still affect the game, spot-check recommended.)${m[2] ? m[2].replace(/（注意：已达单次 (\d+) 条拉取上限，仅处理前 (\d+) 条，剩余 (\d+) 条请再次执行）/, ' (Note: reached the $1-item batch cap; only the first $2 will be processed. Run again for the remaining $3.)') : ''}`],
  [/^确认强制放行当前筛选命中的全部 (\d+) 条待复核记录并写入平台？将跳过译名和占位符校验，可能写入错名或影响游戏运行。(.*)$/,
    (m) => `Force-approve all ${m[1]} filtered pending records to platform? Skipping name and placeholder checks may introduce incorrect names or break the game.${m[2] ? m[2].replace(/（注意：已达单次 (\d+) 条拉取上限，仅处理前 (\d+) 条，剩余 (\d+) 条请再次执行）/, ' (Note: reached the $1-item batch cap; only the first $2 will be processed. Run again for the remaining $3.)') : ''}`],
];

/* 不参与翻译的容器：代码、脚本、输入框、以及显式标记的区域 */
const SKIP_TAGS = { SCRIPT: 1, STYLE: 1, CODE: 1, PRE: 1, TEXTAREA: 1, KBD: 1, SAMP: 1 };

function trText(raw) {
  const dict = window.I18N.en || {};
  const key = raw.trim();
  if (!key) return raw;
  if (Object.prototype.hasOwnProperty.call(dict, key)) {
    return raw.replace(key, dict[key]);
  }
  for (let i = 0; i < LANG_RULES.length; i++) {
    const m = key.match(LANG_RULES[i][0]);
    if (!m) continue;
    const rep = LANG_RULES[i][1];
    const out = typeof rep === 'function' ? rep(m) : key.replace(LANG_RULES[i][0], rep);
    return raw.replace(key, out);
  }
  // 页头副标题常是「A · B · C」拼出来的，整串进不了字典：
  // 按 · 拆段逐段翻，只要有一段被翻过就采用新串（没翻的段原样保留）。
  if (key.indexOf(' · ') > 0) {
    const parts = key.split(' · ');
    let touched = false;
    const out = parts.map((seg) => {
      const s = seg.trim();
      if (!s) return seg;
      if (Object.prototype.hasOwnProperty.call(dict, s)) { touched = true; return dict[s]; }
      for (let i = 0; i < LANG_RULES.length; i++) {
        if (LANG_RULES[i][0].test(s)) {
          const rep = LANG_RULES[i][1];
          touched = true;
          return typeof rep === 'function' ? s.replace(LANG_RULES[i][0], rep)
            : s.replace(LANG_RULES[i][0], rep);
        }
      }
      return seg;
    });
    if (touched) return raw.replace(key, out.join(' · '));
  }
  return raw;
}

/* 把一棵子树里的文本节点与 title/placeholder/aria-label 就地翻译。
 * 中文环境直接返回（零开销）。 */
function translateDom(root) {
  if (!root || !isEn()) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const texts = [];
  while (walker.nextNode()) texts.push(walker.currentNode);
  for (let i = 0; i < texts.length; i++) {
    const node = texts[i];
    const parent = node.parentNode;
    if (!parent || SKIP_TAGS[parent.nodeName]) continue;
    if (parent.closest && parent.closest('[data-no-i18n]')) continue;
    const next = trText(node.nodeValue);
    if (next !== node.nodeValue) node.nodeValue = next;
  }
  const attrs = ['title', 'placeholder', 'aria-label'];
  const els = root.querySelectorAll ? root.querySelectorAll('[title],[placeholder],[aria-label]') : [];
  for (let i = 0; i < els.length; i++) {
    for (let a = 0; a < attrs.length; a++) {
      const v = els[i].getAttribute(attrs[a]);
      if (v) {
        const next = trText(v);
        if (next !== v) els[i].setAttribute(attrs[a], next);
      }
    }
  }
}

/* 切换语言：写 localStorage + <html lang> + 重绘界面。
 * rerender 由 app.js 提供（它才知道怎么重画），i18n 不反向依赖它。 */
function applyLang(lang, rerender) {
  const next = lang === 'en' ? 'en' : 'zh';
  try { localStorage.setItem(LANG_KEY, next); } catch { /* 无痕模式忽略 */ }
  const root = document.documentElement;
  if (root) {
    root.setAttribute('lang', next === 'en' ? 'en' : 'zh-CN');
    root.dataset.lang = next;
  }
  if (typeof rerender === 'function') rerender();
}

/* 异步渲染兜底：多数渲染器在 await 之后才写 DOM，render() 末尾那一次翻译
 * 抓不到晚到的节点（概览的「最近任务」、日志流、toast 都是这样）。
 * 用一个 MutationObserver 观察新增节点，攒到下一帧统一翻一遍。
 * 观察根是 `document.body`：弹窗（`.modal`）是**动态挂到 body 上**的，
 * 只观察 `#main` 那几个容器时弹窗永远翻不到（实测：风险确认弹窗整段中文）。 */
let _i18nBusy = false;
let _i18nObserver = null;

function startI18nWatcher() {
  if (!isEn() || !window.MutationObserver || _i18nObserver) return;
  const targets = ['#main', '#nav', '.topbar', '#logPanel', '#toast', '.modal'];
  const translateAll = () => {
    for (let i = 0; i < targets.length; i++) {
      const els = document.querySelectorAll(targets[i]);
      for (let j = 0; j < els.length; j++) translateDom(els[j]);
    }
  };
  _i18nObserver = new MutationObserver(() => {
    if (_i18nBusy) return;
    _i18nBusy = true;
    // 只跑一次：rAF 与定时器谁先到用谁
    const run = () => {
      if (!_i18nBusy) return;
      _i18nBusy = false;
      translateAll();
    };
    if (window.requestAnimationFrame) requestAnimationFrame(run);
    // rAF 在后台标签页会被节流，在部分自动化/嵌入环境里**完全不触发**——
    // 那时 `_i18nBusy` 会一直为 true，后续节点再也不翻译（实测踩过：
    // 无头浏览器里切页后整页停在中文）。所以始终挂一个定时器兜底。
    setTimeout(run, 50);
  });
  const root = document.body;
  if (root) _i18nObserver.observe(root, { childList: true, subtree: true });
}
