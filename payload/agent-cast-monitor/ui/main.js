import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps'
import { z } from 'zod'

const $ = (id) => document.getElementById(id)

const els = {
  pollDot: $('pollDot'),
  activePill: $('activePill'),
  btnOverview: $('btnOverview'),
  btnModels: $('btnModels'),
  btnCite: $('btnCite'),
  btnWebUi: $('btnWebUi'),
  btnRefresh: $('btnRefresh'),
  runFilters: $('runFilters'),
  btnClear: $('btnClear'),
  btnCompactClear: $('btnCompactClear'),
  runList: $('runList'),
  runSelect: $('runSelect'),
  pendingBanner: $('pendingBanner'),
  emptyState: $('emptyState'),
  memberChips: $('memberChips'),
  overviewPane: $('overviewPane'),
  modelsPane: $('modelsPane'),
  detailBody: $('detailBody'),
  heroCard: $('heroCard'),
  tabBtns: $('tabBtns'),
  evFilters: $('evFilters'),
  cntEvents: $('cntEvents'),
  cntFiles: $('cntFiles'),
  paneTimeline: $('paneTimeline'),
  paneFiles: $('paneFiles'),
  paneOutput: $('paneOutput'),
  paneLog: $('paneLog'),
  jumpBottom: $('jumpBottom'),
  toast: $('toast'),
}

const state = {
  capabilities: {},
  runs: [],
  members: [],
  configData: null,
  modelSceneSel: {},
  modelDraft: {},
  effortDraft: {},
  modelSearch: {},
  probingMember: '',
  probingAll: false,
  viewMode: 'overview',
  selectedId: '',
  manualSelection: false,
  runFilter: 'all',
  eventFilter: 'all',
  tab: 'timeline',
  showTask: false,
  confirmCancelId: '',
  pendingHint: null,
  knownRunIdsAtHint: new Set(),
  meta: null,
  events: [],
  lastSeq: 0,
  answer: '',
  rawLog: '',
  rawLogPath: '',
  webUrl: '',
  pinnedBottom: true,
  polling: false,
  pollTimer: null,
  lastIdleBucket: 0,
}

let toastTimer = null
function showToast(msg) {
  els.toast.textContent = msg
  els.toast.classList.add('show')
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => els.toast.classList.remove('show'), 2600)
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))
}

function fmtModelLabel(raw) {
  const s = String(raw || '').trim()
  if (!s) return '默认模型'
  if (s.startsWith('[') && s.endsWith(']')) {
    try {
      const arr = JSON.parse(s)
      if (Array.isArray(arr) && arr.length >= 2) return `${arr[1]} (${arr[0]})`
    } catch {}
  }
  return s
}

function unwrapLegacyAnswer(text) {
  const s = String(text || '').trim()
  if (s.startsWith("{'conversation_id':") && s.includes("'response':")) {
    const m = s.match(/'response':\s*'([\s\S]*?)',\s*'(?:duration_seconds|num_turns|usage|status)'/)
    if (m) return m[1].replace(/\\n/g, '\n').replace(/\\'/g, "'").replace(/\\\\/g, '\\')
  }
  return s
}

function formatToolDetail(raw) {
  const s = String(raw || '').trim()
  if (!s) return ''
  if ((s.startsWith('{') && s.endsWith('}')) || (s.startsWith('[') && s.endsWith(']'))) {
    try {
      const obj = JSON.parse(s)
      if (Array.isArray(obj)) {
        const texts = obj
          .map((item) => {
            if (item && item.type === 'content' && item.content && typeof item.content.text === 'string') return item.content.text
            if (item && typeof item.text === 'string') return item.text
            return typeof item === 'string' ? item : JSON.stringify(item)
          })
          .filter(Boolean)
        if (texts.length) return texts.join('\n').trim()
      } else if (obj && typeof obj === 'object') {
        return Object.entries(obj)
          .map(([k, v]) => `${k}: ${typeof v === 'string' ? v : JSON.stringify(v)}`)
          .join('\n')
      }
    } catch {}
  }
  return s
}

function renderInlineMd(escaped) {
  const codes = []
  let s = escaped.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codes.length
    codes.push(`<code>${code}</code>`)
    return `\u0000CODE${idx}\u0000`
  })
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    if (/^https?:\/\//i.test(url)) return `<a href="${url}" target="_blank" rel="noopener">${label}</a>`
    if (/^file:\/\//i.test(url)) return `<span class="file-pill" data-file-uri="${url}" title="${url}">📄 ${label}</span>`
    return `<span class="file-pill">${label}</span>`
  })
  s = s.replace(/\*\*([^*\n]+?)\*\*/g, '<strong>$1</strong>')
  s = s.replace(/__([^_\n]+?)__/g, '<strong>$1</strong>')
  s = s.replace(/~~([^~\n]+?)~~/g, '<del>$1</del>')
  s = s.replace(/(^|[\s(>])\*([^*\n]+?)\*(?=[\s.,;:!?)]|$)/g, '$1<em>$2</em>')
  s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codes[Number(i)])
  return s
}

function renderMarkdown(raw) {
  const src = String(raw || '').replace(/\r\n/g, '\n').trim()
  if (!src) return ''
  const blocks = []
  const withPh = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length
    const tag = lang ? `<div style="font-size:10px;color:#94a3b8;margin-bottom:3px">${esc(lang)}</div>` : ''
    blocks.push(`<pre class="md-code">${tag}<code>${esc(code.replace(/\n$/, ''))}</code></pre>`)
    return `\n\u0000BLOCK${idx}\u0000\n`
  })
  const lines = withPh.split('\n')
  const out = []
  let i = 0
  while (i < lines.length) {
    const trimmed = lines[i].trim()
    if (!trimmed) { i++; continue }
    const bm = trimmed.match(/^\u0000BLOCK(\d+)\u0000$/)
    if (bm) { out.push(blocks[Number(bm[1])]); i++; continue }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) { out.push('<hr>'); i++; continue }
    const hm = trimmed.match(/^(#{1,6})\s+(.+)$/)
    if (hm) { const lvl = Math.min(4, hm[1].length); out.push(`<h${lvl}>${renderInlineMd(esc(hm[2]))}</h${lvl}>`); i++; continue }
    if (trimmed.startsWith('> ')) {
      const q = []
      while (i < lines.length && lines[i].trim().startsWith('> ')) { q.push(renderInlineMd(esc(lines[i].trim().slice(2)))); i++ }
      out.push(`<blockquote>${q.join('<br>')}</blockquote>`)
      continue
    }
    if (trimmed.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const parseRow = (r) => r.trim().replace(/^\||\|$/g, '').split('|').map((c) => renderInlineMd(esc(c.trim())))
      const headers = parseRow(lines[i])
      i += 2
      const rows = []
      while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim()) { rows.push(parseRow(lines[i])); i++ }
      out.push(`<table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`)
      continue
    }
    if (/^[-*+]\s+/.test(trimmed)) {
      const items = []
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) { items.push(`<li>${renderInlineMd(esc(lines[i].trim().replace(/^[-*+]\s+/, '')))}</li>`); i++ }
      out.push(`<ul>${items.join('')}</ul>`)
      continue
    }
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = []
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) { items.push(`<li>${renderInlineMd(esc(lines[i].trim().replace(/^\d+\.\s+/, '')))}</li>`); i++ }
      out.push(`<ol>${items.join('')}</ol>`)
      continue
    }
    const para = []
    while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s+|[-*+]\s+|\d+\.\s+|>\s+|(-{3,}|\*{3,}|_{3,})$|\u0000BLOCK\d+\u0000$)/.test(lines[i].trim())) {
      para.push(renderInlineMd(esc(lines[i])))
      i++
    }
    out.push(`<p>${para.join('<br>')}</p>`)
  }
  return out.join('')
}

function wireFilePills(container) {
  container.querySelectorAll('[data-file-uri]').forEach((el) => {
    el.onclick = async (e) => {
      e.stopPropagation()
      const uri = el.dataset.fileUri
      if (!uri) return
      try {
        await app.request(
          { method: 'com.google.antigravity/toggle-aux-pane', params: { tabType: 'fileView', uri } },
          z.object({ isError: z.boolean().optional() }).passthrough(),
        )
      } catch {
        showToast('无法直接打开：' + uri)
      }
    }
  })
}

function fmtDur(sec) {
  const s = Math.max(0, Math.floor(sec || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const r = s % 60
  return h > 0
    ? `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
    : `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
}

function fmtClock(ts) {
  if (!ts) return ''
  return new Date(ts * 1000).toTimeString().slice(0, 8)
}

function statusMeta(st) {
  const map = {
    starting: ['启动中', 'blue', 'live'],
    running: ['运行中', 'green', 'live'],
    thinking: ['思考中', 'purple', 'think'],
    tool: ['调用工具', 'blue', 'tool'],
    writing: ['正在输出', 'green', 'live'],
    completed: ['已完成', 'green', ''],
    warning: ['护栏告警', 'amber', 'warn'],
    failed: ['失败', 'red', 'err'],
    cancelled: ['已中止', 'amber', 'warn'],
    timeout: ['已超时', 'red', 'err'],
  }
  return map[st] || [st || '未知', '', '']
}

function liveElapsed(meta) {
  if (!meta) return 0
  if (meta.active && meta.started_at) return Math.max(0, Date.now() / 1000 - meta.started_at)
  return meta.elapsed_sec || 0
}

function liveIdle(meta) {
  if (!meta || !meta.active) return 0
  const last = meta.last_activity_at || meta.updated_at || meta.started_at
  return last ? Math.max(0, Date.now() / 1000 - last) : 0
}

function toFileUri(folder, relPath) {
  const joined = (folder ? folder.replace(/[\\/]+$/, '') + '/' : '') + String(relPath || '').replace(/^[\\/]+/, '')
  const norm = joined.replace(/\\/g, '/')
  const encoded = norm
    .split('/')
    .map((seg, idx) => (idx === 0 && /^[A-Za-z]:$/.test(seg) ? seg : encodeURIComponent(seg)))
    .join('/')
  return /^[A-Za-z]:\//.test(encoded) ? `file:///${encoded}` : `file://${encoded.startsWith('/') ? '' : '/'}${encoded}`
}

function eventIcon(type, meta) {
  if (type === 'thought') return '💭'
  if (type === 'tool_start') return '🔧'
  if (type === 'tool_update') return '⚙️'
  if (type === 'tool_end') return meta && meta.ok === false ? '❌' : '✅'
  if (type === 'permission') return '🔓'
  if (type === 'plan') return '📋'
  if (type === 'message') return '💬'
  if (type === 'files') return '📝'
  if (type === 'usage') return '📊'
  if (type === 'stderr') return '🖥️'
  if (type === 'heartbeat') return '💓'
  if (type === 'error') return '🚨'
  if (type === 'done') return '🏁'
  return '⚡'
}

function renderPendingBanner() {
  const h = state.pendingHint
  if (!h || Date.now() / 1000 - (h.at || 0) > 45) {
    state.pendingHint = null
    els.pendingBanner.style.display = 'none'
    return
  }
  const parts = [h.member || '外部 Agent', h.scene ? `(${h.scene})` : ''].filter(Boolean).join(' ')
  els.pendingBanner.textContent = `⏳ 正在等待 ${parts} 启动并接入实时事件流…`
  els.pendingBanner.style.display = 'block'
}

function fmtTok(n) {
  const v = Number(n || 0)
  if (v >= 1000000) return (v / 1000000).toFixed(2) + 'M'
  if (v >= 1000) return (v / 1000).toFixed(1) + 'k'
  return String(v)
}

function getRunTokens(meta) {
  const u = (meta && meta.usage) || {}
  const inp = Number(u.input_tokens || 0)
  const cache = Number(u.cached_input_tokens || 0)
  const out = Number(u.output_tokens || 0)
  const think = Number(u.thinking_tokens || 0)
  const total = Number(u.total_tokens || 0) || (inp + out)
  const newInput = inp >= cache && cache > 0 ? inp - cache : inp
  const cacheBase = inp >= cache && cache > 0 ? inp : inp + cache
  const cachePct = cache > 0 && cacheBase > 0 ? Math.round((cache / cacheBase) * 100) : 0
  const est = Math.round(((meta && meta.thought_chars) || 0) / 3.2 + ((meta && meta.output_chars) || 0) / 3.2)
  return { inp, cache, newInput, cachePct, out, think, total, cost: u.cost_usd, est, hasReal: total > 0 || inp > 0 || out > 0 || cache > 0 }
}

function stageIndex(m) {
  if (!m) return 0
  if (!m.active) return 4
  const st = m.status || ''
  if (st === 'starting') return 0
  if (st === 'thinking') return 1
  if (st === 'tool') return 2
  if (st === 'writing') return 3
  if ((m.output_chars || 0) > 0) return 3
  if ((m.tool_count || 0) > 0) return 2
  return 1
}

function renderRunList() {
  const activeCount = state.runs.filter((r) => r.active).length
  els.activePill.textContent = `${activeCount} 运行中`
  els.activePill.className = 'badge' + (activeCount > 0 ? ' green' : '')
  els.pollDot.className = 'dot' + (activeCount > 0 ? ' live' : '')

  const filtered = state.runs.filter((r) => {
    if (state.runFilter === 'active') return r.active
    if (state.runFilter === 'error') return ['failed', 'timeout', 'warning', 'cancelled'].includes(r.status)
    return true
  })

  els.btnOverview.className = state.viewMode === 'overview' ? 'btn sm primary' : 'btn sm'
  els.btnModels.className = state.viewMode === 'models' ? 'btn sm primary' : 'btn sm'

  if (state.viewMode === 'models') {
    els.emptyState.style.display = 'none'
    els.overviewPane.style.display = 'none'
    els.detailBody.style.display = 'none'
    els.modelsPane.style.display = 'flex'
    renderModelsPane()
  } else if (!state.runs.length) {
    els.runList.innerHTML = '<div style="padding:14px;text-align:center;color:var(--fg-3)">暂无任务</div>'
    els.runSelect.innerHTML = '<option value="">暂无任务记录</option>'
    els.emptyState.style.display = 'block'
    els.overviewPane.style.display = 'none'
    els.modelsPane.style.display = 'none'
    els.detailBody.style.display = 'none'
    els.memberChips.innerHTML = state.members
      .map((m) => `<span class="badge">${esc(m.short)} (${esc(m.id)})</span>`)
      .join('')
    return
  } else {
    els.emptyState.style.display = 'none'
    els.modelsPane.style.display = 'none'
    if (state.viewMode === 'overview') {
      els.overviewPane.style.display = 'flex'
      els.detailBody.style.display = 'none'
      renderOverview()
    } else {
      els.overviewPane.style.display = 'none'
      els.detailBody.style.display = 'flex'
    }
  }

  els.runList.innerHTML =
    filtered
      .map((r) => {
        const [label, color, dotCls] = statusMeta(r.status)
        const sel = state.viewMode === 'detail' && r.run_id === state.selectedId ? ' selected' : ''
        const caller = r.caller_label || r.caller || '主助手'
        const tok = getRunTokens(r)
        const tokTag = tok.hasReal ? `🪙 ${fmtTok(tok.total)}` : tok.est > 0 ? `🪙 ~${fmtTok(tok.est)}` : ''
        return `<button class="run-card${sel}" data-id="${esc(r.run_id)}">
          <div class="rc-top">
            <div class="rc-who"><span class="dot ${dotCls}"></span><span>${esc(caller)} → ${esc(r.short || r.member)}</span></div>
            <span class="rc-dur" data-timer="${esc(r.run_id)}">${fmtDur(liveElapsed(r))}</span>
          </div>
          <div class="rc-phase">${esc(r.scene_name || r.scene)} · ${esc(r.phase || label)}</div>
          <div class="rc-meta">
            <span class="badge ${color}">${esc(label)}</span>
            <span class="badge">🤖 ${esc(r.model || '默认')}</span>
            ${r.effort ? `<span class="badge purple">🧠 ${esc(r.effort)}</span>` : ''}
            ${tokTag ? `<span>${tokTag}</span>` : ''}
            <span>🔧 ${r.tool_count || 0}</span>
          </div>
        </button>`
      })
      .join('') || '<div style="padding:14px;text-align:center;color:var(--fg-3)">无匹配任务</div>'

  els.runList.querySelectorAll('.run-card').forEach((btn) => {
    btn.onclick = () => selectRun(btn.dataset.id, true)
  })

  els.runSelect.innerHTML = state.runs
    .map((r) => {
      const [label] = statusMeta(r.status)
      const prefix = r.active ? '● ' : '· '
      const caller = r.caller_label || r.caller || '主助手'
      const sel = r.run_id === state.selectedId ? ' selected' : ''
      return `<option value="${esc(r.run_id)}"${sel}>${prefix}${esc(caller)} → ${esc(r.short || r.member)} [${esc(r.model || '默认')} · ${esc(label)}] (${fmtDur(liveElapsed(r))})</option>`
    })
    .join('')
}

async function loadConfigData() {
  const res = await callServer('cast_app_get_config', {})
  if (res?.ok) {
    state.configData = res
    if (Array.isArray(res.members)) state.members = res.members
    if (state.viewMode === 'models') renderModelsPane()
  }
}

function renderModelsPane() {
  const cfg = state.configData
  if (!cfg) {
    els.modelsPane.innerHTML = '<div class="m-card">正在加载模型配置…</div>'
    loadConfigData()
    return
  }
  const members = cfg.members || []
  const scenes = cfg.scenes || {}
  const sceneList = cfg.scene_list || []

  const limits = cfg.limits || { warn_tools: 40, max_tools: 0, warn_minutes: 20, max_minutes: 0, auto_stop: false }
  els.modelsPane.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
      <b style="font-size:13px">⚙️ 模型、强度与防烧爆护栏</b>
      <div style="display:flex;gap:5px">
        <button class="btn xs primary" id="btnProbeAll" ${state.probingAll ? 'disabled' : ''}>${state.probingAll ? '探测中…' : '🔍 全部探测'}</button>
        <button class="btn xs" id="btnReloadCfg">↻ 刷新</button>
      </div>
    </div>
    <div class="m-card" style="border-color:var(--warn)">
      <div class="rc-top">
        <b>🛡️ 单任务防烧爆护栏 <span class="badge ${limits.auto_stop ? 'red' : 'amber'}">${limits.auto_stop ? '自动熔断' : '仅告警'}</span></b>
        <button class="btn xs primary" id="btnSaveLimits">💾 保存</button>
      </div>
      <div class="m-row">
        <span style="font-size:11px;color:var(--fg-2)">告警：工具≥</span>
        <input class="m-inp" type="number" min="0" style="width:58px" id="limWarnTools" value="${limits.warn_tools || 0}">
        <span style="font-size:11px;color:var(--fg-2)">耗时≥</span>
        <input class="m-inp" type="number" min="0" style="width:58px" id="limWarnMin" value="${limits.warn_minutes || 0}">
        <span style="font-size:11px;color:var(--fg-3)">分</span>
      </div>
      <div class="m-row">
        <label style="display:flex;align-items:center;gap:4px;font-size:11px;cursor:pointer">
          <input type="checkbox" id="limAutoStop"${limits.auto_stop ? ' checked' : ''}> 自动熔断
        </label>
        <span style="font-size:11px;color:var(--fg-2)">工具≤</span>
        <input class="m-inp" type="number" min="0" style="width:58px" id="limMaxTools" value="${limits.max_tools || 0}">
        <span style="font-size:11px;color:var(--fg-2)">耗时≤</span>
        <input class="m-inp" type="number" min="0" style="width:58px" id="limMaxMin" value="${limits.max_minutes || 0}">
        <span style="font-size:11px;color:var(--fg-3)">分</span>
      </div>
    </div>
    ${members
      .map((m) => {
        const scope = state.modelSceneSel[m.id] || 'global'
        const curOv =
          scope === 'global'
            ? { model: m.model || '', effort: m.effort || '' }
            : (scenes[scope] && scenes[scope].set && scenes[scope].set[m.id]) || { model: '', effort: '' }
        const key = m.id + ':' + scope
        const draftModel = state.modelDraft[key] !== undefined ? state.modelDraft[key] : curOv.model || ''
        const draftEffort = state.effortDraft[key] !== undefined ? state.effortDraft[key] : curOv.effort || 'default'
        const allItems =
          Array.isArray(m.cached_model_items) && m.cached_model_items.length
            ? m.cached_model_items
            : (m.cached_models || []).map((id) => ({ id, label: fmtModelLabel(id) }))
        const q = (state.modelSearch[m.id] || '').trim().toLowerCase()
        const filteredItems = q
          ? allItems.filter((it) => it.id.toLowerCase().includes(q) || (it.label || '').toLowerCase().includes(q))
          : allItems
        const memberEfforts = ['default', ...(Array.isArray(m.cached_efforts) && m.cached_efforts.length ? m.cached_efforts : ['low', 'medium', 'high', 'xhigh'])]
        const probing = state.probingMember === m.id
        return `<div class="m-card">
          <div class="rc-top">
            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
              <b>${esc(m.short || m.id)}</b>
              <span class="badge">${esc(m.id)}</span>
              <span class="badge green">🤖 ${esc(fmtModelLabel(m.model || m.detected_model))}</span>
              <span class="badge purple">🧠 ${esc(m.effort || m.detected_effort || '默认')}</span>
            </div>
            <button class="btn xs" data-probe="${esc(m.id)}" ${probing ? 'disabled' : ''}>${probing ? '探测中…' : '🔍 探测'}</button>
          </div>
          <div class="m-row">
            <select class="m-sel" data-scope="${esc(m.id)}">
              <option value="global"${scope === 'global' ? ' selected' : ''}>全局默认</option>
              ${sceneList.map((s) => `<option value="${esc(s.id)}"${scope === s.id ? ' selected' : ''}>场景：${esc(s.name)}</option>`).join('')}
            </select>
            <input class="m-inp" style="flex:1;min-width:120px" data-minput="${esc(m.id)}" value="${esc(draftModel)}" placeholder="模型名（留空默认）">
            <button class="btn xs primary" data-save="${esc(m.id)}">💾 保存</button>
          </div>
          <div class="m-row">
            <span style="font-size:11px;color:var(--fg-3)">强度：</span>
            ${memberEfforts.map((ef) => `<button class="eff-btn${draftEffort === ef ? ' active' : ''}" data-ef-m="${esc(m.id)}" data-ef-v="${esc(ef)}">${ef === 'default' ? '默认' : esc(ef)}</button>`).join('')}
          </div>
          ${allItems.length ? `${allItems.length > 5 ? `<input class="m-inp" style="width:100%" data-msearch="${esc(m.id)}" value="${esc(state.modelSearch[m.id] || '')}" placeholder="搜索 ${allItems.length} 个可用模型…">` : ''}<div class="m-chips">${filteredItems.map((it) => `<button class="chip${draftModel === it.id ? ' active' : ''}" data-pick-m="${esc(m.id)}" data-pick-v="${esc(it.id)}" title="${esc(it.id)}">${esc(it.label || it.id)}</button>`).join('') || '<span style="font-size:11px;color:var(--fg-3)">无匹配模型</span>'}</div>` : '<div style="font-size:11px;color:var(--fg-3)">点「🔍 探测」获取可选模型，或直接输入模型名。</div>'}
        </div>`
      })
      .join('')}
  `

  if ($('btnReloadCfg')) $('btnReloadCfg').onclick = loadConfigData
  if ($('btnSaveLimits')) $('btnSaveLimits').onclick = async () => {
    const res = await callServer('cast_app_set_limits', {
      warn_tools: Number($('limWarnTools').value || 0),
      warn_minutes: Number($('limWarnMin').value || 0),
      max_tools: Number($('limMaxTools').value || 0),
      max_minutes: Number($('limMaxMin').value || 0),
      auto_stop: Boolean($('limAutoStop').checked),
    })
    if (res?.ok && res.config) {
      state.configData = res.config
      showToast('已保存防烧爆护栏设置')
      renderModelsPane()
    } else {
      showToast(res?.error || '保存护栏失败')
    }
  }
  if ($('btnProbeAll')) $('btnProbeAll').onclick = async () => {
    state.probingAll = true
    renderModelsPane()
    for (const m of members) {
      state.probingMember = m.id
      renderModelsPane()
      const res = await callServer('cast_app_probe_models', { member: m.id })
      if (res?.ok && res.config) state.configData = res.config
    }
    state.probingMember = ''
    state.probingAll = false
    showToast('全部成员模型探测完成')
    renderModelsPane()
  }
  els.modelsPane.querySelectorAll('[data-msearch]').forEach((inp) => {
    inp.oninput = () => {
      const mid = inp.dataset.msearch
      const pos = inp.selectionStart
      state.modelSearch[mid] = inp.value
      renderModelsPane()
      const again = els.modelsPane.querySelector(`[data-msearch="${CSS.escape(mid)}"]`)
      if (again) { again.focus(); again.setSelectionRange(pos, pos) }
    }
  })
  els.modelsPane.querySelectorAll('[data-scope]').forEach((sel) => {
    sel.onchange = () => {
      state.modelSceneSel[sel.dataset.scope] = sel.value
      renderModelsPane()
    }
  })
  els.modelsPane.querySelectorAll('[data-minput]').forEach((inp) => {
    inp.oninput = () => {
      const mid = inp.dataset.minput
      state.modelDraft[mid + ':' + (state.modelSceneSel[mid] || 'global')] = inp.value
    }
  })
  els.modelsPane.querySelectorAll('[data-ef-m]').forEach((btn) => {
    btn.onclick = () => {
      const mid = btn.dataset.efM
      state.effortDraft[mid + ':' + (state.modelSceneSel[mid] || 'global')] = btn.dataset.efV
      renderModelsPane()
    }
  })
  els.modelsPane.querySelectorAll('[data-pick-m]').forEach((btn) => {
    btn.onclick = () => {
      const mid = btn.dataset.pickM
      state.modelDraft[mid + ':' + (state.modelSceneSel[mid] || 'global')] = btn.dataset.pickV
      renderModelsPane()
    }
  })
  els.modelsPane.querySelectorAll('[data-probe]').forEach((btn) => {
    btn.onclick = async () => {
      const mid = btn.dataset.probe
      state.probingMember = mid
      renderModelsPane()
      const res = await callServer('cast_app_probe_models', { member: mid })
      state.probingMember = ''
      if (res?.ok && res.config) {
        state.configData = res.config
        showToast(`已探测 ${(res.models || []).length} 个可用模型`)
      } else {
        showToast(res?.error || '探测失败')
      }
      renderModelsPane()
    }
  })
  els.modelsPane.querySelectorAll('[data-save]').forEach((btn) => {
    btn.onclick = async () => {
      const mid = btn.dataset.save
      const scope = state.modelSceneSel[mid] || 'global'
      const key = mid + ':' + scope
      const inp = els.modelsPane.querySelector(`[data-minput="${CSS.escape(mid)}"]`)
      const modelVal = inp ? inp.value.trim() : state.modelDraft[key] || ''
      const effVal = state.effortDraft[key] !== undefined ? state.effortDraft[key] : 'default'
      const res = await callServer('cast_app_set_model', {
        member: mid,
        scene: scope,
        model: modelVal || 'default',
        effort: effVal || 'default',
      })
      if (res?.ok && res.config) {
        state.configData = res.config
        delete state.modelDraft[key]
        delete state.effortDraft[key]
        showToast(`已保存 ${mid} 模型配置`)
        renderModelsPane()
      } else {
        showToast(res?.error || '保存失败')
      }
    }
  })
}

function renderOverview() {
  const runs = state.runs || []
  const activeRuns = runs.filter((r) => r.active)
  const membersUsed = new Set(runs.map((r) => r.short || r.member))
  const totalTools = runs.reduce((a, r) => a + (r.tool_count || 0), 0)
  const byFolder = new Map()
  for (const r of runs) {
    const k = r.folder || '(未知目录)'
    if (!byFolder.has(k)) byFolder.set(k, [])
    byFolder.get(k).push(r)
  }

  const activeHtml = activeRuns.length
    ? activeRuns
        .map((r) => {
          const [stLabel, stColor, dotCls] = statusMeta(r.status)
          const caller = r.caller_label || r.caller || '主助手'
          return `<div class="ov-card active">
            <div class="rc-top">
              <div class="rc-who"><span class="dot ${dotCls}"></span><span>${esc(caller)} → ${esc(r.short || r.member)}</span><span class="badge ${stColor}">${esc(stLabel)}</span></div>
              <span class="rc-dur" data-timer="${esc(r.run_id)}">${fmtDur(liveElapsed(r))}</span>
            </div>
            <div class="rc-phase">${esc(r.scene_name || r.scene)} · ${esc(r.phase || '')}</div>
            <div class="rc-top">
              <span style="font-size:11px;color:var(--fg-3)">🔧 ${r.tool_count || 0} · 📄 ${(r.changed_files || []).length}</span>
              <div style="display:flex;gap:5px">
                <button class="btn xs primary" data-open="${esc(r.run_id)}">看过程</button>
                <button class="btn xs danger" data-stop="${esc(r.run_id)}">停止</button>
              </div>
            </div>
          </div>`
        })
        .join('')
    : '<div class="ov-card" style="color:var(--fg-3);text-align:center">当前无并行运行中的 Agent</div>'

  const groupsHtml = Array.from(byFolder.entries())
    .map(([folder, list]) => {
      const fname = (list[0] && list[0].folder_name) || folder
      const rows = list
        .map((r) => {
          const [stLabel, stColor, dotCls] = statusMeta(r.status)
          const caller = r.caller_label || r.caller || '主助手'
          return `<button class="ov-grow" data-open="${esc(r.run_id)}">
            <div class="rc-top">
              <div class="rc-who"><span class="dot ${dotCls}"></span><span>${esc(caller)} → ${esc(r.short || r.member)}</span><span class="badge ${stColor}">${esc(stLabel)}</span></div>
              <span class="rc-dur" data-timer="${esc(r.run_id)}">${fmtDur(liveElapsed(r))}</span>
            </div>
            <div class="rc-phase">${esc(r.scene_name || r.scene)} · ${esc(r.phase || '')}</div>
          </button>`
        })
        .join('')
      return `<div class="ov-group"><div class="ov-ghead"><span>📁 ${esc(fname)}</span><span style="color:var(--fg-3);font-weight:500">${list.length} 次协作</span></div>${rows}</div>`
    })
    .join('')

  els.overviewPane.innerHTML = `
    <div class="ov-stats">
      <div class="ov-stat"><span class="lbl">运行中</span><span class="val" style="color:var(--ok)">${activeRuns.length}</span></div>
      <div class="ov-stat"><span class="lbl">总协作</span><span class="val">${runs.length}</span></div>
      <div class="ov-stat"><span class="lbl">参与模型</span><span class="val">${membersUsed.size}</span></div>
      <div class="ov-stat"><span class="lbl">工具调用</span><span class="val">${totalTools}</span></div>
    </div>
    <div style="font-size:11.5px;font-weight:700;color:var(--fg-2)">⚡ 正在协作中的 Agent</div>
    ${activeHtml}
    <div style="font-size:11.5px;font-weight:700;color:var(--fg-2);margin-top:4px">🗂️ 按项目目录汇总</div>
    ${groupsHtml}
  `

  els.overviewPane.querySelectorAll('[data-open]').forEach((btn) => {
    btn.onclick = () => selectRun(btn.dataset.open, true)
  })
  els.overviewPane.querySelectorAll('[data-stop]').forEach((btn) => {
    btn.onclick = async (e) => {
      e.stopPropagation()
      const res = await callServer('cast_app_cancel_run', { run_id: btn.dataset.stop })
      showToast(res?.ok ? '已发送停止指令' : res?.error || '停止失败')
      pollOnce(true)
    }
  })
}

function renderHero() {
  const m = state.meta
  if (!m) return
  const [stLabel, stColor, dotCls] = statusMeta(m.status)
  const elapsed = liveElapsed(m)
  const idle = liveIdle(m)
  const idleWarn = m.active && idle >= 120
  const idleMild = m.active && idle >= 45 && idle < 120
  state.lastIdleBucket = idleWarn ? 2 : idleMild ? 1 : 0

  const tok = getRunTokens(m)
  const sIdx = stageIndex(m)
  const isErrEnd = !m.active && ['failed', 'timeout', 'cancelled'].includes(m.status)
  const stages = ['1.启动', '2.思考', '3.工具', '4.输出', isErrEnd ? '5.异常' : '5.完成']
  const stepperHtml = `<div class="stepper">${stages
    .map((lbl, i) => {
      let cls = 'step-item'
      if (i < sIdx) cls += ' done'
      else if (i === sIdx) cls += isErrEnd ? ' err' : m.active ? ' curr' : ' done'
      return `<div class="${cls}">${i < sIdx ? '✓' : ''}${lbl}</div>`
    })
    .join('')}</div>`

  const activeToolHtml =
    m.active && m.active_tool
      ? `<div class="active-tool"><span>🔧 <b>${esc(m.active_tool.name)}</b> ${m.active_tool.summary ? '— ' + esc(m.active_tool.summary) : ''}</span><span class="rc-dur">${fmtDur(Math.max(0, Date.now() / 1000 - (m.active_tool.started_at || Date.now() / 1000)))}</span></div>`
      : ''

  const tokGridHtml = `<div class="tok-grid">
    <div class="tok-box"><span class="tl">总 Token</span><span class="tv">${tok.hasReal ? fmtTok(tok.total) : tok.est > 0 ? '~' + fmtTok(tok.est) + '估' : '待上报'}</span></div>
    <div class="tok-box" style="border-color:var(--info)"><span class="tl">新增输入(未缓存)</span><span class="tv" style="color:var(--info)">${tok.inp ? fmtTok(tok.newInput) : '-'}</span></div>
    <div class="tok-box"><span class="tl">缓存${tok.cachePct ? `(${tok.cachePct}%)` : ''}</span><span class="tv" style="color:var(--ok)">${tok.cache ? fmtTok(tok.cache) : '-'}</span></div>
    <div class="tok-box"><span class="tl">思考</span><span class="tv">${tok.think ? fmtTok(tok.think) : m.thought_chars ? '~' + fmtTok(Math.round(m.thought_chars / 3.2)) : '-'}</span></div>
    <div class="tok-box"><span class="tl">输出</span><span class="tv">${tok.out ? fmtTok(tok.out) : m.output_chars ? '~' + fmtTok(Math.round(m.output_chars / 3.2)) : '-'}</span></div>
    ${tok.cost != null ? `<div class="tok-box"><span class="tl">费用</span><span class="tv">$${Number(tok.cost).toFixed(4)}</span></div>` : ''}
  </div>`

  const cancelControls = m.active
    ? state.confirmCancelId === m.run_id
      ? `<button class="btn xs danger" id="btnConfirmCancel">确认停止</button><button class="btn xs" id="btnAbortCancel">取消</button>`
      : `<button class="btn xs danger" id="btnCancel">🛑 停止</button>`
    : `<button class="btn xs" id="btnDelete">删除</button>`

  let planHtml = ''
  if (m.plan && m.plan.length) {
    const doneCnt = m.plan.filter((p) => p.status === 'completed' || p.status === 'done').length
    const pct = Math.round((doneCnt / m.plan.length) * 100)
    planHtml = `<div class="plan-box"><div style="display:flex;justify-content:space-between;font-size:11px;font-weight:700;color:var(--fg-2)"><span>计划进度</span><span>${doneCnt}/${m.plan.length} (${pct}%)</span></div><div class="prog-track"><div class="prog-fill" style="width:${pct}%"></div></div>${m.plan
      .map((p) => {
        const icon = p.status === 'completed' || p.status === 'done' ? '✅' : p.status === 'in_progress' ? '🔄' : '⬜'
        return `<div>${icon} ${esc(p.content)}</div>`
      })
      .join('')}</div>`
  }

  els.heroCard.innerHTML = `
    <div class="hero-top">
      <div class="hero-title">
        <span class="dot ${dotCls}"></span>
        <h2>${esc(m.caller_label || m.caller || '主助手')} → ${esc(m.short || m.member)} · ${esc(m.scene_name || m.scene)}</h2>
        <span class="badge ${stColor}">${esc(stLabel)}</span>
        <span class="badge blue">🤖 ${esc(fmtModelLabel(m.model))}</span>
        <span class="badge purple">🧠 ${esc(m.effort || '默认')}</span>
        <span class="badge">${m.write ? '可写' : '只读'}</span>
      </div>
      <div class="hero-acts">
        <button class="btn xs" id="btnSwitchModel">⚙️ 换模型</button>
        <button class="btn xs" id="btnToggleTask">${state.showTask ? '隐任务' : '任务'}</button>
        ${cancelControls}
      </div>
    </div>
    ${stepperHtml}
    ${activeToolHtml}
    <div class="hero-phase">${esc(m.phase || '')}</div>
    <div class="hero-path">${esc(m.folder || '')}${m.session ? ` ｜ ${esc(m.session)}` : ''}</div>
    <div class="kpi-row">
      <div class="kpi">用时 <b id="heroElapsed">${fmtDur(elapsed)}</b></div>
      ${m.active ? `<div class="kpi${idleWarn ? ' err' : idleMild ? ' warn' : ''}">活动 <b id="heroIdle">${fmtDur(idle)}前</b></div>` : ''}
      <div class="kpi">工具 <b>${m.tool_count || 0}</b></div>
      <div class="kpi">文件 <b>${(m.changed_files || []).length}</b></div>
    </div>
    ${tokGridHtml}
    ${m.limit_tripped ? `<div class="banner err">🛑 ${esc(m.limit_tripped)}</div>` : ''}
    ${m.limit_warning && !m.limit_tripped ? `<div class="banner warn">⚠ ${esc(m.limit_warning)}</div>` : ''}
    ${idleWarn ? `<div class="banner warn">⚠ 已静默 ${fmtDur(idle)}（超过 2 分钟无新事件），可能在深度思考、等待响应或已卡住。可切到「日志」查看或点击「停止」。</div>` : ''}
    ${m.error ? `<div class="banner err">错误：${esc(m.error)}</div>` : ''}
    ${(m.problems && m.problems.length) ? `<div class="banner warn">护栏提醒：${esc(m.problems.join('；'))}</div>` : ''}
    ${state.showTask && m.task_preview ? `<div class="task-preview md compact">${renderMarkdown(m.task_preview)}</div>` : ''}
    ${planHtml}
  `

  els.cntEvents.textContent = String(state.events.length)
  els.cntFiles.textContent = String((m.changed_files || []).length)

  $('btnSwitchModel').onclick = () => {
    state.viewMode = 'models'
    loadConfigData()
    renderRunList()
  }
  $('btnToggleTask').onclick = () => {
    state.showTask = !state.showTask
    renderHero()
  }
  if ($('btnCancel')) {
    $('btnCancel').onclick = () => {
      state.confirmCancelId = m.run_id
      renderHero()
    }
  }
  if ($('btnAbortCancel')) {
    $('btnAbortCancel').onclick = () => {
      state.confirmCancelId = ''
      renderHero()
    }
  }
  if ($('btnConfirmCancel')) {
    $('btnConfirmCancel').onclick = async () => {
      state.confirmCancelId = ''
      const res = await callServer('cast_app_cancel_run', { run_id: m.run_id })
      showToast(res?.ok ? '已发送停止指令' : res?.error || '停止失败')
      pollOnce(true)
    }
  }
  if ($('btnDelete')) {
    $('btnDelete').onclick = async () => {
      const res = await callServer('cast_app_delete_run', { run_id: m.run_id })
      if (res?.ok) {
        state.selectedId = ''
        state.meta = null
        state.events = []
        state.lastSeq = 0
        showToast('已删除该条记录')
        pollOnce(true)
      } else {
        showToast(res?.error || '删除失败')
      }
    }
  }
}

function eventMatchesFilter(ev) {
  if (state.eventFilter === 'all') return true
  if (state.eventFilter === 'tool') return ['tool_start', 'tool_update', 'tool_end', 'permission'].includes(ev.type)
  if (state.eventFilter === 'thought') return ev.type === 'thought'
  if (state.eventFilter === 'message') return ev.type === 'message' || ev.type === 'done'
  return true
}

function renderTimeline() {
  const list = state.events.filter(eventMatchesFilter)
  if (!list.length) {
    els.paneTimeline.innerHTML = '<div style="padding:18px;text-align:center;color:var(--fg-3)">等待实时事件…</div>'
    return
  }
  els.paneTimeline.innerHTML = list
    .map((ev) => {
      const isErr = ev.type === 'error' || (ev.type === 'tool_end' && ev.meta && ev.meta.ok === false)
      const mono = ['tool_start', 'tool_update', 'tool_end', 'stderr'].includes(ev.type)
      let body = ''
      if (ev.detail) {
        if (mono) {
          body = `<pre class="ev-body mono">${esc(formatToolDetail(ev.detail))}</pre>`
        } else {
          const clamp = ev.detail.length > 220 ? ' clamped' : ''
          body = `<div class="md compact${clamp}">${renderMarkdown(ev.detail)}</div>`
        }
      }
      return `<div class="ev type-${esc(ev.type)}${isErr ? ' is-err' : ''}">
        <div class="ev-head">
          <div class="ev-title"><span>${eventIcon(ev.type, ev.meta)}</span><span>${esc(ev.title || ev.type)}</span></div>
          <span class="ev-time">#${ev.seq} · ${fmtClock(ev.ts)}</span>
        </div>
        ${body}
      </div>`
    })
    .join('')

  els.paneTimeline.querySelectorAll('.md.clamped').forEach((el) => {
    el.onclick = () => el.classList.toggle('clamped')
  })
  wireFilePills(els.paneTimeline)

  if (state.pinnedBottom) {
    els.paneTimeline.scrollTop = els.paneTimeline.scrollHeight
  }
}

function renderFiles() {
  const m = state.meta
  const files = (m && m.changed_files) || []
  const warn =
    m && !m.write && files.length
      ? `<div class="banner err">⚠ 警告：当前是只读场景「${esc(m.scene_name)}」，但检测到目录中有文件变动！</div>`
      : ''
  if (!files.length) {
    els.paneFiles.innerHTML = warn + '<div style="padding:18px;text-align:center;color:var(--fg-3)">暂未检测到目录文件变动</div>'
    return
  }
  els.paneFiles.innerHTML =
    warn +
    files
      .map(
        (f) =>
          `<button class="file-item" data-file="${esc(f)}" title="点击在 Antigravity 中打开文件"><span>📄 ${esc(f)}</span><span style="color:var(--fg-3)">打开 ↗</span></button>`,
      )
      .join('')

  els.paneFiles.querySelectorAll('.file-item').forEach((btn) => {
    btn.onclick = async () => {
      if (!m || !m.folder) return
      const uri = toFileUri(m.folder, btn.dataset.file)
      try {
        const res = await app.request(
          { method: 'com.google.antigravity/toggle-aux-pane', params: { tabType: 'fileView', uri } },
          z.object({ isError: z.boolean().optional() }).passthrough(),
        )
        if (res?.isError) showToast('当前视图不支持直接打开文件')
      } catch {
        showToast('无法在此视图打开文件：' + btn.dataset.file)
      }
    }
  })
}

function renderOutput() {
  const rawText = state.answer || (state.meta && state.meta.answer_preview) || ''
  const text = unwrapLegacyAnswer(rawText)
  if (!text) {
    els.paneOutput.innerHTML = '<div style="padding:18px;text-align:center;color:var(--fg-3)">任务完成后将在此显示回复内容</div>'
    return
  }
  els.paneOutput.innerHTML = `<div style="display:flex;justify-content:flex-end"><button class="btn xs" id="btnCopyAns">复制回复</button></div><div class="answer-card md">${renderMarkdown(text)}</div>`
  wireFilePills(els.paneOutput)
  $('btnCopyAns').onclick = async () => {
    try {
      await navigator.clipboard.writeText(text)
      showToast('已复制回复内容')
    } catch {
      showToast('剪贴板不可用')
    }
  }
}

async function loadRawLog() {
  if (!state.selectedId) return
  els.paneLog.innerHTML = '<div style="color:var(--fg-3)">正在加载原始日志…</div>'
  const res = await callServer('cast_app_get_log', { run_id: state.selectedId })
  state.rawLog = res?.text || res?.error || '（暂无日志输出）'
  state.rawLogPath = res?.log_path || ''
  els.paneLog.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
      <span class="hero-path">${esc(state.rawLogPath)}</span>
      <button class="btn xs" id="btnReloadLog">刷新</button>
    </div>
    <div class="log-card">${esc(state.rawLog)}</div>`
  $('btnReloadLog').onclick = loadRawLog
}

function switchTab(tab) {
  state.tab = tab
  els.tabBtns.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab))
  els.evFilters.style.display = tab === 'timeline' ? 'flex' : 'none'
  els.paneTimeline.style.display = tab === 'timeline' ? 'flex' : 'none'
  els.paneFiles.style.display = tab === 'files' ? 'flex' : 'none'
  els.paneOutput.style.display = tab === 'output' ? 'flex' : 'none'
  els.paneLog.style.display = tab === 'log' ? 'flex' : 'none'
  if (tab === 'files') renderFiles()
  if (tab === 'output') renderOutput()
  if (tab === 'log') loadRawLog()
}

function selectRun(runId, isManual = false) {
  if (!runId) return
  const changed = runId !== state.selectedId || !state.meta
  state.viewMode = 'detail'
  state.selectedId = runId
  state.manualSelection = isManual
  if (changed) {
    state.meta = null
    state.events = []
    state.lastSeq = 0
    state.answer = ''
    state.confirmCancelId = ''
    state.pinnedBottom = true
  }
  renderRunList()
  if (changed) pollOnce(true)
}

function applyPayload(data, resetEvents = false) {
  if (!data || typeof data !== 'object') return
  if (Array.isArray(data.runs)) state.runs = data.runs
  if (Array.isArray(data.members)) state.members = data.members
  if (data.web_url) state.webUrl = data.web_url
  if (data.pending_hint) {
    state.pendingHint = data.pending_hint
    state.knownRunIdsAtHint = new Set(state.runs.map((r) => r.run_id))
  }

  // Auto-lock onto brand-new active run when waiting for one or current selection is finished
  if (state.pendingHint && state.runs.length) {
    const brandNew = state.runs.find((r) => r.active && !state.knownRunIdsAtHint.has(r.run_id))
    if (brandNew) {
      state.pendingHint = null
      state.manualSelection = false
      selectRun(brandNew.run_id, false)
      renderPendingBanner()
      return
    }
  } else if (!state.manualSelection && state.runs.length) {
    const newestActive = state.runs.find((r) => r.active)
    if (newestActive && newestActive.run_id !== state.selectedId && (!state.meta || !state.meta.active)) {
      selectRun(newestActive.run_id, false)
      return
    }
  }

  if (!state.selectedId && state.runs.length) {
    state.selectedId = state.runs[0].run_id
  }

  if (data.selected && data.selected.meta) {
    const sel = data.selected
    if (sel.meta.run_id === state.selectedId || !state.selectedId) {
      state.selectedId = sel.meta.run_id
      state.meta = sel.meta
      if (resetEvents) {
        state.events = sel.events || []
        state.lastSeq = Number(sel.last_seq || 0)
      } else if (Array.isArray(sel.events) && sel.events.length) {
        for (const ev of sel.events) {
          if (ev.seq > state.lastSeq) {
            state.events.push(ev)
            state.lastSeq = ev.seq
          }
        }
      }
      if (sel.answer) state.answer = sel.answer
    }
  }

  renderPendingBanner()
  renderRunList()
  if (state.meta) {
    renderHero()
    renderTimeline()
    if (state.tab === 'files') renderFiles()
    if (state.tab === 'output') renderOutput()
  }
}

async function callServer(name, args = {}) {
  try {
    const res = await app.callServerTool({ name, arguments: args })
    return res?.structuredContent || null
  } catch (err) {
    return { ok: false, error: err?.message || String(err) }
  }
}

async function pollOnce(resetEvents = false) {
  if (state.polling) return
  state.polling = true
  try {
    const data = await callServer('cast_app_poll', {
      run_id: state.selectedId || undefined,
      after_seq: resetEvents ? 0 : state.lastSeq,
      limit: 50,
      include_answer: state.tab === 'output' || !state.meta?.active,
    })
    if (data?.ok) applyPayload(data, resetEvents)
  } finally {
    state.polling = false
    scheduleNextPoll()
  }
}

function scheduleNextPoll() {
  clearTimeout(state.pollTimer)
  if (document.hidden) return
  const hasActive = Boolean(state.pendingHint) || state.runs.some((r) => r.active)
  const delay = hasActive ? 850 : 3000
  state.pollTimer = setTimeout(() => pollOnce(false), delay)
}

// MCP App lifecycle
const app = new App({ name: 'Agent Cast Monitor', version: '1.0.0' }, {})

function applyHostCtx(ctx) {
  if (!ctx) return
  if (ctx.theme) applyDocumentTheme(ctx.theme)
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables)
}

app.ontoolinput = ({ arguments: args }) => {
  if (args && (args.member || args.scene || args.folder)) {
    state.pendingHint = { member: args.member || '', scene: args.scene || '', folder: args.folder || '', at: Date.now() / 1000 }
    renderPendingBanner()
  }
  if (args && args.run_id) {
    state.selectedId = args.run_id
    state.manualSelection = true
  }
}

app.ontoolresult = (result) => {
  if (result?.structuredContent) {
    applyPayload(result.structuredContent, true)
  }
  scheduleNextPoll()
}

app.onhostcontextchanged = (ctx) => applyHostCtx(ctx)

// Wire UI events
els.runFilters.querySelectorAll('.chip').forEach((btn) => {
  btn.onclick = () => {
    state.runFilter = btn.dataset.rf
    els.runFilters.querySelectorAll('.chip').forEach((x) => x.classList.toggle('active', x === btn))
    renderRunList()
  }
})

els.evFilters.querySelectorAll('.chip').forEach((btn) => {
  btn.onclick = () => {
    state.eventFilter = btn.dataset.ef
    els.evFilters.querySelectorAll('.chip').forEach((x) => x.classList.toggle('active', x === btn))
    renderTimeline()
  }
})

els.tabBtns.querySelectorAll('.tab-btn').forEach((btn) => {
  btn.onclick = () => switchTab(btn.dataset.tab)
})

els.runSelect.onchange = (e) => selectRun(e.target.value, true)
els.btnOverview.onclick = () => {
  state.viewMode = 'overview'
  renderRunList()
}
els.btnModels.onclick = () => {
  state.viewMode = 'models'
  loadConfigData()
  renderRunList()
}
els.btnRefresh.onclick = () => pollOnce(false)

async function clearFinished() {
  const res = await callServer('cast_app_clear_finished', {})
  showToast(res?.ok ? `已清理 ${res.removed || 0} 条已结束记录` : res?.error || '清理失败')
  pollOnce(true)
}
els.btnClear.onclick = clearFinished
els.btnCompactClear.onclick = clearFinished

els.btnWebUi.onclick = async () => {
  const canOpenLink = Boolean(state.capabilities?.openLinks)
  const res = await callServer('cast_app_open_web_ui', {
    run_id: state.selectedId || '',
    open_browser: !canOpenLink,
  })
  if (!res?.ok || !res.run_url) {
    showToast(res?.error || '无法启动本地网页看板')
    return
  }
  state.webUrl = res.url
  if (canOpenLink) {
    try {
      await app.openLink({ url: res.run_url })
      showToast('已在浏览器打开大屏看板')
      return
    } catch {
      await callServer('cast_app_open_web_ui', { run_id: state.selectedId || '', open_browser: true })
    }
  }
  showToast(`已打开网页看板：${res.run_url}`)
}

els.btnCite.onclick = async () => {
  const m = state.meta
  if (!m || !state.capabilities?.updateModelContext) return
  const [stLabel] = statusMeta(m.status)
  const lines = [
    `Agent Cast 任务状态：${m.short || m.member}（${m.scene_name || m.scene}）`,
    `状态：${stLabel}｜已用时：${fmtDur(liveElapsed(m))}｜当前阶段：${m.phase || ''}`,
    `目录：${m.folder || ''}`,
  ]
  if (m.changed_files && m.changed_files.length) {
    lines.push(`改动文件（${m.changed_files.length}）：${m.changed_files.slice(0, 20).join('、')}`)
  }
  if (m.error) lines.push(`错误：${m.error}`)
  if (m.problems && m.problems.length) lines.push(`护栏提醒：${m.problems.join('；')}`)
  try {
    await app.updateModelContext({
      content: [
        {
          type: 'text',
          text: lines.join('\n'),
          _meta: { 'com.google.antigravity/ui': { label: `Agent Cast: ${m.short || m.member} (${stLabel})` } },
        },
      ],
    })
    showToast('已引用到下一条对话消息')
  } catch {
    showToast('当前视图不支持引用到对话')
  }
}

els.paneTimeline.onscroll = () => {
  const p = els.paneTimeline
  const near = p.scrollHeight - p.scrollTop - p.clientHeight < 42
  state.pinnedBottom = near
  els.jumpBottom.classList.toggle('show', !near && state.tab === 'timeline')
}

els.jumpBottom.onclick = () => {
  state.pinnedBottom = true
  els.paneTimeline.scrollTop = els.paneTimeline.scrollHeight
  els.jumpBottom.classList.remove('show')
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) pollOnce(false)
})

setInterval(() => {
  if (state.meta && state.meta.active) {
    const el = $('heroElapsed')
    if (el) el.textContent = fmtDur(liveElapsed(state.meta))
    const idle = liveIdle(state.meta)
    const idleEl = $('heroIdle')
    if (idleEl) idleEl.textContent = fmtDur(idle) + '前'
    const bucket = idle >= 120 ? 2 : idle >= 45 ? 1 : 0
    if (bucket !== state.lastIdleBucket) renderHero()
  }
  for (const r of state.runs) {
    if (!r.active) continue
    const node = document.querySelector(`[data-timer="${CSS.escape(r.run_id)}"]`)
    if (node) node.textContent = fmtDur(liveElapsed(r))
  }
}, 1000)

;(async () => {
  await app.connect()
  applyHostCtx(app.getHostContext())
  state.capabilities = app.getHostCapabilities() || {}
  if (state.capabilities.updateModelContext) {
    els.btnCite.style.display = 'inline-flex'
  }
  pollOnce(true)
})().catch((err) => {
  showToast('初始化失败：' + (err?.message || String(err)))
})
