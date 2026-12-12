/* Paratranz Agent —— Agent 中台（Harness 全局对话与编排界面，原生 JS 零构建） */
'use strict';

const hubState = {
  info: null,
  sessions: [],
  activeId: '',
  detail: null,        // { session, messages, approvals }
  loading: false,
  sending: false,
  livePhase: '',       // thinking / tool / subagent 实时状态条
  rightOpen: true,
  memoryOpen: false,
  memoryData: null,
  pendingPrompt: '',   // 从概览页带入的首条指令
  customizations: null, // Layer 1 热插拔定制
  selfPatches: null,    // Layer 2 源码自修改快照
  backups: [],          // Phase 2 游戏工作区快照备份
  openDetails: new Map(), // 保留用户展开/收起工具卡片的状态，避免 SSE 刷新时被弹回
};

function _hubT(s) {
  return typeof t === 'function' ? t(s) : s;
}

function _hubFmtTok(n) {
  const v = Number(n || 0);
  if (v >= 1000000) return `${(v / 1000000).toFixed(v % 1000000 === 0 ? 0 : 1)}M`;
  if (v >= 1000) return `${(v / 1000).toFixed(v >= 100000 || v % 1000 === 0 ? 0 : 1)}K`;
  return String(v);
}

function _hubWinSourceLabel(src) {
  if (src === 'model_cfg') return _hubT('模型配置');
  if (src === 'inferred') return _hubT('自动识别');
  return _hubT('默认基线');
}

function _hubModeLabel(mode) {
  if (mode === 'strict') return _hubT('谨慎（L1/L2/L3 均审批）');
  if (mode === 'autonomous') return _hubT('自主（L0~L2 自动，仅 L3 审批）');
  return _hubT('标准（L0/L1 自动，L2/L3 审批）');
}

function _hubStatusBadge(st) {
  const map = {
    idle: { cls: '', text: _hubT('空闲') },
    running: { cls: 'ok', text: _hubT('思考/执行中') },
    waiting_approval: { cls: 'w', text: _hubT('等待审批') },
    error: { cls: 'err', text: _hubT('异常') },
  };
  const info = map[st] || { cls: '', text: st || 'idle' };
  return `<span class="tag ${info.cls}">${esc(info.text)}</span>`;
}

function _hubRiskBadge(lv) {
  const cls = lv === 'L3' ? 'err' : (lv === 'L2' ? 'w' : 'ok');
  return `<span class="tag ${cls}">${esc(lv || 'L2')}</span>`;
}

function _hubInlineMd(escapedLine) {
  return escapedLine
    .replace(/`([^`\n]+)`/g, '<code class="hub-inline-code">$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>');
}

function _hubRenderMarkdown(text) {
  // 轻量安全的 Markdown 渲染（先 HTML 转义再结构化渲染：代码块/标题/分割线/列表/引用/表格/粗体/行内代码）
  const raw = String(text || '').replace(/\r\n/g, '\n');
  const blocks = [];
  const replaced = raw.replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    blocks.push(`<pre class="hub-code"><code>${esc(code.replace(/\n$/, ''))}</code></pre>`);
    return `\n\u0000CODEBLOCK_${idx}\u0000\n`;
  });

  const lines = replaced.split('\n');
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const ln = lines[i];
    const trimmed = ln.trim();
    if (!trimmed) {
      i++;
      continue;
    }
    const cb = trimmed.match(/^\u0000CODEBLOCK_(\d+)\u0000$/);
    if (cb) {
      out.push(blocks[Number(cb[1])] || '');
      i++;
      continue;
    }
    if (/^(?:---+|\*\*\*+|___+)$/.test(trimmed)) {
      out.push('<hr class="hub-hr">');
      i++;
      continue;
    }
    const hm = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hm) {
      const lvl = Math.min(3, hm[1].length);
      out.push(`<div class="hub-h${lvl}">${_hubInlineMd(esc(hm[2]))}</div>`);
      i++;
      continue;
    }
    if (trimmed.startsWith('> ')) {
      const qlines = [];
      while (i < lines.length && lines[i].trim().startsWith('> ')) {
        qlines.push(_hubInlineMd(esc(lines[i].trim().slice(2))));
        i++;
      }
      out.push(`<blockquote class="hub-quote">${qlines.join('<br>')}</blockquote>`);
      continue;
    }
    // Markdown 表格
    if (trimmed.includes('|') && i + 1 < lines.length && /^\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1].trim())) {
      const splitRow = (s) => s.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => _hubInlineMd(esc(c.trim())));
      const heads = splitRow(trimmed);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim()) {
        bodyRows.push(splitRow(lines[i]));
        i++;
      }
      out.push(
        `<table class="hub-md-table"><thead><tr>${heads.map((h) => `<th>${h}</th>`).join('')}</tr></thead>`
        + `<tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`
      );
      continue;
    }
    // 无序列表
    if (/^\s*[-*•]\s+/.test(ln)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(`<li>${_hubInlineMd(esc(lines[i].replace(/^\s*[-*•]\s+/, '')))}</li>`);
        i++;
      }
      out.push(`<ul class="hub-list">${items.join('')}</ul>`);
      continue;
    }
    // 有序列表
    if (/^\s*\d+\.\s+/.test(ln)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${_hubInlineMd(esc(lines[i].replace(/^\s*\d+\.\s+/, '')))}</li>`);
        i++;
      }
      out.push(`<ol class="hub-list">${items.join('')}</ol>`);
      continue;
    }
    // 普通段落
    const para = [];
    while (i < lines.length) {
      const cur = lines[i];
      const ct = cur.trim();
      if (!ct || /^\u0000CODEBLOCK_\d+\u0000$/.test(ct) || /^(?:---+|\*\*\*+|___+)$/.test(ct)
          || /^#{1,4}\s+/.test(ct) || ct.startsWith('> ') || /^\s*[-*•]\s+/.test(cur) || /^\s*\d+\.\s+/.test(cur)) {
        break;
      }
      para.push(_hubInlineMd(esc(cur)));
      i++;
    }
    if (para.length) out.push(`<div>${para.join('<br>')}</div>`);
  }
  return out.join('');
}

function _hubRefreshBadge() {
  const badge = $('#badgeHub');
  if (!badge) return;
  const totalPend = (hubState.sessions || []).reduce(
    (acc, s) => acc + Number(s.pending_approvals || 0),
    0
  );
  const running = (hubState.sessions || []).filter(
    (s) => s.status === 'running' || s.status === 'waiting_approval'
  ).length;
  if (totalPend > 0) {
    badge.textContent = String(totalPend);
    badge.className = 'badge warn';
  } else if (running > 0) {
    badge.textContent = '●';
    badge.className = 'badge';
  } else {
    badge.textContent = '';
    badge.className = 'badge';
  }
}

async function refreshHubBadge() {
  try {
    const res = await api('GET', '/api/hub/sessions');
    hubState.sessions = res.sessions || [];
    _hubRefreshBadge();
  } catch { /* ignore */ }
}

async function openHubWithPrompt(promptText) {
  hubState.pendingPrompt = String(promptText || '').trim();
  switchView('hub');
}

async function _hubLoadAll(keepActive) {
  const [infoRes, sessRes, custRes, spRes, bakRes] = await Promise.all([
    api('GET', '/api/hub/info'),
    api('GET', '/api/hub/sessions'),
    api('GET', '/api/hub/customizations').catch(() => null),
    api('GET', '/api/hub/self-patches').catch(() => null),
    api('GET', '/api/hub/backups?limit=12').catch(() => ({ backups: [] })),
  ]);
  hubState.info = infoRes;
  hubState.sessions = sessRes.sessions || [];
  hubState.customizations = custRes;
  hubState.selfPatches = spRes;
  hubState.backups = (bakRes && bakRes.backups) || [];
  _hubRefreshBadge();

  if (!keepActive || !hubState.activeId || !hubState.sessions.some((s) => s.id === hubState.activeId)) {
    if (hubState.sessions.length) {
      hubState.activeId = hubState.sessions[0].id;
    } else {
      const created = await api('POST', '/api/hub/sessions', { title: '新会话' });
      hubState.sessions = [created.session];
      hubState.activeId = created.session.id;
    }
  }
  await _hubLoadDetail(hubState.activeId);
}

async function _hubLoadDetail(sid) {
  if (!sid) {
    hubState.detail = null;
    return;
  }
  const det = await api('GET', `/api/hub/sessions/${encodeURIComponent(sid)}`);
  hubState.detail = det;
  // 同步侧栏列表里该会话的摘要
  const idx = hubState.sessions.findIndex((s) => s.id === sid);
  if (idx >= 0 && det.session) {
    hubState.sessions[idx] = det.session;
  }
  _hubRefreshBadge();
}

function handleHubSSE(ev) {
  if (!ev || !ev.type || !String(ev.type).startsWith('hub_')) return;
  const typ = ev.type;
  const sid = ev.session_id || (ev.session && ev.session.id) || (ev.approval && ev.approval.session_id) || '';

  if (typ === 'hub_session') {
    if (ev.action === 'deleted' && ev.session_id) {
      hubState.sessions = hubState.sessions.filter((s) => s.id !== ev.session_id);
      if (hubState.activeId === ev.session_id) {
        hubState.activeId = hubState.sessions[0] ? hubState.sessions[0].id : '';
        hubState.detail = null;
      }
    } else if (ev.session) {
      const idx = hubState.sessions.findIndex((s) => s.id === ev.session.id);
      if (idx >= 0) hubState.sessions[idx] = ev.session;
      else hubState.sessions.unshift(ev.session);
      if (hubState.detail && hubState.detail.session && hubState.detail.session.id === ev.session.id) {
        hubState.detail.session = ev.session;
        if (ev.effective_llm) hubState.detail.effective_llm = ev.effective_llm;
      }
    }
    _hubRefreshBadge();
    if (state.view === 'hub') _hubPaint();
    return;
  }

  if (typ === 'hub_status' && ev.session) {
    const idx = hubState.sessions.findIndex((s) => s.id === ev.session.id);
    if (idx >= 0) hubState.sessions[idx] = ev.session;
    if (hubState.detail && hubState.detail.session && hubState.detail.session.id === ev.session.id) {
      hubState.detail.session = ev.session;
      if (ev.status === 'idle' || ev.status === 'error') {
        hubState.livePhase = '';
      }
    }
    _hubRefreshBadge();
    if (state.view === 'hub') _hubPaint();
    return;
  }

  if (typ === 'hub_message' && ev.message && sid === hubState.activeId && hubState.detail) {
    const msgs = hubState.detail.messages || [];
    if (!msgs.some((m) => m.id === ev.message.id)) {
      msgs.push(ev.message);
      hubState.detail.messages = msgs;
    }
    const tname = ev.message.role === 'tool' ? String(ev.message.tool_name || '') : '';
    if (['set_custom_qa_rules', 'save_custom_macro', 'delete_custom_macro'].includes(tname)) {
      Promise.all([
        api('GET', '/api/hub/customizations').catch(() => null),
        api('GET', '/api/hub/info').catch(() => null),
      ]).then(([cust, info]) => {
        if (cust) hubState.customizations = cust;
        if (info) hubState.info = info;
        if (state.view === 'hub') _hubPaint(false);
      });
    } else if (['game_patch', 'game_write', 'restore_workspace_backup'].includes(tname)) {
      api('GET', '/api/hub/backups?limit=12').then((bak) => {
        hubState.backups = (bak && bak.backups) || [];
        if (state.view === 'hub') _hubPaint(false);
      }).catch(() => {});
    }
    if (state.view === 'hub') _hubPaint(true);
    return;
  }

  if (typ === 'hub_approval' && ev.approval) {
    const ap = ev.approval;
    if (sid === hubState.activeId && hubState.detail) {
      const list = hubState.detail.approvals || [];
      const idx = list.findIndex((a) => a.id === ap.id);
      if (idx >= 0) list[idx] = ap;
      else list.unshift(ap);
      hubState.detail.approvals = list;
    }
    refreshHubBadge();
    if (ev.action === 'created') {
      toast(`${_hubT('Agent 中台等待审批：')}${ap.tool_name}`);
    }
    if (state.view === 'hub') _hubPaint(true);
    return;
  }

  if (typ === 'hub_self_patch') {
    if (hubState.selfPatches) {
      hubState.selfPatches.restart_required = !!ev.restart_required;
      hubState.selfPatches.restart_files = ev.restart_files || [];
    }
    if (hubState.info) {
      hubState.info.restart_required = !!ev.restart_required;
      hubState.info.restart_files = ev.restart_files || [];
    }
    api('GET', '/api/hub/self-patches').then((sp) => {
      hubState.selfPatches = sp;
      if (state.view === 'hub') _hubPaint(false);
    }).catch(() => {});
    if (ev.restart_required) {
      toast(_hubT('后端源码已更新，请手动点击「重启服务」以生效'));
    }
    return;
  }

  if (typ === 'hub_plan' && sid === hubState.activeId && hubState.detail) {
    hubState.detail.plan = ev.plan || null;
    if (state.view === 'hub') _hubPaint(false);
    return;
  }

  if (typ === 'hub_context' && sid === hubState.activeId && hubState.detail) {
    hubState.detail.context = ev.context || null;
    if (ev.compacted && !ev.manual) {
      toast(`${_hubT('已自动压缩较早上下文')}（${ev.compacted_count || 0} ${_hubT('条')}）`);
    }
    if (state.view === 'hub') _hubPaint(false);
    return;
  }

  if (sid === hubState.activeId) {
    if (typ === 'hub_step') {
      if (ev.phase === 'compacting') {
        hubState.livePhase = _hubT('上下文接近阈值 · 正在滚动压缩归档…');
      } else if (ev.phase === 'recovering') {
        hubState.livePhase = `${_hubT('检测到模型异常输出 · 自动纠错重试')} (${ev.step}/${ev.max_steps})…`;
      } else if (Number(ev.max_steps || 0) > 0) {
        hubState.livePhase = `${_hubT('第')} ${ev.step}/${ev.max_steps} ${_hubT('步 · 规划思考中…')}`;
      } else {
        hubState.livePhase = `${_hubT('第')} ${ev.step} ${_hubT('步 · 规划思考中…')}`;
      }
    } else if (typ === 'hub_tool') {
      hubState.livePhase = ev.phase === 'start'
        ? `${_hubT('正在执行工具：')}${ev.tool} (${ev.risk_level || ''})…`
        : `${_hubT('工具完成：')}${ev.tool} (${ev.duration_ms || 0}ms)`;
    } else if (typ === 'hub_subagent') {
      hubState.livePhase = ev.phase === 'done'
        ? `${_hubT('子 Agent 已返回：')}${ev.role}`
        : `${_hubT('子 Agent 运行中：')}${ev.role}${ev.step ? ` (${ev.step}/${ev.max_steps})` : ''}…`;
    }
    if (state.view === 'hub') {
      const bar = $('#hubLivePhase');
      if (bar) {
        bar.textContent = hubState.livePhase;
        bar.style.display = hubState.livePhase ? '' : 'none';
      }
    }
  }
}

async function renderHub(main) {
  const ep = renderEpoch;
  main.innerHTML = `<div class="empty">${_hubT('正在加载 Agent 中台…')}</div>`;
  try {
    await _hubLoadAll(true);
  } catch (e) {
    if (ep !== renderEpoch) return;
    main.innerHTML = `<div class="card"><div class="notice warn">${esc(e.message)}</div></div>`;
    return;
  }
  if (ep !== renderEpoch) return;
  _hubPaint(true);

  // 若从概览页带着指令跳转过来，自动填入输入框并聚焦
  if (hubState.pendingPrompt) {
    const p = hubState.pendingPrompt;
    hubState.pendingPrompt = '';
    const ta = $('#hubInput');
    if (ta) {
      ta.value = p;
      ta.focus();
    }
  }
}

function _hubRenderMessageItem(m) {
  if (m.role === 'user') {
    return `<div class="hub-msg user">
      <div class="hub-msg-hd"><b>${_hubT('你')}</b><span class="dim">${fmtTime(m.created_at)}</span></div>
      <div class="hub-msg-body">${_hubRenderMarkdown(m.content)}</div>
    </div>`;
  }
  if (m.role === 'assistant') {
    const tcs = Array.isArray(m.tool_calls) ? m.tool_calls : [];
    const tcHtml = tcs.length
      ? `<div class="hub-tc-list">${tcs.map((tc, idx) => {
          const dkey = `tc:${m.id}:${tc.id || idx}`;
          const isOpen = hubState.openDetails.get(dkey) === true;
          return `
          <details class="hub-tc" data-dkey="${esc(dkey)}"${isOpen ? ' open' : ''}>
            <summary><span class="tag">${_hubT('调用工具')}</span> <b class="mono">${esc(tc.name)}</b></summary>
            <pre class="hub-pre">${esc(JSON.stringify(tc.arguments || {}, null, 2))}</pre>
          </details>`;
        }).join('')}</div>`
      : '';
    const errCls = m.meta && m.meta.error ? ' err' : '';
    const modelTag = m.meta && m.meta.model ? `<span class="dim mono" style="font-size:10.5px">${esc(m.meta.model)}</span>` : '';
    const effTag = m.meta && m.meta.reasoning_effort ? `<span class="tag">${_hubT('思考')}: ${esc(m.meta.reasoning_effort)}</span>` : '';
    return `<div class="hub-msg assistant${errCls}">
      <div class="hub-msg-hd">
        <b>Paratranz Agent</b>
        ${modelTag}
        ${effTag}
        ${m.meta && m.meta.protocol === 'json_fallback' ? `<span class="tag">${_hubT('JSON 协议')}</span>` : ''}
        <span class="dim">${fmtTime(m.created_at)}</span>
      </div>
      ${m.content ? `<div class="hub-msg-body">${_hubRenderMarkdown(m.content)}</div>` : ''}
      ${tcHtml}
    </div>`;
  }
  if (m.role === 'tool') {
    const ok = !m.meta || m.meta.ok !== false;
    const dur = m.meta && m.meta.duration_ms != null ? ` · ${m.meta.duration_ms}ms` : '';
    const risk = m.meta && m.meta.risk_level ? ` ${_hubRiskBadge(m.meta.risk_level)}` : '';
    const artTag = m.meta && m.meta.artifact_id ? ` <span class="tag" title="${esc(m.meta.artifact_id)}">${_hubT('已归档')}</span>` : '';
    let pretty = m.content || '';
    try {
      pretty = JSON.stringify(JSON.parse(pretty), null, 2);
    } catch { /* keep raw */ }
    const dkey = `tool:${m.id}`;
    const isOpen = hubState.openDetails.has(dkey) ? hubState.openDetails.get(dkey) : !ok;
    return `<div class="hub-msg tool">
      <details class="hub-tool-card ${ok ? 'ok' : 'fail'}" data-dkey="${esc(dkey)}"${isOpen ? ' open' : ''}>
        <summary>
          <span class="tag ${ok ? 'ok' : 'err'}">${ok ? _hubT('工具返回') : _hubT('工具失败')}</span>
          <b class="mono">${esc(m.tool_name || 'tool')}</b>
          ${risk}${artTag}
          <span class="dim">${esc(dur)} · ${fmtTime(m.created_at)}</span>
        </summary>
        <pre class="hub-pre">${esc(pretty)}</pre>
      </details>
    </div>`;
  }
  return '';
}

function _hubRenderApprovalCard(ap) {
  const isPend = ap.status === 'pending';
  const isL3 = ap.risk_level === 'L3';
  const statusTag = ap.status === 'approved'
    ? `<span class="tag ok">${_hubT('已批准')}</span>`
    : ap.status === 'rejected'
      ? `<span class="tag err">${_hubT('已拒绝')}</span>`
      : ap.status === 'cancelled'
        ? `<span class="tag">${_hubT('已取消')}</span>`
        : `<span class="tag w">${_hubT('待确认')}</span>`;
  return `<div class="hub-approval ${isPend ? 'pending' : 'settled'} ${isL3 ? 'l3' : ''}" data-ap="${esc(ap.id)}">
    <div class="hub-ap-hd">
      ${_hubRiskBadge(ap.risk_level)}
      <b>${esc(ap.title || ap.tool_name)}</b>
      ${statusTag}
      <div class="spacer"></div>
      <span class="dim">${fmtTime(ap.created_at)}</span>
    </div>
    ${ap.summary ? `<div class="hub-ap-sum">${esc(ap.summary)}</div>` : ''}
    ${ap.diff ? `<pre class="hub-diff">${esc(ap.diff)}</pre>`
      : `<pre class="hub-pre">${esc(JSON.stringify(ap.args || {}, null, 2))}</pre>`}
    ${isPend ? `
      <div class="hub-ap-actions">
        ${isL3
          ? `<span class="dim" style="font-size:11.5px;color:var(--err)">${_hubT('L3 极高危操作强制逐次确认，不支持本会话自动放行')}</span>`
          : `<label class="hub-ap-chk"><input type="checkbox" class="ap-allow-sess"> ${_hubT('本会话后续放行同类 L2 操作')}</label>`}
        <div class="spacer"></div>
        <button class="btn danger sm" data-ap-reject="${esc(ap.id)}">${_hubT('拒绝')}</button>
        <button class="btn primary sm" data-ap-approve="${esc(ap.id)}">${_hubT('批准执行')}</button>
      </div>` : (ap.decision_note ? `<div class="dim" style="font-size:11.5px;margin-top:4px">${esc(ap.decision_note)}</div>` : '')}
  </div>`;
}

function _hubPaint(scrollBottom = false) {
  const main = $('#main');
  if (!main || state.view !== 'hub') return;

  const det = hubState.detail;
  const sess = (det && det.session) || null;
  const msgs = (det && det.messages) || [];
  const approvals = (det && det.approvals) || [];
  const pendingApprovals = approvals.filter((a) => a.status === 'pending');
  const info = hubState.info || {};
  const eff = info.effective_models || {};
  const isBusy = !!(sess && (sess.status === 'running' || sess.status === 'waiting_approval'));

  const prevEl = $('#hubInput');
  const prevInput = prevEl ? prevEl.value : '';
  const wasFocused = !!(prevEl && document.activeElement === prevEl);
  const selStart = wasFocused ? prevEl.selectionStart : null;
  const selEnd = wasFocused ? prevEl.selectionEnd : null;
  const prevMsgBox = $('#hubMessages');
  const prevScrollTop = prevMsgBox ? prevMsgBox.scrollTop : 0;

  const sessListHtml = (hubState.sessions || []).map((s) => `
    <div class="hub-sess-item${s.id === hubState.activeId ? ' active' : ''}" data-sid="${esc(s.id)}">
      <div class="hub-sess-title" title="${esc(s.title)}">${esc(s.title || _hubT('新会话'))}</div>
      <div class="hub-sess-meta">
        <span>${s.message_count || 0} ${_hubT('条')}</span>
        ${s.pending_approvals ? `<span class="tag w">${s.pending_approvals} ${_hubT('待审')}</span>` : ''}
        ${s.status === 'running' ? `<span class="tag ok">${_hubT('运行中')}</span>` : ''}
        <button class="hub-sess-del" data-del-sid="${esc(s.id)}" title="${_hubT('删除会话')}">×</button>
      </div>
    </div>`).join('');

  const quickChips = [
    { label: _hubT('全面巡检项目进度与待复核'), text: '先检查当前 ParaTranz 项目整体进度、目录待翻译分布、待复核队列与最近提取/回写记录，给我一份可执行推进建议。' },
    { label: _hubT('翻译 100 条并检查'), text: '帮我翻译 100 条未翻译词条，完成后汇报写入与被拦截情况。' },
    { label: _hubT('分析最近回写拦截'), text: '查一下最近的提取与回写记录，如果有被拦截的词条，委派子 Agent 分析原因并给出建议。' },
    { label: _hubT('查看已挂载本机技能'), text: '列出当前已挂载的本机技能和插件，告诉我哪些对当前游戏汉化最有帮助。' },
  ];

  const toolsList = info.tools || [];
  const activeJobs = (state.jobs || []).filter((j) => j.status === 'running' || j.status === 'queued').slice(0, 6);
  const sp = hubState.selfPatches || {};
  const spEnabled = !!(sp.enabled != null ? sp.enabled : info.self_patch_enabled);
  const restartReq = !!(sp.restart_required || info.restart_required);
  const restartFiles = sp.restart_files || info.restart_files || [];
  const spPatches = sp.patches || [];
  const spActive = spPatches.filter((p) => !p.rolled_back);
  const cust = hubState.customizations || {};
  const qaRules = cust.qa_rules || {};
  const qaRuleCount = (qaRules.extra_placeholders || []).length
    + (qaRules.ignore_placeholders || []).length
    + (qaRules.forbidden_patterns || []).length;
  const macros = cust.macros || [];
  const backups = hubState.backups || [];
  const ctxStats = (det && det.context) || null;
  const ctxPct = ctxStats ? Math.min(100, Math.round((ctxStats.usage_ratio || 0) * 100)) : 0;
  const ctxBarCls = ctxPct >= 95 ? 'err' : (ctxPct >= 75 ? 'warn' : '');
  const ctxDispTok = ctxStats ? (ctxStats.display_tokens || ctxStats.est_tokens || 0) : 0;
  const ctxWinTok = ctxStats ? (ctxStats.context_window_tokens || 128000) : 128000;
  const maxStepsVal = info.max_steps != null ? Number(info.max_steps) : 80;
  const plan = (det && det.plan) || (sess && sess.extra && sess.extra.task_plan) || null;
  const planSteps = (plan && Array.isArray(plan.steps)) ? plan.steps : [];
  const planIcon = (st) => (st === 'completed' ? '✓' : st === 'in_progress' ? '▶' : st === 'blocked' ? '!' : '○');

  const effLlm = (det && det.effective_llm) || {};
  const sessExtra = (sess && sess.extra) || {};
  const upstreamWarn = (sessExtra.upstream_warning && typeof sessExtra.upstream_warning === 'object')
    ? sessExtra.upstream_warning
    : null;
  const sessModelOverride = sessExtra.model_ref || '';
  const sessEffortOverride = sessExtra.reasoning_effort || '';
  const availModels = info.available_models || [];
  const effortChoices = (info.reasoning_efforts || []).filter((e) => e.id);
  const effortLabelMap = {};
  (info.reasoning_efforts || []).forEach((e) => {
    effortLabelMap[e.id] = typeof L === 'function' ? L(e, 'label') : (e.label || e.id);
  });
  const hasEffLlm = !!(det && det.effective_llm);
  const activeModelText = hasEffLlm
    ? (effLlm.model || (effLlm.configured_model ? `${effLlm.configured_model}（${_hubT('不可用')}）` : _hubT('未配置模型')))
    : (eff.agent || _hubT('未配置模型'));
  const activeEffortId = hasEffLlm ? (effLlm.effort || '') : (eff.agent_effort || '');
  const activeSubText = hasEffLlm ? (effLlm.sub_model || '') : (eff.agent_sub || '');
  const routeEffortLabel = eff.agent_effort ? (effortLabelMap[eff.agent_effort] || eff.agent_effort) : _hubT('模型默认');
  const canSend = hasEffLlm ? !!effLlm.usable : !!state.llmReady;
  const overrideBroken = !!(hasEffLlm && sessModelOverride && !effLlm.usable);
  const hasOverrideInList = !sessModelOverride || availModels.some((m) => m.ref === sessModelOverride);
  const quickModelOpts = [
    `<option value="" ${!sessModelOverride ? 'selected' : ''}>${_hubT('模型：跟随路由')}（${esc(eff.agent || _hubT('未配置'))}）</option>`,
    ...(!hasOverrideInList
      ? [`<option value="${esc(sessModelOverride)}" selected>${esc(sessModelOverride)}（${_hubT('不存在')}）</option>`]
      : []),
    ...availModels.map((m) => `<option value="${esc(m.ref)}" ${sessModelOverride === m.ref ? 'selected' : ''}>${esc(m.label)}${m.usable ? '' : `（${_hubT('不可用')}）`}</option>`),
  ].join('');
  const quickEffortOpts = [
    `<option value="" ${!sessEffortOverride ? 'selected' : ''}>${_hubT('思考：跟随路由')}（${esc(routeEffortLabel)}）</option>`,
    ...effortChoices.map((e) => `<option value="${esc(e.id)}" ${sessEffortOverride === e.id ? 'selected' : ''}>${_hubT('思考：')}${esc(typeof L === 'function' ? L(e, 'label') : e.label)}</option>`),
  ].join('');

  main.innerHTML = `
    <div class="hub-shell${hubState.rightOpen ? '' : ' right-collapsed'}">
      <aside class="hub-left">
        <div class="hub-left-hd">
          <b>${_hubT('会话')}</b>
          <button class="btn primary sm" id="hubNewSess">+ ${_hubT('新建')}</button>
        </div>
        <div class="hub-sess-list">${sessListHtml || `<div class="empty">${_hubT('暂无会话')}</div>`}</div>
        <div class="hub-left-ft">
          <button class="btn sm" id="hubOpenMem" style="width:100%">${_hubT('项目长期记忆')}</button>
        </div>
      </aside>

      <section class="hub-center">
        <div class="hub-topbar">
          <div class="hub-title-wrap">
            <b id="hubTitleText">${esc(sess ? sess.title : _hubT('Agent 中台'))}</b>
            ${sess ? _hubStatusBadge(sess.status) : ''}
            <span class="dim mono" style="font-size:11px" title="${_hubT('主 Agent 模型 / 思考档位 / 子 Agent 模型')}">
              ${esc(activeModelText)}${activeEffortId ? ` · ${_hubT('思考')}: ${esc(activeEffortId)}` : ''}${activeSubText ? ` · sub: ${esc(activeSubText)}` : ''}
            </span>
          </div>
          <div class="spacer"></div>
          <button class="btn sm" id="hubToggleRight">${hubState.rightOpen ? _hubT('收起右侧') : _hubT('控制台')}</button>
        </div>

        <div class="hub-gamebar">
          <span class="dim" style="font-size:12px;white-space:nowrap">${_hubT('游戏目录')}</span>
          <input class="field sm" id="hubGameDir" style="flex:1;min-width:0"
            placeholder="${_hubT('可选：绑定本地游戏源码/资源根目录，供 Agent 查阅与调整提取/回写')}"
            value="${esc(sess ? (sess.game_dir || '') : '')}">
          ${browseBtnHtml('#hubGameDir', { kind: 'dir', title: '选择游戏目录', label: '浏览…' })}
          <button class="btn sm" id="hubSaveGameDir">${_hubT('绑定')}</button>
        </div>

        ${restartReq ? `
          <div class="notice warn" style="margin:8px 12px 0;display:flex;align-items:center;gap:10px;flex-wrap:wrap">
            <div style="flex:1;min-width:200px">
              <b>${_hubT('后端源码已修改，需手动重启生效')}</b>
              <span class="dim mono" style="font-size:11px;margin-left:6px">${esc(restartFiles.join(', '))}</span>
            </div>
            <button class="btn primary sm" id="hubRestartBtn">${_hubT('重启服务')}</button>
          </div>` : ''}

        ${upstreamWarn && upstreamWarn.message ? `
          <div class="notice warn" style="margin:8px 12px 0;font-size:12px;line-height:1.5">
            <b>⚠ ${_hubT('上游网关异常告警')}</b>：${esc(upstreamWarn.message)}
          </div>` : ''}

        <div class="hub-messages" id="hubMessages">
          ${msgs.length ? msgs.map(_hubRenderMessageItem).join('') : `
            <div class="hub-welcome">
              <h2>${_hubT('Paratranz Agent 全局中台')}</h2>
              <p class="muted">${_hubT('在这里你可以用自然语言直接指挥整个汉化软件：编排流水线、委派子 Agent 深度调研、查阅项目与日志、以及按需调整本机汉化工作流。')}</p>
              <div class="hub-chips">
                ${quickChips.map((c) => `<button class="btn sm hub-chip" data-chip="${esc(c.text)}">${esc(c.label)}</button>`).join('')}
              </div>
            </div>`}
          ${pendingApprovals.map(_hubRenderApprovalCard).join('')}
          <div class="hub-live" id="hubLivePhase" style="${hubState.livePhase ? '' : 'display:none'}">${esc(hubState.livePhase)}</div>
        </div>

        ${canSend ? '' : `
          <div class="notice warn" style="margin:8px 12px 0">
            ${overrideBroken
              ? `<b>${_hubT('当前会话指定的模型不可用')}</b>：<span class="mono">${esc(sessModelOverride)}</span>（${esc(effLlm.model_note || '')}）。${_hubT('请在下方切换可用模型或恢复跟随路由。')}`
              : `<b>${_hubT('尚未配置模型 API')}</b>：${_hubT('请先到「模型」页填写源、模型与 API Key，中台才能开始对话。')} <a href="#" id="hubGoModels">${_hubT('去配置')}</a>`}
          </div>`}

        <div class="hub-composer">
          <textarea class="field" id="hubInput" rows="3"
            placeholder="${_hubT('输入指令（Ctrl+Enter 发送）… 例如：帮我巡检进度并优先翻完待翻译最多的目录')}"
            ${!canSend ? 'disabled' : ''}>${esc(prevInput)}</textarea>
          <div class="hub-composer-acts">
            <select class="field sm hub-quick-sel hub-quick-model" id="hubModelQuick" title="${_hubT('快速切换当前会话使用的模型')}">
              ${quickModelOpts}
            </select>
            <select class="field sm hub-quick-sel hub-quick-effort" id="hubEffortQuick" title="${_hubT('快速切换当前会话的思考档位')}">
              ${quickEffortOpts}
            </select>
            <span class="dim" style="font-size:11px;white-space:nowrap">${esc(_hubModeLabel(sess ? sess.permission_mode : 'balanced'))}</span>
            <div class="spacer"></div>
            ${isBusy
              ? `<button class="btn danger" id="hubStop">${_hubT('停止')}</button>`
              : `<button class="btn primary" id="hubSend" ${!canSend ? 'disabled' : ''}>${_hubT('发送')}</button>`}
          </div>
        </div>
      </section>

      <aside class="hub-right">
        <div class="hub-rsec">
          <h4>${_hubT('当前任务计划')} ${planSteps.length ? `<span class="cnt">${planSteps.filter((x) => x.status === 'completed').length}/${planSteps.length}</span>` : ''}</h4>
          ${plan && (plan.goal || planSteps.length) ? `
            ${plan.goal ? `<div class="hub-plan-goal">${esc(plan.goal)}</div>` : ''}
            <div class="hub-plan-list">
              ${planSteps.map((st) => `
                <div class="hub-plan-item ${esc(st.status || 'pending')}" title="${esc(st.detail || '')}">
                  <span class="hub-plan-st">${planIcon(st.status)}</span>
                  <span>${esc(st.title || '')}</span>
                </div>`).join('')}
            </div>
            ${plan.notes ? `<div class="dim" style="font-size:11px;margin-top:4px">${esc(plan.notes)}</div>` : ''}
          ` : `<div class="dim" style="font-size:11px">${_hubT('复杂多步任务执行时将自动在此持久化跟踪计划，防止长对话遗忘。')}</div>`}
        </div>

        <div class="hub-rsec">
          <h4>
            ${_hubT('上下文窗口')}
            ${ctxStats ? `<span class="cnt">${_hubFmtTok(ctxWinTok)} · ${ctxPct}%</span>` : ''}
          </h4>
          ${ctxStats ? `
            <div class="hub-ctx-bar"><i class="${ctxBarCls}" style="width:${Math.max(2, ctxPct)}%"></i></div>
            <div class="dim" style="font-size:11px;margin-top:4px;line-height:1.5">
              ${ctxStats.tokens_measured ? _hubT('实测占用') : _hubT('估算占用')}：${ctxStats.tokens_measured ? '' : '~'}${_hubFmtTok(ctxDispTok)} / ${_hubFmtTok(ctxStats.soft_budget_tokens || 0)} ${_hubT('压缩阈值')}（${_hubT('总窗')} ${_hubFmtTok(ctxWinTok)} · ${_hubWinSourceLabel(ctxStats.window_source)}）
              ${ctxStats.micro_compacted_tools ? ` · ${_hubT('微压缩')} ${ctxStats.micro_compacted_tools}` : ''}
              ${ctxStats.has_summary ? ` · ${_hubT('已含摘要')}` : ''}
            </div>
            ${upstreamWarn ? `<div style="font-size:11px;color:var(--warn);margin-top:4px">⚠ ${_hubT('上游实测')} ${_hubFmtTok(upstreamWarn.reported_prompt_tokens || 0)} tok ${_hubT('远低于本地发送，疑似中转站截断')}</div>` : ''}
          ` : ''}
          <div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap">
            <button class="btn sm" id="hubCompactBtn" ${isBusy ? 'disabled' : ''}>${_hubT('压缩上下文')}</button>
            ${sess && sess.summary ? `<button class="btn sm" id="hubViewSummaryBtn">${_hubT('查看摘要')}</button>` : ''}
          </div>
        </div>

        <div class="hub-rsec">
          <h4>${_hubT('单轮最大步数')} <span class="cnt">${maxStepsVal === 0 ? _hubT('不限') : `${maxStepsVal}`}</span></h4>
          <div style="display:flex;gap:6px;align-items:center">
            <input class="field sm" id="hubMaxStepsInput" type="number" min="0" max="300" step="1"
              value="${esc(String(maxStepsVal))}" style="width:90px">
            <button class="btn sm" id="hubSaveMaxSteps">${_hubT('应用')}</button>
          </div>
          <div class="dim" style="font-size:11px;margin-top:4px">
            ${_hubT('0 = 不按固定步数打断（仍内置重复死循环熔断保护）；可在「模型」页为指定模型填写真实上下文窗口。')}
          </div>
        </div>

        <div class="hub-rsec">
          <h4>${_hubT('会话权限档位')}</h4>
          <select class="field" id="hubPermMode">
            <option value="strict" ${sess && sess.permission_mode === 'strict' ? 'selected' : ''}>${_hubT('谨慎（L1/L2/L3 均审批）')}</option>
            <option value="balanced" ${!sess || sess.permission_mode === 'balanced' ? 'selected' : ''}>${_hubT('标准（L0/L1 自动，L2/L3 审批）')}</option>
            <option value="autonomous" ${sess && sess.permission_mode === 'autonomous' ? 'selected' : ''}>${_hubT('自主（L0~L2 自动，仅 L3 审批）')}</option>
          </select>
          <div class="dim" style="font-size:11px;margin-top:5px">
            ${_hubT('L3 极高危（原地覆盖游戏目录、减量删平台数据、修改软件源码）始终强制逐次确认。')}
          </div>
        </div>

        <div class="hub-rsec">
          <h4>${_hubT('工具调用协议')}</h4>
          <select class="field" id="hubToolsProto">
            <option value="auto" ${!sess || !(sess.extra && sess.extra.tools_protocol === 'json_fallback') ? 'selected' : ''}>${_hubT('自动协商（原生优先，异常降级 JSON）')}</option>
            <option value="json_fallback" ${sess && sess.extra && sess.extra.tools_protocol === 'json_fallback' ? 'selected' : ''}>${_hubT('强制 JSON 协议（兼容忽略 tools 的中转站）')}</option>
          </select>
        </div>

        <div class="hub-rsec">
          <h4>${_hubT('运行中后台任务')} <span class="cnt">${activeJobs.length}</span></h4>
          ${activeJobs.length
            ? activeJobs.map((j) => `<div class="hub-rrow"><span class="status ${esc(j.status)}">${esc(j.status)}</span> <span class="mono">${esc(j.tool)}</span></div>`).join('')
            : `<div class="dim" style="font-size:11.5px">${_hubT('当前无排队或运行中的流水线任务')}</div>`}
        </div>

        <div class="hub-rsec">
          <h4>${_hubT('Layer 1 热插拔定制')} <span class="cnt">${qaRuleCount + macros.length}</span></h4>
          <div class="hub-rrow" style="justify-content:space-between">
            <span>${_hubT('自定义 QA 规则')}：<b>${qaRuleCount}</b></span>
            <button class="btn sm" id="hubEditQaRules">${_hubT('编辑')}</button>
          </div>
          ${macros.length
            ? macros.map((m) => `
              <div class="hub-rrow" style="justify-content:space-between">
                <span class="mono" style="font-size:11px;overflow:hidden;text-overflow:ellipsis" title="${esc(m.description || m.id)}">macro_${esc(m.id)}</span>
                <button class="btn sm danger" data-del-macro="${esc(m.id)}" style="padding:1px 6px;font-size:11px">×</button>
              </div>`).join('')
            : `<div class="dim" style="font-size:11px">${_hubT('暂无自定义宏（可让 Agent 帮你创建）')}</div>`}
        </div>

        <div class="hub-rsec">
          <h4>${_hubT('Layer 2 软件源码自修改')} <span class="tag ${spEnabled ? 'err' : ''}">${spEnabled ? _hubT('已解锁') : _hubT('关闭')}</span></h4>
          <label class="hub-ap-chk" style="margin-bottom:6px">
            <input type="checkbox" id="hubSelfPatchToggle" ${spEnabled ? 'checked' : ''}>
            <span>${_hubT('允许自修改本地源码（高危）')}</span>
          </label>
          ${spActive.length ? `
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
              <span class="dim" style="font-size:11px">${_hubT('生效补丁')}：${spActive.length}</span>
              <div class="spacer"></div>
              <button class="btn sm danger" id="hubRollbackAllSp">${_hubT('全部回滚')}</button>
            </div>
            ${spActive.slice(0, 6).map((p) => `
              <div class="hub-rrow" style="justify-content:space-between;gap:4px">
                <span class="mono" style="font-size:10.5px;overflow:hidden;text-overflow:ellipsis" title="${esc(p.rel_path)}">${esc(p.rel_path)}</span>
                <span>
                  <button class="btn sm" data-sp-diff="${esc(p.patch_id)}" style="padding:1px 5px;font-size:10.5px">Diff</button>
                  <button class="btn sm danger" data-sp-rb="${esc(p.patch_id)}" style="padding:1px 5px;font-size:10.5px">${_hubT('回滚')}</button>
                </span>
              </div>`).join('')}` : `<div class="dim" style="font-size:11px">${_hubT('暂无生效的源码补丁；命令行急救：')}<code>ptz self-patch rollback --all</code></div>`}
        </div>

        ${backups.length ? `
          <div class="hub-rsec">
            <h4>${_hubT('游戏目录备份')} <span class="cnt">${backups.length}</span></h4>
            ${backups.slice(0, 5).map((b) => `
              <div class="hub-rrow" style="justify-content:space-between">
                <span class="mono" style="font-size:10.5px;overflow:hidden;text-overflow:ellipsis" title="${esc(b.rel_path)}">${esc(b.rel_path)}</span>
                <button class="btn sm" data-bak-restore="${esc(b.backup_id)}" style="padding:1px 6px;font-size:10.5px">${_hubT('还原')}</button>
              </div>`).join('')}
          </div>` : ''}

        <div class="hub-rsec">
          <h4>${_hubT('已挂载中台工具')} <span class="cnt">${toolsList.length}</span></h4>
          <div class="hub-tool-tags">
            ${toolsList.map((tl) => `<span class="tag" title="${esc(tl.description)}">${esc(tl.name)}</span>`).join('')}
          </div>
        </div>

        ${approvals.length ? `
          <div class="hub-rsec">
            <h4>${_hubT('审批记录')} <span class="cnt">${approvals.length}</span></h4>
            ${approvals.slice(0, 6).map((a) => `
              <div class="hub-rrow">
                ${_hubRiskBadge(a.risk_level)}
                <span class="mono" style="font-size:11px">${esc(a.tool_name)}</span>
                <span class="dim" style="font-size:11px">${esc(a.status)}</span>
              </div>`).join('')}
          </div>` : ''}
      </aside>
    </div>`;

  if (typeof wireBrowseButtons === 'function') wireBrowseButtons(main);
  if (typeof translateDom === 'function') translateDom(main);
  _hubBindEvents(main);

  const box = $('#hubMessages');
  if (box) {
    box.scrollTop = scrollBottom ? box.scrollHeight : prevScrollTop;
  }
  if (wasFocused) {
    const nextEl = $('#hubInput');
    if (nextEl && !nextEl.disabled) {
      nextEl.focus();
      try {
        if (selStart != null && selEnd != null) nextEl.setSelectionRange(selStart, selEnd);
      } catch { /* ignore */ }
    }
  }
}

function _hubBindEvents(main) {
  const newBtn = $('#hubNewSess');
  if (newBtn) {
    newBtn.onclick = async () => {
      try {
        const res = await api('POST', '/api/hub/sessions', { title: '新会话' });
        hubState.sessions.unshift(res.session);
        hubState.activeId = res.session.id;
        await _hubLoadDetail(hubState.activeId);
        _hubPaint(true);
      } catch (e) { toast(e.message, true); }
    };
  }

  main.querySelectorAll('.hub-sess-item').forEach((el) => {
    el.onclick = async (ev) => {
      if (ev.target.closest('[data-del-sid]')) return;
      const sid = el.dataset.sid;
      if (!sid || sid === hubState.activeId) return;
      hubState.activeId = sid;
      hubState.livePhase = '';
      try {
        await _hubLoadDetail(sid);
        _hubPaint(true);
      } catch (e) { toast(e.message, true); }
    };
  });

  main.querySelectorAll('[data-del-sid]').forEach((btn) => {
    btn.onclick = async (ev) => {
      ev.stopPropagation();
      const sid = btn.dataset.delSid;
      const ok = typeof askConfirm === 'function'
        ? await askConfirm(_hubT('删除该中台会话及其历史消息？'))
        : true;
      if (!ok) return;
      try {
        await api('DELETE', `/api/hub/sessions/${encodeURIComponent(sid)}`);
        await _hubLoadAll(true);
        _hubPaint(true);
      } catch (e) { toast(e.message, true); }
    };
  });

  const toggleR = $('#hubToggleRight');
  if (toggleR) {
    toggleR.onclick = () => {
      hubState.rightOpen = !hubState.rightOpen;
      _hubPaint(false);
    };
  }

  const goM = $('#hubGoModels');
  if (goM) goM.onclick = (e) => { e.preventDefault(); switchView('models'); };

  const persistGameDir = async () => {
    if (!hubState.activeId) return;
    const val = ($('#hubGameDir') ? $('#hubGameDir').value : '').trim();
    try {
      const res = await api('PATCH', `/api/hub/sessions/${encodeURIComponent(hubState.activeId)}`, { game_dir: val });
      if (hubState.detail) hubState.detail.session = res.session;
      toast(val ? _hubT('已绑定游戏目录') : _hubT('已清空游戏目录'));
    } catch (e) { toast(e.message, true); }
  };
  const saveDir = $('#hubSaveGameDir');
  if (saveDir) saveDir.onclick = persistGameDir;
  const gameDirInput = $('#hubGameDir');
  if (gameDirInput) {
    gameDirInput.addEventListener('change', () => {
      // 通过系统原生「浏览…」选好目录后会派发 change，自动帮用户绑定到当前会话
      const cur = (hubState.detail && hubState.detail.session && hubState.detail.session.game_dir) || '';
      if ((gameDirInput.value || '').trim() !== cur) persistGameDir();
    });
  }

  const permSel = $('#hubPermMode');
  if (permSel) {
    permSel.onchange = async () => {
      if (!hubState.activeId) return;
      try {
        const res = await api('PATCH', `/api/hub/sessions/${encodeURIComponent(hubState.activeId)}`, { permission_mode: permSel.value });
        if (hubState.detail) hubState.detail.session = res.session;
        toast(_hubT('已切换会话权限档位'));
        _hubPaint(false);
      } catch (e) { toast(e.message, true); }
    };
  }

  const protoSel = $('#hubToolsProto');
  if (protoSel) {
    protoSel.onchange = async () => {
      if (!hubState.activeId) return;
      try {
        const res = await api('PATCH', `/api/hub/sessions/${encodeURIComponent(hubState.activeId)}`, { tools_protocol: protoSel.value });
        if (hubState.detail) {
          hubState.detail.session = res.session;
          if (res.effective_llm) hubState.detail.effective_llm = res.effective_llm;
        }
        toast(_hubT('已切换工具调用协议'));
        _hubPaint(false);
      } catch (e) { toast(e.message, true); }
    };
  }

  const modelQuick = $('#hubModelQuick');
  if (modelQuick) {
    modelQuick.onchange = async () => {
      const sid = hubState.activeId;
      if (!sid) return;
      try {
        const res = await api('PATCH', `/api/hub/sessions/${encodeURIComponent(sid)}`, { model_ref: modelQuick.value });
        if (hubState.detail && hubState.activeId === sid) {
          hubState.detail.session = res.session;
          if (res.effective_llm) hubState.detail.effective_llm = res.effective_llm;
          if (res.context) hubState.detail.context = res.context;
        }
        toast(modelQuick.value ? `${_hubT('已切换会话模型：')}${modelQuick.value}` : _hubT('已恢复跟随任务路由模型'));
        _hubPaint(false);
      } catch (e) {
        toast(e.message, true);
        _hubPaint(false);
      }
    };
  }

  const saveMaxStepsBtn = $('#hubSaveMaxSteps');
  if (saveMaxStepsBtn) {
    saveMaxStepsBtn.onclick = async () => {
      const inp = $('#hubMaxStepsInput');
      const raw = Number(inp ? inp.value : 80);
      if (!Number.isInteger(raw) || raw < 0 || raw > 300 || raw === 1) {
        toast(_hubT('单轮最大步数需为 0（不限）或 2~300 的整数'), true);
        return;
      }
      try {
        await api('PUT', '/api/settings', { hub_max_steps: raw });
        if (hubState.info) hubState.info.max_steps = raw;
        if (state.settings) state.settings.hub_max_steps = raw;
        toast(raw === 0 ? _hubT('已设为不限步数（保留死循环熔断保护）') : `${_hubT('单轮最大步数已更新为')} ${raw}`);
        _hubPaint(false);
      } catch (e) {
        toast(e.message, true);
      }
    };
  }

  const effortQuick = $('#hubEffortQuick');
  if (effortQuick) {
    effortQuick.onchange = async () => {
      const sid = hubState.activeId;
      if (!sid) return;
      try {
        const res = await api('PATCH', `/api/hub/sessions/${encodeURIComponent(sid)}`, { reasoning_effort: effortQuick.value });
        if (hubState.detail && hubState.activeId === sid) {
          hubState.detail.session = res.session;
          if (res.effective_llm) hubState.detail.effective_llm = res.effective_llm;
        }
        toast(effortQuick.value ? `${_hubT('已切换思考档位：')}${effortQuick.value}` : _hubT('已恢复跟随任务路由思考档位'));
        _hubPaint(false);
      } catch (e) {
        toast(e.message, true);
        _hubPaint(false);
      }
    };
  }

  const compactBtn = $('#hubCompactBtn');
  if (compactBtn) {
    compactBtn.onclick = async () => {
      const sid = hubState.activeId;
      if (!sid) return;
      compactBtn.disabled = true;
      compactBtn.textContent = _hubT('压缩中…');
      try {
        const res = await api('POST', `/api/hub/sessions/${encodeURIComponent(sid)}/compact`);
        if (hubState.activeId === sid) {
          await _hubLoadDetail(sid);
          _hubPaint(false);
        }
        if (res.compacted) {
          toast(`${_hubT('上下文已压缩归档')}（${res.compacted_count || 0} ${_hubT('条')}）`);
        } else {
          toast(res.reason || _hubT('当前对话较短，无需压缩'));
        }
      } catch (e) {
        toast(e.message, true);
      } finally {
        const curBtn = $('#hubCompactBtn');
        if (curBtn) {
          curBtn.disabled = false;
          curBtn.textContent = _hubT('压缩上下文');
        }
      }
    };
  }

  const viewSumBtn = $('#hubViewSummaryBtn');
  if (viewSumBtn) {
    viewSumBtn.onclick = async () => {
      if (!hubState.activeId) return;
      try {
        const res = await api('GET', `/api/hub/sessions/${encodeURIComponent(hubState.activeId)}/context`);
        _hubShowTextModal(_hubT('较早对话交接摘要'), res.summary || _hubT('暂无压缩摘要'));
      } catch (e) { toast(e.message, true); }
    };
  }

  const sendFn = async () => {
    if (!hubState.activeId || hubState.sending) return;
    const ta = $('#hubInput');
    const text = (ta ? ta.value : '').trim();
    if (!text) return;
    hubState.sending = true;
    try {
      const gdir = ($('#hubGameDir') ? $('#hubGameDir').value : '').trim();
      if (ta) ta.value = '';
      await api('POST', `/api/hub/sessions/${encodeURIComponent(hubState.activeId)}/messages`, {
        text,
        game_dir: gdir,
      });
      await _hubLoadDetail(hubState.activeId);
      _hubPaint(true);
    } catch (e) {
      toast(e.message, true);
    } finally {
      hubState.sending = false;
    }
  };

  const sendBtn = $('#hubSend');
  if (sendBtn) sendBtn.onclick = sendFn;
  const inputEl = $('#hubInput');
  if (inputEl) {
    inputEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        sendFn();
      }
    });
  }

  const stopBtn = $('#hubStop');
  if (stopBtn) {
    stopBtn.onclick = async () => {
      if (!hubState.activeId) return;
      try {
        await api('POST', `/api/hub/sessions/${encodeURIComponent(hubState.activeId)}/stop`);
        toast(_hubT('已发送停止请求'));
      } catch (e) { toast(e.message, true); }
    };
  }

  main.querySelectorAll('.hub-chip').forEach((b) => {
    b.onclick = () => {
      const ta = $('#hubInput');
      if (ta && !ta.disabled) {
        ta.value = b.dataset.chip || '';
        sendFn();
      }
    };
  });

  main.querySelectorAll('[data-ap-approve]').forEach((b) => {
    b.onclick = async () => {
      const aid = b.dataset.apApprove;
      const card = b.closest('.hub-approval');
      const chk = card ? card.querySelector('.ap-allow-sess') : null;
      b.disabled = true;
      try {
        await api('POST', `/api/hub/approvals/${encodeURIComponent(aid)}`, {
          decision: 'approve',
          allow_session: !!(chk && chk.checked),
        });
        await _hubLoadDetail(hubState.activeId);
        _hubPaint(true);
      } catch (e) {
        b.disabled = false;
        toast(e.message, true);
      }
    };
  });

  main.querySelectorAll('[data-ap-reject]').forEach((b) => {
    b.onclick = async () => {
      const aid = b.dataset.apReject;
      b.disabled = true;
      try {
        await api('POST', `/api/hub/approvals/${encodeURIComponent(aid)}`, {
          decision: 'reject',
          note: '用户在审批卡中拒绝执行',
        });
        await _hubLoadDetail(hubState.activeId);
        _hubPaint(true);
      } catch (e) {
        b.disabled = false;
        toast(e.message, true);
      }
    };
  });

  const memBtn = $('#hubOpenMem');
  if (memBtn) memBtn.onclick = _hubOpenMemoryModal;

  main.querySelectorAll('details[data-dkey]').forEach((d) => {
    d.addEventListener('toggle', () => {
      hubState.openDetails.set(d.dataset.dkey, d.open);
    });
  });

  const qaBtn = $('#hubEditQaRules');
  if (qaBtn) qaBtn.onclick = _hubOpenQaRulesModal;

  main.querySelectorAll('[data-del-macro]').forEach((b) => {
    b.onclick = async () => {
      const mid = b.dataset.delMacro;
      const ok = typeof askConfirm === 'function' ? await askConfirm(`${_hubT('删除自定义宏')} ${mid}？`) : true;
      if (!ok) return;
      try {
        await api('DELETE', `/api/hub/customizations/macros/${encodeURIComponent(mid)}`);
        await _hubLoadAll(true);
        _hubPaint(false);
        toast(_hubT('已删除自定义宏'));
      } catch (e) { toast(e.message, true); }
    };
  });

  const spToggle = $('#hubSelfPatchToggle');
  if (spToggle) {
    spToggle.onchange = async () => {
      const want = spToggle.checked;
      if (want) {
        const ok = await _hubConfirmSelfPatchRisk();
        if (!ok) {
          spToggle.checked = false;
          return;
        }
      }
      try {
        await api('PUT', '/api/settings', { hub_self_patch_enabled: want });
        if (state.settings) state.settings.hub_self_patch_enabled = want;
        await _hubLoadAll(true);
        _hubPaint(false);
        toast(want ? _hubT('已开启 Layer 2 源码自修改（所有源码修改仍强制走 L3 审批卡）') : _hubT('已关闭 Layer 2 源码自修改'));
      } catch (e) {
        spToggle.checked = !want;
        toast(e.message, true);
      }
    };
  }

  main.querySelectorAll('[data-sp-diff]').forEach((b) => {
    b.onclick = async () => {
      try {
        const res = await api('GET', `/api/hub/self-patches/${encodeURIComponent(b.dataset.spDiff)}/diff`);
        _hubShowTextModal(`Diff · ${b.dataset.spDiff}`, res.diff || '');
      } catch (e) { toast(e.message, true); }
    };
  });

  main.querySelectorAll('[data-sp-rb]').forEach((b) => {
    b.onclick = async () => {
      const pid = b.dataset.spRb;
      const ok = typeof askConfirm === 'function' ? await askConfirm(`${_hubT('回滚源码补丁')} ${pid}？`) : true;
      if (!ok) return;
      try {
        await api('POST', `/api/hub/self-patches/${encodeURIComponent(pid)}/rollback`);
        await _hubLoadAll(true);
        _hubPaint(false);
        toast(_hubT('源码补丁已回滚'));
      } catch (e) { toast(e.message, true); }
    };
  });

  const rbAllBtn = $('#hubRollbackAllSp');
  if (rbAllBtn) {
    rbAllBtn.onclick = async () => {
      const ok = typeof askConfirm === 'function' ? await askConfirm(_hubT('确认一键回滚全部生效中的 Layer 2 源码补丁？')) : true;
      if (!ok) return;
      try {
        await api('POST', '/api/hub/self-patches/rollback-all');
        await _hubLoadAll(true);
        _hubPaint(false);
        toast(_hubT('已回滚全部源码补丁'));
      } catch (e) { toast(e.message, true); }
    };
  }

  const restartBtn = $('#hubRestartBtn');
  if (restartBtn) {
    restartBtn.onclick = () => _hubTriggerRestart(restartBtn);
  }

  main.querySelectorAll('[data-bak-restore]').forEach((b) => {
    b.onclick = async () => {
      const bid = b.dataset.bakRestore;
      const ok = typeof askConfirm === 'function' ? await askConfirm(`${_hubT('还原游戏工作区备份')} ${bid}？`) : true;
      if (!ok) return;
      try {
        const r = await api('POST', `/api/hub/backups/${encodeURIComponent(bid)}/restore`);
        toast(`${_hubT('已还原：')}${r.path || bid}`);
      } catch (e) { toast(e.message, true); }
    };
  });
}

function _hubShowTextModal(title, text) {
  const overlay = document.createElement('div');
  overlay.className = 'modal-bg';
  overlay.innerHTML = `
    <div class="modal" style="max-width:780px;width:92vw">
      <h3>${esc(title)}</h3>
      <pre class="hub-diff" style="max-height:60vh">${esc(text)}</pre>
      <div class="row" style="margin-top:10px;justify-content:flex-end">
        <button class="btn primary" id="hubTxtClose">${_hubT('关闭')}</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  overlay.querySelector('#hubTxtClose').onclick = () => overlay.remove();
}

function _hubConfirmSelfPatchRisk() {
  return new Promise((resolve) => {
    const overlay = document.createElement('div');
    overlay.className = 'modal-bg';
    overlay.innerHTML = `
      <div class="modal" style="max-width:560px;width:92vw">
        <h3 style="color:var(--err)">⚠ ${_hubT('开启 Layer 2 本地软件源码自修改（高危）')}</h3>
        <div class="notice warn" style="margin:8px 0;font-size:12.5px;line-height:1.6">
          ${_hubT('开启后，Agent 可在经过 L3 Diff 审批卡确认后直接修改本机 Paratranz Agent 的 Python 后端与 WebUI 源码。每次写入前都会自动快照并做语法检查；若界面被改坏，可随时在终端运行')}
          <code>ptz self-patch rollback --all</code> ${_hubT('秒级恢复。')}
        </div>
        <label class="hub-ap-chk" style="margin:10px 0">
          <input type="checkbox" id="spRiskAck">
          <span>${_hubT('我已了解源码自修改风险并知晓命令行回滚方式，后果自负')}</span>
        </label>
        <div class="row" style="margin-top:12px;justify-content:flex-end">
          <button class="btn" id="spRiskCancel">${_hubT('取消')}</button>
          <button class="btn danger" id="spRiskOk" disabled>${_hubT('请阅读（5s）')}</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    if (typeof translateDom === 'function') translateDom(overlay);
    const ack = overlay.querySelector('#spRiskAck');
    const okBtn = overlay.querySelector('#spRiskOk');
    const cancelBtn = overlay.querySelector('#spRiskCancel');
    let left = 5;
    const syncBtn = () => {
      okBtn.disabled = left > 0 || !ack.checked;
      okBtn.textContent = left > 0 ? `${_hubT('请阅读')}（${left}s）` : _hubT('确认开启');
    };
    const timer = setInterval(() => {
      left = Math.max(0, left - 1);
      syncBtn();
      if (left <= 0) clearInterval(timer);
    }, 1000);
    ack.onchange = syncBtn;
    cancelBtn.onclick = () => { clearInterval(timer); overlay.remove(); resolve(false); };
    okBtn.onclick = () => { clearInterval(timer); overlay.remove(); resolve(true); };
  });
}

async function _hubOpenQaRulesModal() {
  let cust;
  try {
    cust = await api('GET', '/api/hub/customizations');
  } catch (e) {
    toast(e.message, true);
    return;
  }
  const overlay = document.createElement('div');
  overlay.className = 'modal-bg';
  overlay.innerHTML = `
    <div class="modal" style="max-width:720px;width:92vw">
      <h3>${_hubT('Layer 1 项目专属 QA 规则（热生效）')}</h3>
      <p class="muted" style="margin:0 0 8px;font-size:12px">
        ${_hubT('JSON 格式，支持 extra_placeholders（额外占位符正则）、ignore_placeholders（免检占位符或 re:正则）、forbidden_patterns（禁用模式）。')}
      </p>
      <textarea class="field mono" id="hubQaJson" rows="14" style="width:100%;font-size:12px">${esc(JSON.stringify(cust.qa_rules || {}, null, 2))}</textarea>
      <div class="row" style="margin-top:10px;justify-content:flex-end">
        <button class="btn" id="hubQaCancel">${_hubT('取消')}</button>
        <button class="btn primary" id="hubQaSave">${_hubT('保存并热生效')}</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  if (typeof translateDom === 'function') translateDom(overlay);
  overlay.querySelector('#hubQaCancel').onclick = () => overlay.remove();
  overlay.querySelector('#hubQaSave').onclick = async () => {
    try {
      const parsed = JSON.parse(overlay.querySelector('#hubQaJson').value || '{}');
      await api('PUT', '/api/hub/customizations/qa-rules', parsed);
      await _hubLoadAll(true);
      _hubPaint(false);
      toast(_hubT('自定义 QA 规则已热生效'));
      overlay.remove();
    } catch (e) {
      toast(e.message, true);
    }
  };
}

async function _hubTriggerRestart(btn) {
  const ok = typeof askConfirm === 'function'
    ? await askConfirm(_hubT('确认优雅重启本地 WebUI 服务以应用后端源码变更？'))
    : true;
  if (!ok) return;
  if (btn) { btn.disabled = true; btn.textContent = _hubT('重启中…'); }
  try {
    let res;
    try {
      res = await api('POST', '/api/system/restart', { force: false });
    } catch (err) {
      if (String(err.message || '').includes('force=true')) {
        const forceOk = typeof askConfirm === 'function' ? await askConfirm(err.message) : false;
        if (!forceOk) {
          if (btn) { btn.disabled = false; btn.textContent = _hubT('重启服务'); }
          return;
        }
        res = await api('POST', '/api/system/restart', { force: true });
      } else {
        throw err;
      }
    }
    if (!res.ok) {
      toast(res.message || _hubT('请手动重启服务'), true);
      if (btn) { btn.disabled = false; btn.textContent = _hubT('重启服务'); }
      return;
    }
    toast(res.message || _hubT('正在优雅重启，稍后自动刷新…'));
    // 轮询 /api/health 等待新进程上线后自动刷新页面
    const started = Date.now();
    const poll = setInterval(async () => {
      if (Date.now() - started > 25000) {
        clearInterval(poll);
        toast(_hubT('重启超时，请手动刷新或检查终端窗口'), true);
        return;
      }
      try {
        const h = await fetch('/api/health');
        if (h.ok) {
          clearInterval(poll);
          window.location.reload();
        }
      } catch { /* waiting for new server */ }
    }, 1000);
  } catch (e) {
    toast(e.message, true);
    if (btn) { btn.disabled = false; btn.textContent = _hubT('重启服务'); }
  }
}

async function _hubOpenMemoryModal() {
  let mem;
  try {
    mem = await api('GET', '/api/hub/memory');
  } catch (e) {
    toast(e.message, true);
    return;
  }
  const overlay = document.createElement('div');
  overlay.className = 'modal-bg';
  overlay.innerHTML = `
    <div class="modal" style="max-width:740px;width:92vw">
      <h3>${_hubT('项目长期记忆')} <span class="dim mono" style="font-size:11px">${esc(mem.path || '')}</span></h3>
      <p class="muted" style="margin:0 0 8px;font-size:12px">
        ${_hubT('这里记录当前汉化项目的游戏引擎特征、变量占位符规则、翻译风格与定制约定，每次中台对话自动注入上下文。')}
      </p>
      <textarea class="field mono" id="hubMemText" rows="16" style="width:100%;font-size:12px">${esc(mem.content || '')}</textarea>
      <div class="row" style="margin-top:10px;justify-content:flex-end">
        <button class="btn" id="hubMemCancel">${_hubT('取消')}</button>
        <button class="btn primary" id="hubMemSave">${_hubT('保存记忆')}</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  if (typeof translateDom === 'function') translateDom(overlay);
  overlay.querySelector('#hubMemCancel').onclick = () => overlay.remove();
  overlay.querySelector('#hubMemSave').onclick = async () => {
    const content = overlay.querySelector('#hubMemText').value;
    try {
      await api('PUT', '/api/hub/memory', { content });
      toast(_hubT('项目长期记忆已保存'));
      overlay.remove();
    } catch (e) {
      toast(e.message, true);
    }
  };
}
