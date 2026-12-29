#!/usr/bin/env node
// Agent Cast Monitor — Zero-dependency MCP Server, Antigravity MCP App Host,
// and Persistent Local Web + SSE Dashboard Server (127.0.0.1:18429).

import { execFile, spawn } from 'node:child_process'
import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs'
import { createServer, request as httpRequest } from 'node:http'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath, pathToFileURL } from 'node:url'

let DatabaseSync = null
try {
  const mod = await import('node:sqlite')
  DatabaseSync = mod.DatabaseSync || null
} catch {
  DatabaseSync = null
}

const ROOT = fileURLToPath(new URL('..', import.meta.url))
const APP_URI = 'ui://agent-cast-monitor/app.html'
const SUPPORTED_VERSIONS = ['2025-06-18', '2025-03-26', '2024-11-05']
const ACTIVE_STATUSES = new Set(['starting', 'running', 'thinking', 'tool', 'writing'])
const SAFE_ID_RE = /^[A-Za-z0-9._-]{4,120}$/
const ANSI_RE = /\x1b\[[0-9;]*[A-Za-z]/g
const DEFAULT_WEB_PORT = 18429

function getConfigPath() {
  return process.env.AGENT_CAST_CONFIG || join(homedir(), '.config', 'agent-cast', 'config.json')
}

function getRunsDir() {
  return process.env.AGENT_CAST_RUNS_DIR || join(dirname(getConfigPath()), 'runs')
}

function getUiServerInfoPath() {
  return join(dirname(getConfigPath()), 'ui-server.json')
}

function isValidRunId(runId) {
  return typeof runId === 'string' && SAFE_ID_RE.test(runId) && !runId.includes('..')
}

function isPidAlive(pid) {
  if (!pid || typeof pid !== 'number' || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (err) {
    return err && err.code === 'EPERM'
  }
}

function killPidTree(pid) {
  if (!pid || typeof pid !== 'number' || pid <= 0) return
  if (process.platform === 'win32') {
    try {
      const child = spawn('taskkill', ['/T', '/F', '/PID', String(pid)], {
        stdio: 'ignore',
        windowsHide: true,
      })
      child.unref()
    } catch {
      // ignore
    }
    return
  }
  try {
    process.kill(pid, 'SIGTERM')
  } catch {
    return
  }
  setTimeout(() => {
    if (isPidAlive(pid)) {
      try {
        process.kill(pid, 'SIGKILL')
      } catch {
        // ignore
      }
    }
  }, 500).unref()
}

function readJsonSafe(filePath) {
  try {
    if (!existsSync(filePath)) return null
    return JSON.parse(readFileSync(filePath, 'utf8'))
  } catch {
    return null
  }
}

const DEFAULT_SCENES = [
  { id: 'plan', name: '独立出方案' },
  { id: 'check', name: '看方案' },
  { id: 'work', name: '派活' },
  { id: 'review', name: '审改动' },
  { id: 'ask', name: '随便问' },
]
const VALID_EFFORTS = new Set(['', 'default', 'off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'])

function getModelsCachePath() {
  return join(dirname(getConfigPath()), 'models-cache.json')
}

function getLimitsPath() {
  return join(dirname(getConfigPath()), 'limits.json')
}

const DEFAULT_LIMITS = { warn_tools: 40, max_tools: 0, warn_minutes: 20, max_minutes: 0, auto_stop: false }

function readLimitsConfig() {
  const raw = readJsonSafe(getLimitsPath())
  const out = { ...DEFAULT_LIMITS }
  if (raw && typeof raw === 'object') {
    for (const k of ['warn_tools', 'max_tools', 'warn_minutes', 'max_minutes']) {
      if (raw[k] !== undefined && raw[k] !== null && Number.isFinite(Number(raw[k]))) {
        out[k] = Math.max(0, Math.floor(Number(raw[k])))
      }
    }
    if ('auto_stop' in raw) out.auto_stop = Boolean(raw.auto_stop)
  }
  return out
}

function saveLimitsConfig(body) {
  const cur = readLimitsConfig()
  for (const k of ['warn_tools', 'max_tools', 'warn_minutes', 'max_minutes']) {
    if (body && body[k] !== undefined && body[k] !== null) {
      const v = Number(body[k])
      if (!Number.isFinite(v) || v < 0) return { ok: false, error: `参数 ${k} 必须是非负整数` }
      cur[k] = Math.floor(v)
    }
  }
  if (body && 'auto_stop' in body) cur.auto_stop = Boolean(body.auto_stop)
  try {
    mkdirSync(dirname(getLimitsPath()), { recursive: true })
    writeFileSync(getLimitsPath(), JSON.stringify(cur, null, 2) + '\n', 'utf8')
    return { ok: true, limits: cur, config: readFullConfig() }
  } catch (err) {
    return { ok: false, error: `保存护栏配置失败：${err.message}` }
  }
}

function readCodexDefaults() {
  const p = join(homedir(), '.codex', 'config.toml')
  try {
    if (!existsSync(p)) return { model: '', effort: '' }
    const txt = readFileSync(p, 'utf8').slice(0, 32768)
    const m = txt.match(/^\s*model\s*=\s*["']([^"']+)["']/m)
    const e = txt.match(/^\s*model_reasoning_effort\s*=\s*["']([^"']+)["']/m)
    return { model: m ? m[1].trim() : '', effort: e ? e[1].trim() : '' }
  } catch {
    return { model: '', effort: '' }
  }
}

function readCodexModelsCatalog() {
  const items = []
  const seen = new Set()
  const efforts = []
  for (const fname of ['models_cache.json', 'models_cache.codex_work_desktop.json']) {
    const raw = readJsonSafe(join(homedir(), '.codex', fname))
    const list = raw && Array.isArray(raw.models) ? raw.models : []
    const visible = list.filter((m) => m && m.visibility === 'list')
    const pool = (visible.length ? visible : list).slice().sort((a, b) => Number(a?.priority || 999) - Number(b?.priority || 999))
    for (const m of pool) {
      const slug = String(m?.slug || m?.id || '').trim()
      if (!slug || seen.has(slug)) continue
      seen.add(slug)
      const disp = String(m?.display_name || slug).trim()
      items.push({ id: slug, label: disp || slug })
      for (const lvl of m?.supported_reasoning_levels || []) {
        const ef = String(typeof lvl === 'object' ? lvl?.effort : lvl || '').trim()
        if (ef && !efforts.includes(ef)) efforts.push(ef)
      }
    }
  }
  return { items, efforts }
}

function formatModelLabel(rawId) {
  const s = String(rawId || '').trim()
  if (s.startsWith('[') && s.endsWith(']')) {
    try {
      const arr = JSON.parse(s)
      if (Array.isArray(arr) && arr.length >= 2) return `${arr[1]} (${arr[0]})`
    } catch {}
  }
  return s
}

function readConfigMembers() {
  const raw = readJsonSafe(getConfigPath())
  const members = raw && typeof raw === 'object' && raw.members ? raw.members : {}
  const tested = raw && typeof raw === 'object' && raw.tested ? raw.tested : {}
  const cache = readJsonSafe(getModelsCachePath()) || {}
  const codexDef = readCodexDefaults()
  const codexCat = readCodexModelsCatalog()
  const out = Object.entries(members).map(([id, m]) => {
    const t = tested[id] || {}
    const c = cache[id] || {}
    const kind = (m && m.kind) || ''
    let modelItems = Array.isArray(c.model_items) && c.model_items.length
      ? c.model_items
      : (Array.isArray(c.models) ? c.models.map((x) => ({ id: String(x), label: formatModelLabel(x) })) : [])
    if (!modelItems.length && kind === 'codex' && codexCat.items.length) {
      modelItems = codexCat.items
    }
    const efforts = Array.isArray(c.efforts) && c.efforts.length
      ? c.efforts
      : (kind === 'codex' && codexCat.efforts.length ? codexCat.efforts : ['low', 'medium', 'high', 'xhigh'])
    return {
      id,
      short: (m && m.short) || id,
      label: (m && m.label) || id,
      kind,
      model: (m && m.model) || '',
      effort: (m && m.effort) || '',
      detected_model: c.current_model || (kind === 'codex' ? codexDef.model : '') || '',
      detected_effort: c.current_effort || (kind === 'codex' ? codexDef.effort : '') || '',
      cached_models: modelItems.map((it) => it.id),
      cached_model_items: modelItems,
      cached_efforts: efforts,
      cache_updated_at: c.updated_at || null,
      answers: t.answers ?? null,
      writes: t.writes ?? null,
      why: t.why || '',
    }
  })
  const wg = getWebGptBridgeInfo()
  if (wg) {
    out.push({
      id: 'web-gpt',
      short: '网页版 GPT',
      label: '网页版 GPT (四端互通)',
      kind: 'web-gpt',
      model: 'ChatGPT Web (Edge 套餐)',
      effort: '',
      detected_model: 'ChatGPT Web (Edge 套餐)',
      detected_effort: '',
      cached_models: ['ChatGPT Web (Edge 套餐)'],
      cached_model_items: [{ id: 'ChatGPT Web (Edge 套餐)', label: 'ChatGPT Web (已配对 Edge 网页套餐)' }],
      cached_efforts: [],
      cache_updated_at: wg.heartbeat || null,
      answers: Boolean(wg.online),
      writes: false,
      why: wg.online
        ? `Edge 桥接在线 · 已收录 ${wg.total_jobs} 条四端互通记录`
        : `Edge 桥接未在线 · 已收录 ${wg.total_jobs} 条历史记录（请保持配对 Edge 打开）`,
      read_only: true,
      bridge_online: Boolean(wg.online),
    })
  }
  return out
}

function readFullConfig() {
  const raw = readJsonSafe(getConfigPath())
  const scenes = raw && typeof raw.scenes === 'object' && raw.scenes ? raw.scenes : {}
  return {
    ok: true,
    members: readConfigMembers(),
    scenes,
    scene_list: DEFAULT_SCENES,
    limits: readLimitsConfig(),
  }
}

function updateMemberModelConfig(member, scene = 'global', model = undefined, effort = undefined) {
  if (member === 'web-gpt') {
    return { ok: false, error: '网页版 GPT 使用已配对 Edge 浏览器的当前套餐，请在 Edge 网页端切换模型' }
  }
  const cfgPath = getConfigPath()
  const cfg = readJsonSafe(cfgPath)
  if (!cfg || !cfg.members || !cfg.members[member]) {
    return { ok: false, error: `找不到成员 ${member}` }
  }
  if (effort !== undefined && !VALID_EFFORTS.has(String(effort).trim())) {
    return { ok: false, error: `无效的思考强度：${effort}` }
  }
  const cleanScene = String(scene || 'global').trim()
  if (!cleanScene || cleanScene === 'global') {
    const mObj = cfg.members[member]
    if (model !== undefined) {
      const mv = String(model).trim()
      if (!mv || mv === 'default') delete mObj.model
      else mObj.model = mv
    }
    if (effort !== undefined) {
      const ev = String(effort).trim()
      if (!ev || ev === 'default') delete mObj.effort
      else mObj.effort = ev
    }
  } else {
    cfg.scenes = cfg.scenes || {}
    const sEntry = (cfg.scenes[cleanScene] = cfg.scenes[cleanScene] || {})
    sEntry.set = sEntry.set || {}
    const own = (sEntry.set[member] = sEntry.set[member] || {})
    if (model !== undefined) {
      const mv = String(model).trim()
      if (!mv || mv === 'default') delete own.model
      else own.model = mv
    }
    if (effort !== undefined) {
      const ev = String(effort).trim()
      if (!ev || ev === 'default') delete own.effort
      else own.effort = ev
    }
    if (!Object.keys(own).length) delete sEntry.set[member]
    if (!Object.keys(sEntry.set).length) delete sEntry.set
    if (!Object.keys(sEntry).length) delete cfg.scenes[cleanScene]
  }
  try {
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2) + '\n', 'utf8')
    return { ok: true, member, scene: cleanScene || 'global', config: readFullConfig() }
  } catch (err) {
    return { ok: false, error: `保存配置失败：${err.message}` }
  }
}

function findCastPy() {
  const home = homedir()
  const candidates = [
    join(home, '.gemini', 'config', 'skills', 'agent-cast', 'cast.py'),
    join(home, '.agents', 'skills', 'agent-cast', 'cast.py'),
    join(home, '.claude', 'skills', 'agent-cast', 'cast.py'),
  ]
  for (const p of candidates) {
    if (existsSync(p)) return p
  }
  return null
}

function probeMemberModels(member) {
  if (member === 'web-gpt') {
    const wg = getWebGptBridgeInfo()
    return Promise.resolve({
      ok: true,
      member: 'web-gpt',
      models: ['ChatGPT Web (Edge 套餐)'],
      efforts: [],
      bridge: wg,
      config: readFullConfig(),
    })
  }
  return new Promise((resolvePromise) => {
    const castPy = findCastPy()
    if (!castPy) return resolvePromise({ ok: false, error: '找不到 cast.py' })
    const py = process.platform === 'win32' ? 'python' : 'python3'
    const env = { ...process.env, AGENT_CAST_CONFIG: getConfigPath(), PYTHONUTF8: '1' }
    execFile(py, [castPy, 'models', member, '--json'], { timeout: 50000, env, windowsHide: true }, (err, stdout, stderr) => {
      if (err) {
        return resolvePromise({ ok: false, error: (stderr || stdout || err.message || '').trim().slice(-300) })
      }
      try {
        const data = JSON.parse(stdout)
        resolvePromise({ ok: true, ...data, config: readFullConfig() })
      } catch {
        resolvePromise({ ok: false, error: '解析模型列表失败' })
      }
    })
  })
}

function readJsonRequestBody(req, maxBytes = 512 * 1024) {
  return new Promise((resolvePromise, rejectPromise) => {
    let body = ''
    let size = 0
    req.setEncoding('utf8')
    req.on('data', (chunk) => {
      size += Buffer.byteLength(chunk, 'utf8')
      if (size > maxBytes) {
        rejectPromise(new Error('Payload too large'))
        req.destroy()
        return
      }
      body += chunk
    })
    req.on('end', () => {
      if (!body.trim()) return resolvePromise({})
      try {
        resolvePromise(JSON.parse(body))
      } catch {
        rejectPromise(new Error('Invalid JSON'))
      }
    })
    req.on('error', rejectPromise)
  })
}

function enrichMeta(raw) {
  const out = { ...raw }
  const now = Date.now() / 1000
  let status = String(out.status || 'unknown')
  const started = Number(out.started_at || now)
  let finished = out.finished_at != null ? Number(out.finished_at) : null
  const lastAct = Number(out.last_activity_at || out.updated_at || started)

  if (ACTIVE_STATUSES.has(status)) {
    if (out.remote) {
      const lastPush = Number(out.last_push_at || out.updated_at || started)
      if (now - lastPush > 180) {
        status = 'failed'
        out.status = 'failed'
        out.phase = '远程节点已失联（超过 3 分钟无心跳）'
        if (!out.error) out.error = '远程机器超过 3 分钟未上报状态'
        finished = lastPush
        out.finished_at = finished
      }
    } else if (out.pid && !isPidAlive(Number(out.pid))) {
      status = 'failed'
      out.status = 'failed'
      out.phase = '进程已退出（未正常收尾）'
      if (!out.error) out.error = '检测到主进程已不存在，可能被外部强制结束'
      finished = Number(out.updated_at || now)
      out.finished_at = finished
    }
  }
  const active = ACTIVE_STATUSES.has(status)
  const endTs = finished != null ? finished : now
  out.active = active
  out.elapsed_sec = Math.max(0, Math.round((endTs - started) * 10) / 10)
  out.idle_sec = active ? Math.max(0, Math.round((now - lastAct) * 10) / 10) : 0
  out.stalled = Boolean(active && out.idle_sec >= 120)
  return out
}

// ---------- Web GPT (四端互通) read-only relay adapter ----------

const WEB_GPT_PREFIX = 'webgpt-'
const WEB_GPT_CALLER_MAP = {
  agy: ['antigravity', 'Antigravity'],
  antigravity: ['antigravity', 'Antigravity'],
  codex: ['codex', 'Codex'],
  dsh: ['dsh', 'DeepSeek Harness'],
  deepseek: ['dsh', 'DeepSeek Harness'],
  claude: ['claude', 'Claude Code'],
}
const WEB_GPT_REASON_ZH = {
  quota_unconfirmed: '发送前未确认网页套餐额度（quota_unconfirmed）',
  login_required: 'Edge 网页版 ChatGPT 需要登录（login_required）',
  invalid_reply: '网页回复格式校验未通过（invalid_reply）',
  page_changed: '网页标签页发生变化（page_changed）',
  timeout: '等待网页版 GPT 回复超时（timeout）',
  need_info: '网页版 GPT 要求补充信息（need_info）',
  blocked: '网页版 GPT 标记受阻（blocked）',
}

function getWebGptConfigPath() {
  return join(homedir(), '.config', 'agent-cast', 'web-gpt.json')
}

function resolveWebGptPaths() {
  let dbPath = String(process.env.AGENT_CAST_WEB_GPT_DB || '').trim()
  let delDir = String(process.env.AGENT_CAST_WEB_GPT_DELEGATED_DIR || '').trim()
  if (!dbPath) {
    const cfg = readJsonSafe(getWebGptConfigPath())
    if (cfg && typeof cfg === 'object') {
      dbPath = String(cfg.db_path || '').trim()
      if (!delDir) delDir = String(cfg.delegated_dir || '').trim()
    }
  }
  if (dbPath && !delDir) {
    const cand = resolve(dirname(dbPath), '..', '..', 'delegated-v3')
    if (existsSync(cand)) delDir = cand
  }
  return { dbPath, delDir }
}

function openWebGptDbRo(dbPath) {
  if (!DatabaseSync || !dbPath || !existsSync(dbPath)) return null
  try {
    return new DatabaseSync(dbPath, { readOnly: true })
  } catch {
    return null
  }
}

function readWebGptDelegated(delDir, kfId) {
  const out = {}
  if (!delDir || !kfId) return out
  const kdir = join(delDir, kfId)
  if (!existsSync(kdir)) return out
  for (const name of ['started', 'attempt', 'sent', 'receipt']) {
    const data = readJsonSafe(join(kdir, `${name}.json`))
    if (data && typeof data === 'object') out[name] = data
  }
  return out
}

function mapWebGptStatus(rawStatus, reason) {
  const st = String(rawStatus || '').trim().toLowerCase()
  const rsn = String(reason || '').trim()
  const rsnZh = rsn ? (WEB_GPT_REASON_ZH[rsn] || rsn) : ''
  if (st === 'queued' || st === 'pending' || st === 'new') {
    return ['starting', 'init', '已入队，等待 Edge 扩展领单', '']
  }
  if (st === 'claimed' || st === 'sending' || st === 'sent' || st === 'running' || st === 'waiting' || st === 'in_progress') {
    return ['running', 'thinking', '网页版 GPT 正在思考与生成回复', '']
  }
  if (st === 'done') return ['completed', 'done', '已回收网页版 GPT 回执', '']
  if (st === 'need_info') {
    return ['warning', 'done', '需要补充信息（need_info）', rsnZh || '网页版 GPT 要求补充信息，尚未通过（need_info）']
  }
  if (st === 'cancelled' || st === 'canceled') return ['cancelled', 'done', '任务已取消', rsnZh || '任务已取消']
  if (st === 'timeout' || st === 'timed_out') return ['timeout', 'done', '等待网页版 GPT 回复超时', rsnZh || '等待网页版 GPT 回复超时']
  return ['failed', 'done', `执行失败（${st || 'failed'}）`, rsnZh || `网页版 GPT 任务失败（${st || 'unknown'}）`]
}

function formatWebGptAnswer(kfId, webId, version, callerLabel, rawStatus, reason, resultObj, localVerified) {
  const lines = []
  lines.push(`### 网页版 GPT 四端互通回执 · \`${kfId || webId}\``)
  const bits = [`发起端：**${callerLabel}**`, `网页编号：\`${webId}\``]
  if (version) bits.push(`版本：\`${version}\``)
  bits.push(`状态：\`${rawStatus}\``)
  if (localVerified === true) bits.push('本地复算：**已核验通过**')
  else if (localVerified === false) bits.push('本地复算：未启用/待核验')
  lines.push(bits.join(' · '))
  lines.push('')
  if (reason) {
    lines.push(`> **原因**：${WEB_GPT_REASON_ZH[reason] || reason}`)
    lines.push('')
  }
  if (resultObj && typeof resultObj === 'object') {
    const summary = String(resultObj.summary || '').trim()
    if (summary) {
      lines.push('#### 摘要', summary, '')
    }
    if (Array.isArray(resultObj.findings) && resultObj.findings.length) {
      lines.push(`#### 发现问题（${resultObj.findings.length} 项）`)
      resultObj.findings.forEach((item, idx) => {
        if (item && typeof item === 'object') {
          const sev = String(item.severity || 'info').toUpperCase()
          const loc = String(item.location || '').trim()
          const issue = String(item.issue || '').trim()
          const ce = String(item.counterexample || '').trim()
          const chk = String(item.local_check || '').trim()
          lines.push(`${idx + 1}. **[${sev}]** ${loc ? `\`${loc}\` — ` : ''}${issue || '(无描述)'}`)
          if (ce) lines.push(`   - 反例：${ce}`)
          if (chk) lines.push(`   - 建议核查：${chk}`)
        } else {
          lines.push(`${idx + 1}. ${String(item)}`)
        }
      })
      lines.push('')
    }
    if (Array.isArray(resultObj.missing_info) && resultObj.missing_info.length) {
      lines.push(`#### 缺失信息（${resultObj.missing_info.length} 项）`)
      for (const m of resultObj.missing_info) lines.push(`- ${String(m)}`)
      lines.push('')
    }
    const untested = String(resultObj.untested || '').trim()
    if (untested) {
      lines.push('#### 未测边界', untested)
    }
  }
  return lines.join('\n').trim()
}

function buildWebGptMeta(row, bridgeHb, delDir) {
  const now = Date.now() / 1000
  const webId = String(row.id || '')
  const kfId = String(row.kf || '')
  const src = String(row.source || '').trim().toLowerCase()
  const version = String(row.version || '')
  const rawStatus = String(row.status || 'unknown')
  const reason = String(row.reason || '').trim()
  let created = row.created != null ? Number(row.created) : null
  const updated = row.updated != null ? Number(row.updated) : (created || now)

  const delData = readWebGptDelegated(delDir, kfId)
  const startedRec = delData.started || {}
  const receiptRec = delData.receipt || {}
  if (!created && typeof startedRec.time === 'number') created = startedRec.time
  const startedAt = created || updated

  let resultObj = null
  if (row.result) {
    try {
      const parsed = JSON.parse(row.result)
      if (parsed && typeof parsed === 'object') resultObj = parsed
    } catch {}
  }
  if (!resultObj && receiptRec.result && typeof receiptRec.result === 'object') {
    resultObj = receiptRec.result
  }

  const localVerified = Object.prototype.hasOwnProperty.call(receiptRec, 'local_verified') ? receiptRec.local_verified : null
  const [callerId, callerLabel] = WEB_GPT_CALLER_MAP[src] || [src || 'web-gpt-relay', src || '知识工厂四端互通']
  const [status, stage, phase, errMsg] = mapWebGptStatus(rawStatus, reason)
  const bridgeOnline = Boolean(bridgeHb != null && (now - bridgeHb) <= 120)

  const summaryText = resultObj && typeof resultObj.summary === 'string' ? resultObj.summary.trim() : ''
  const findingsCnt = resultObj && Array.isArray(resultObj.findings) ? resultObj.findings.length : 0
  const previewParts = []
  if (kfId) previewParts.push(`[${kfId}]`)
  if (version) previewParts.push(version)
  if (summaryText) previewParts.push(summaryText)
  else if (errMsg) previewParts.push(errMsg)
  const taskPreview = (previewParts.join(' · ') || `网页版 GPT 任务 ${webId}`).slice(0, 260)

  const active = ACTIVE_STATUSES.has(status)
  const finishedAt = active ? null : updated
  const elapsed = Math.max(0, Math.round(((finishedAt != null ? finishedAt : now) - startedAt) * 10) / 10)
  const idleSec = active ? Math.max(0, Math.round((now - updated) * 10) / 10) : 0

  const answerMd = formatWebGptAnswer(kfId, webId, version, callerLabel, rawStatus, reason, resultObj, localVerified)

  const meta = {
    run_id: WEB_GPT_PREFIX + webId,
    member: 'web-gpt',
    short: '网页版 GPT',
    label: '网页版 GPT (四端互通)',
    kind: 'web-gpt',
    model: 'ChatGPT Web (Edge 套餐)',
    effort: '',
    scene: 'web-review',
    scene_name: '四端互通复核',
    caller: callerId,
    caller_label: callerLabel,
    folder: '知识工厂四端互通 (WebGptRelay)',
    folder_name: '知识工厂 · 网页版 GPT',
    task_preview: taskPreview,
    status,
    stage,
    phase: phase + (findingsCnt ? ` · 发现 ${findingsCnt} 项` : ''),
    active,
    stalled: Boolean(active && idleSec >= 120),
    started_at: startedAt,
    updated_at: updated,
    last_activity_at: updated,
    finished_at: finishedAt,
    elapsed_sec: elapsed,
    idle_sec: idleSec,
    tool_count: (!active || (rawStatus !== 'queued' && rawStatus !== 'pending')) ? 1 : 0,
    changed_files: [],
    error: errMsg,
    answer_preview: answerMd.slice(0, 400),
    usage: {},
    kf_task_id: kfId,
    web_task_id: webId,
    web_version: version,
    web_gpt_status: rawStatus,
    local_verified: localVerified,
    bridge_online: bridgeOnline,
    bridge_heartbeat: bridgeHb,
    read_only_external: true,
  }
  return { meta, resultObj, delData, answerMd }
}

function getWebGptBridgeInfo() {
  const { dbPath } = resolveWebGptPaths()
  const db = openWebGptDbRo(dbPath)
  if (!db) return null
  try {
    const hbRow = db.prepare('SELECT extension, heartbeat FROM bridge LIMIT 1').get()
    const totalRow = db.prepare('SELECT COUNT(*) AS c FROM jobs').get()
    const activeRow = db.prepare(
      "SELECT COUNT(*) AS c FROM jobs WHERE lower(status) IN ('queued','pending','claimed','sending','sent','running','waiting')"
    ).get()
    const hb = hbRow && hbRow.heartbeat != null ? Number(hbRow.heartbeat) : null
    const online = Boolean(hb != null && (Date.now() / 1000 - hb) <= 120)
    return {
      configured: true,
      db_path: dbPath,
      online,
      heartbeat: hb,
      total_jobs: Number(totalRow?.c || 0),
      active_jobs: Number(activeRow?.c || 0),
    }
  } catch {
    return null
  } finally {
    try { db.close() } catch {}
  }
}

function listWebGptRuns(limit = 40) {
  const { dbPath, delDir } = resolveWebGptPaths()
  const db = openWebGptDbRo(dbPath)
  if (!db) return []
  try {
    const hbRow = db.prepare('SELECT heartbeat FROM bridge LIMIT 1').get()
    const bridgeHb = hbRow && hbRow.heartbeat != null ? Number(hbRow.heartbeat) : null
    const rows = db.prepare(
      `SELECT j.id, j.status, j.deadline, j.reason, j.result, j.updated,
              k.kf, k.source, k.version, k.created
       FROM jobs j
       LEFT JOIN kf_reviews k ON k.web_id = j.id
       ORDER BY COALESCE(j.updated, k.created, 0) DESC
       LIMIT ?`
    ).all(Math.max(1, Number(limit) || 40))
    return rows.map((row) => buildWebGptMeta(row, bridgeHb, delDir).meta)
  } catch {
    return []
  } finally {
    try { db.close() } catch {}
  }
}

function readWebGptRun(runId, afterSeq = 0, maxEvents = 350, includeAnswer = false) {
  if (!runId.startsWith(WEB_GPT_PREFIX)) return null
  const webId = runId.slice(WEB_GPT_PREFIX.length)
  if (!webId) return null
  const { dbPath, delDir } = resolveWebGptPaths()
  const db = openWebGptDbRo(dbPath)
  if (!db) return null
  try {
    const hbRow = db.prepare('SELECT heartbeat FROM bridge LIMIT 1').get()
    const bridgeHb = hbRow && hbRow.heartbeat != null ? Number(hbRow.heartbeat) : null
    const row = db.prepare(
      `SELECT j.id, j.status, j.deadline, j.reason, j.result, j.updated,
              k.kf, k.source, k.version, k.created
       FROM jobs j
       LEFT JOIN kf_reviews k ON k.web_id = j.id
       WHERE j.id = ?
       LIMIT 1`
    ).get(webId)
    if (!row) return null
    const { meta, resultObj, delData, answerMd } = buildWebGptMeta(row, bridgeHb, delDir)
    const kfId = meta.kf_task_id || ''
    const version = meta.web_version || ''
    const callerLabel = meta.caller_label || '知识工厂'
    const reason = String(row.reason || '').trim()

    const allEvents = []
    let seq = 0
    const addEv = (type, title, detail = '', ts = meta.started_at) => {
      seq += 1
      allEvents.push({ seq, ts: ts || meta.started_at, type, title, detail })
    }

    addEv(
      'status',
      `发起端 ${callerLabel} 派发网页版 GPT 工单`,
      `工单号：${kfId || '—'} · 网页编号：${webId}${version ? ` · 版本：${version}` : ''}`,
      meta.started_at,
    )

    const attempt = delData.attempt || {}
    const doctor = attempt.doctor && typeof attempt.doctor === 'object' ? attempt.doctor : {}
    if (Object.keys(doctor).length || bridgeHb != null) {
      const edgeOk = Object.prototype.hasOwnProperty.call(doctor, 'edge_connected') ? doctor.edge_connected : meta.bridge_online
      addEv(
        'tool_start',
        'Edge 网页桥接派单',
        `Edge 连接：${edgeOk ? '正常' : '未在线'} · 套餐校验：${doctor.quota || '发送前页面核对'}`,
        typeof attempt.time === 'number' ? attempt.time : meta.started_at,
      )
    }

    if (resultObj && typeof resultObj === 'object') {
      const summary = String(resultObj.summary || '').trim()
      const findings = Array.isArray(resultObj.findings) ? resultObj.findings : []
      const missing = Array.isArray(resultObj.missing_info) ? resultObj.missing_info : []
      addEv(
        'message',
        `网页版 GPT 返回结构化回执（发现 ${findings.length} 项 · 缺失 ${missing.length} 项）`,
        summary || '已收到结构化回执，详见右侧「最终输出」标签。',
        meta.updated_at,
      )
    }

    if (meta.active) {
      addEv('status', meta.phase, 'Edge 扩展正在处理或等待网页版 GPT 生成回复…', meta.updated_at)
    } else if (meta.status === 'completed') {
      const lvTxt = meta.local_verified === true ? '（本地复算已核验）' : '（已回收回执）'
      addEv('done', `已完成 ${lvTxt}`, meta.phase || '', meta.updated_at)
    } else {
      addEv('error', meta.phase, meta.error || reason, meta.updated_at)
    }

    const startAfter = Number(afterSeq) || 0
    const filtered = allEvents.filter((e) => e.seq > startAfter)
    const hasMore = filtered.length > maxEvents
    const events = filtered.slice(0, maxEvents)
    const lastSeq = events.length ? events[events.length - 1].seq : startAfter
    const out = { meta, events, last_seq: lastSeq, has_more: hasMore }
    if (includeAnswer) out.answer = answerMd
    return out
  } catch {
    return null
  } finally {
    try { db.close() } catch {}
  }
}

function readWebGptRawLog(runId) {
  if (!runId.startsWith(WEB_GPT_PREFIX)) return { ok: false, error: '无效的网页版 GPT 记录编号', text: '', log_path: '' }
  const webId = runId.slice(WEB_GPT_PREFIX.length)
  const { dbPath, delDir } = resolveWebGptPaths()
  const db = openWebGptDbRo(dbPath)
  if (!db) return { ok: false, error: '网页版 GPT 状态库不可用', text: '', log_path: dbPath }
  try {
    const row = db.prepare(
      `SELECT j.id, j.status, j.deadline, j.reason, j.result, j.updated,
              k.kf, k.source, k.version, k.created
       FROM jobs j
       LEFT JOIN kf_reviews k ON k.web_id = j.id
       WHERE j.id = ?
       LIMIT 1`
    ).get(webId)
    if (!row) return { ok: false, error: '找不到该网页版 GPT 任务记录', text: '', log_path: dbPath }
    const kfId = String(row.kf || '')
    let parsedRes = null
    if (row.result) {
      try { parsedRes = JSON.parse(row.result) } catch {}
    }
    const payload = {
      kf_task_id: kfId,
      web_task_id: webId,
      source: row.source,
      version: row.version,
      status: row.status,
      reason: row.reason,
      created: row.created,
      updated: row.updated,
      result: parsedRes,
      delegated_v3: readWebGptDelegated(delDir, kfId),
    }
    const text = JSON.stringify(payload, null, 2)
    return { ok: true, text, log_path: `${dbPath}#${webId}`, truncated: false, size: Buffer.byteLength(text, 'utf8') }
  } catch (err) {
    return { ok: false, error: err.message, text: '', log_path: dbPath }
  } finally {
    try { db.close() } catch {}
  }
}

export function listRuns(limit = 50) {
  const dir = getRunsDir()
  const items = []
  if (existsSync(dir)) {
    let names = []
    try {
      names = readdirSync(dir)
    } catch {
      names = []
    }
    for (const name of names) {
      if (!isValidRunId(name)) continue
      const raw = readJsonSafe(join(dir, name, 'meta.json'))
      if (raw && typeof raw === 'object') {
        items.push(enrichMeta(raw))
      }
    }
  }
  const lim = Math.max(1, Number(limit) || 50)
  items.push(...listWebGptRuns(lim))
  items.sort((a, b) => {
    if (a.active !== b.active) return a.active ? -1 : 1
    return Number(b.started_at || 0) - Number(a.started_at || 0)
  })
  return items.slice(0, lim)
}

export function readRun(runId, afterSeq = 0, maxEvents = 350, includeAnswer = false) {
  if (!isValidRunId(runId)) return null
  if (runId.startsWith(WEB_GPT_PREFIX)) {
    return readWebGptRun(runId, afterSeq, maxEvents, includeAnswer)
  }
  const rdir = join(getRunsDir(), runId)
  const raw = readJsonSafe(join(rdir, 'meta.json'))
  if (!raw || typeof raw !== 'object') return null
  const meta = enrichMeta(raw)
  const events = []
  let lastSeq = Number(afterSeq) || 0
  let hasMore = false
  const epath = join(rdir, 'events.jsonl')
  if (existsSync(epath)) {
    try {
      const lines = readFileSync(epath, 'utf8').split(/\r?\n/)
      for (const line of lines) {
        if (!line.trim()) continue
        let ev
        try {
          ev = JSON.parse(line)
        } catch {
          continue
        }
        const seq = Number(ev.seq || 0)
        if (seq <= lastSeq) continue
        if (events.length < maxEvents) {
          events.push(ev)
          if (seq > lastSeq) lastSeq = seq
        } else {
          hasMore = true
          break
        }
      }
    } catch {
      // ignore concurrent read glitch
    }
  }
  const result = { meta, events, last_seq: lastSeq, has_more: hasMore }
  if (includeAnswer) {
    const apath = join(rdir, 'answer.md')
    if (existsSync(apath)) {
      try {
        result.answer = readFileSync(apath, 'utf8').slice(0, 120000)
      } catch {
        result.answer = meta.answer_preview || ''
      }
    } else {
      result.answer = meta.answer_preview || ''
    }
  }
  return result
}

export function readRawLog(runId, tailBytes = 65536) {
  if (String(runId || '').startsWith(WEB_GPT_PREFIX)) {
    return readWebGptRawLog(runId)
  }
  const data = readRun(runId, 1e9, 0, false)
  if (!data) return { ok: false, error: '找不到该运行记录', text: '', log_path: '' }
  const logPath = String(data.meta.log_path || '')
  if (!logPath || !existsSync(logPath)) {
    return { ok: false, error: '日志文件不存在或已被清理', text: '', log_path: logPath }
  }
  try {
    const st = statSync(logPath)
    const buf = readFileSync(logPath)
    const sliced = buf.length > tailBytes ? buf.subarray(buf.length - tailBytes) : buf
    return {
      ok: true,
      text: sliced.toString('utf8').replace(ANSI_RE, ''),
      log_path: logPath,
      truncated: st.size > tailBytes,
      size: st.size,
    }
  } catch (err) {
    return { ok: false, error: err.message, text: '', log_path: logPath }
  }
}

export function requestCancel(runId) {
  if (!isValidRunId(runId)) return { ok: false, error: '无效的 run_id' }
  if (runId.startsWith(WEB_GPT_PREFIX)) {
    return { ok: false, error: '网页版 GPT 任务由知识工厂四端互通只读监控，请在四端互通或 Edge 中操作' }
  }
  const rdir = join(getRunsDir(), runId)
  const raw = readJsonSafe(join(rdir, 'meta.json'))
  if (!raw) return { ok: false, error: '找不到该运行记录' }
  const meta = enrichMeta(raw)
  if (!meta.active) {
    return { ok: true, already_finished: true, status: meta.status }
  }
  try {
    writeFileSync(
      join(rdir, 'cancel.req'),
      JSON.stringify({ requested_at: Date.now() / 1000, by: 'mcp-app' }) + '\n',
      'utf8',
    )
  } catch (err) {
    return { ok: false, error: `写入中止标记失败：${err.message}` }
  }
  const childPid = Number(meta.child_pid || 0)
  const mainPid = Number(meta.pid || 0)
  setTimeout(() => {
    const cur = readRun(runId, 1e9, 0, false)
    if (cur && !cur.meta.active) return
    if (childPid && isPidAlive(childPid)) killPidTree(childPid)
    setTimeout(() => {
      const cur2 = readRun(runId, 1e9, 0, false)
      if (cur2 && !cur2.meta.active) return
      if (mainPid && isPidAlive(mainPid)) killPidTree(mainPid)
    }, 600).unref()
  }, 2500).unref()
  return { ok: true, already_finished: false, run_id: runId }
}

export function deleteRun(runId) {
  if (!isValidRunId(runId)) return { ok: false, error: '无效的 run_id' }
  if (runId.startsWith(WEB_GPT_PREFIX)) {
    return { ok: false, error: '网页版 GPT 记录来自知识工厂数据库（只读），不支持从监控器删除' }
  }
  const rdir = join(getRunsDir(), runId)
  if (!existsSync(rdir)) return { ok: false, error: '记录不存在' }
  const raw = readJsonSafe(join(rdir, 'meta.json'))
  if (raw && enrichMeta(raw).active) {
    return { ok: false, error: '正在运行中的任务不能直接删除，请先停止' }
  }
  try {
    rmSync(rdir, { recursive: true, force: true })
    return { ok: true, run_id: runId }
  } catch (err) {
    return { ok: false, error: err.message }
  }
}

export function clearFinishedRuns() {
  let removed = 0
  for (const r of listRuns(300)) {
    if (r.read_only_external) continue
    if (!r.active) {
      const res = deleteRun(r.run_id)
      if (res.ok) removed += 1
    }
  }
  return { ok: true, removed }
}

function httpGetJson(urlStr, timeoutMs = 700) {
  return new Promise((resolvePromise) => {
    let settled = false
    const finish = (val) => {
      if (!settled) {
        settled = true
        resolvePromise(val)
      }
    }
    try {
      const req = httpRequest(urlStr, { method: 'GET', timeout: timeoutMs }, (res) => {
        if (res.statusCode !== 200) {
          res.resume()
          return finish(null)
        }
        let body = ''
        res.setEncoding('utf8')
        res.on('data', (chunk) => {
          body += chunk
        })
        res.on('end', () => {
          try {
            finish(JSON.parse(body))
          } catch {
            finish(null)
          }
        })
      })
      req.on('error', () => finish(null))
      req.on('timeout', () => {
        req.destroy()
        finish(null)
      })
      req.end()
    } catch {
      finish(null)
    }
  })
}

async function getExternalWebServerStatus() {
  const info = readJsonSafe(getUiServerInfoPath())
  if (!info || !info.url) return { running: false }
  const url = String(info.url).replace(/\/+$/, '')
  const health = await httpGetJson(`${url}/api/health`, 600)
  if (!health || !health.ok) return { running: false }
  const wantRuns = resolve(getRunsDir()).toLowerCase()
  const gotRuns = resolve(String(health.runs_root || '')).toLowerCase()
  if (gotRuns && wantRuns && gotRuns !== wantRuns) return { running: false }
  return { running: true, url, port: health.port || info.port, pid: health.pid || info.pid }
}

function isLocalOrigin(req) {
  const origin = String(req.headers.origin || '').trim()
  if (!origin) return true
  try {
    const h = new URL(origin).hostname
    return h === '127.0.0.1' || h === 'localhost' || h === '::1'
  } catch {
    return false
  }
}

function readDashboardHtml() {
  const htmlPath = join(ROOT, 'server', 'dashboard.html')
  if (existsSync(htmlPath)) {
    return readFileSync(htmlPath, 'utf8')
  }
  return '<!doctype html><meta charset="utf-8"><title>Agent Cast</title><p>dashboard.html missing</p>'
}

function openInOsBrowser(url) {
  try {
    if (process.platform === 'win32') {
      spawn('cmd', ['/c', 'start', '', url], { detached: true, stdio: 'ignore', windowsHide: true }).unref()
    } else if (process.platform === 'darwin') {
      spawn('open', [url], { detached: true, stdio: 'ignore' }).unref()
    } else {
      spawn('xdg-open', [url], { detached: true, stdio: 'ignore' }).unref()
    }
  } catch {
    // ignore
  }
}

function startEmbeddedWebServer(preferredPort = DEFAULT_WEB_PORT, version = '1.0.0') {
  const sseTimers = new Set()

  const server = createServer((req, res) => {
    const urlObj = new URL(req.url || '/', 'http://127.0.0.1')
    const pathname = urlObj.pathname

    const sendJson = (code, data) => {
      const body = Buffer.from(JSON.stringify(data), 'utf8')
      res.writeHead(code, {
        'Content-Type': 'application/json; charset=utf-8',
        'Content-Length': body.length,
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
      })
      res.end(body)
    }

    if (req.method === 'GET' || req.method === 'HEAD') {
      if (pathname === '/' || pathname === '/index.html') {
        const html = Buffer.from(readDashboardHtml(), 'utf8')
        res.writeHead(200, {
          'Content-Type': 'text/html; charset=utf-8',
          'Content-Length': html.length,
          'Cache-Control': 'no-store',
          'X-Content-Type-Options': 'nosniff',
        })
        if (req.method === 'HEAD') return res.end()
        return res.end(html)
      }

      if (pathname === '/api/health') {
        const addr = server.address()
        return sendJson(200, {
          ok: true,
          version,
          pid: process.pid,
          port: addr && typeof addr === 'object' ? addr.port : preferredPort,
          runs_root: resolve(getRunsDir()),
          host: 'agent-cast-monitor',
        })
      }

      if (pathname === '/api/runs') {
        const limit = Number(urlObj.searchParams.get('limit') || 60)
        return sendJson(200, {
          ok: true,
          runs: listRuns(limit),
          members: readConfigMembers(),
          server_ts: Date.now() / 1000,
        })
      }

      if (pathname === '/api/config') {
        return sendJson(200, readFullConfig())
      }

      if (pathname === '/api/stream') {
        const selectedParam = urlObj.searchParams.get('run') || ''
        let lastSeq = Number(urlObj.searchParams.get('after') || 0) || 0
        res.writeHead(200, {
          'Content-Type': 'text/event-stream; charset=utf-8',
          'Cache-Control': 'no-cache',
          Connection: 'keep-alive',
          'X-Accel-Buffering': 'no',
        })

        let lastRunsSig = ''
        let lastMetaSig = ''
        let lastPing = Date.now()
        let closed = false

        const push = (eventName, payload) => {
          if (closed) return false
          try {
            res.write(`event: ${eventName}\ndata: ${JSON.stringify(payload)}\n\n`)
            return true
          } catch {
            closed = true
            return false
          }
        }

        const tick = () => {
          if (closed) return
          const runs = listRuns(60)
          const runsSig = JSON.stringify(
            runs.map((r) => [
              r.run_id,
              r.status,
              r.phase,
              r.event_count,
              r.tool_count,
              (r.changed_files || []).length,
              Math.floor(Number(r.updated_at || 0)),
            ]),
          )
          if (runsSig !== lastRunsSig) {
            lastRunsSig = runsSig
            if (!push('runs', { runs, members: readConfigMembers(), server_ts: Date.now() / 1000 })) return
          }
          const targetId = selectedParam || (runs[0] ? runs[0].run_id : '')
          if (targetId) {
            const detail = readRun(targetId, lastSeq, 300, true)
            if (detail) {
              const m = detail.meta
              const metaSig = JSON.stringify([
                m.run_id,
                m.status,
                m.phase,
                m.event_count,
                m.tool_count,
                m.thought_chars,
                m.output_chars,
                m.changed_files,
                m.plan,
                m.usage,
                m.error,
                m.problems,
                m.session,
                Boolean(detail.answer),
              ])
              if (detail.events.length || metaSig !== lastMetaSig) {
                lastMetaSig = metaSig
                lastSeq = detail.last_seq
                if (
                  !push('delta', {
                    run_id: targetId,
                    meta: m,
                    events: detail.events,
                    last_seq: lastSeq,
                    answer: detail.answer || '',
                    server_ts: Date.now() / 1000,
                  })
                ) {
                  return
                }
              }
            }
          }
          if (Date.now() - lastPing >= 15000) {
            lastPing = Date.now()
            try {
              res.write(': keepalive\n\n')
            } catch {
              closed = true
            }
          }
        }

        tick()
        const timer = setInterval(tick, 350)
        sseTimers.add(timer)
        req.on('close', () => {
          closed = true
          clearInterval(timer)
          sseTimers.delete(timer)
        })
        return
      }

      if (pathname.startsWith('/api/runs/')) {
        const parts = pathname.slice('/api/runs/'.length).replace(/^\/+|\/+$/g, '').split('/')
        const runId = decodeURIComponent(parts[0] || '')
        if (parts.length === 1) {
          const after = Number(urlObj.searchParams.get('after') || 0) || 0
          const incAns = urlObj.searchParams.get('answer') !== '0'
          const data = readRun(runId, after, 600, incAns)
          if (!data) return sendJson(404, { ok: false, error: '找不到该任务记录' })
          return sendJson(200, { ok: true, ...data })
        }
        if (parts.length === 2 && parts[1] === 'log') {
          const logRes = readRawLog(runId)
          return sendJson(logRes.ok ? 200 : 404, logRes)
        }
      }
      return sendJson(404, { ok: false, error: 'Not found' })
    }

    if (req.method === 'POST') {
      if (!isLocalOrigin(req)) return sendJson(403, { ok: false, error: 'Forbidden origin' })
      if (pathname === '/api/config/model') {
        readJsonRequestBody(req)
          .then((body) => {
            const res = updateMemberModelConfig(
              String(body.member || ''),
              String(body.scene || 'global'),
              'model' in body ? body.model : undefined,
              'effort' in body ? body.effort : undefined,
            )
            sendJson(res.ok ? 200 : 400, res)
          })
          .catch((e) => sendJson(400, { ok: false, error: e.message }))
        return
      }
      if (pathname === '/api/config/limits') {
        readJsonRequestBody(req)
          .then((body) => {
            const res = saveLimitsConfig(body)
            sendJson(res.ok ? 200 : 400, res)
          })
          .catch((e) => sendJson(400, { ok: false, error: e.message }))
        return
      }
      if (pathname === '/api/models/probe') {
        readJsonRequestBody(req)
          .then(async (body) => {
            const member = String(body.member || '').trim()
            if (!member) return sendJson(400, { ok: false, error: '缺少 member 参数' })
            const res = await probeMemberModels(member)
            sendJson(res.ok ? 200 : 400, res)
          })
          .catch((e) => sendJson(400, { ok: false, error: e.message }))
        return
      }
      req.resume()
      if (pathname === '/api/runs/clear') {
        return sendJson(200, clearFinishedRuns())
      }
      if (pathname.startsWith('/api/runs/')) {
        const parts = pathname.slice('/api/runs/'.length).replace(/^\/+|\/+$/g, '').split('/')
        if (parts.length === 2) {
          const runId = decodeURIComponent(parts[0] || '')
          if (parts[1] === 'cancel') {
            const r = requestCancel(runId)
            return sendJson(r.ok ? 200 : 400, r)
          }
          if (parts[1] === 'delete') {
            const r = deleteRun(runId)
            return sendJson(r.ok ? 200 : 400, r)
          }
        }
      }
      return sendJson(404, { ok: false, error: 'Not found' })
    }

    return sendJson(405, { ok: false, error: 'Method not allowed' })
  })

  const candidates = [preferredPort]
  for (let p = preferredPort + 1; p < preferredPort + 20; p++) candidates.push(p)
  candidates.push(0)

  const listenNext = (idx) =>
    new Promise((resolvePromise, rejectPromise) => {
      const port = candidates[idx]
      const onErr = (err) => {
        if (idx + 1 < candidates.length) {
          listenNext(idx + 1).then(resolvePromise, rejectPromise)
        } else {
          rejectPromise(err)
        }
      }
      server.once('error', onErr)
      server.listen(port, '127.0.0.1', () => {
        server.removeListener('error', onErr)
        const actualPort = server.address().port
        const url = `http://127.0.0.1:${actualPort}`
        try {
          mkdirSync(dirname(getUiServerInfoPath()), { recursive: true })
          writeFileSync(
            getUiServerInfoPath(),
            JSON.stringify(
              {
                url,
                port: actualPort,
                pid: process.pid,
                runs_root: resolve(getRunsDir()),
                host: 'agent-cast-monitor',
                started_at: Date.now() / 1000,
              },
              null,
              2,
            ) + '\n',
            'utf8',
          )
        } catch {
          // ignore
        }
        resolvePromise({
          url,
          port: actualPort,
          close: () =>
            new Promise((done) => {
              for (const t of sseTimers) clearInterval(t)
              sseTimers.clear()
              try {
                const cur = readJsonSafe(getUiServerInfoPath())
                if (cur && cur.pid === process.pid) unlinkSync(getUiServerInfoPath())
              } catch {
                // ignore
              }
              server.close(() => done())
            }),
        })
      })
    })

  return listenNext(0)
}

function readAppHtml(customHtmlPath) {
  const htmlPath =
    customHtmlPath ||
    process.env.AGENT_CAST_MONITOR_APP_HTML ||
    join(ROOT, 'dist', 'monitor-app.html')
  if (!existsSync(htmlPath)) {
    throw new Error(`Monitor UI bundle missing at ${htmlPath}. Run: npm run build`)
  }
  return readFileSync(htmlPath, 'utf8')
}

function resourceMeta() {
  return { ui: { prefersBorder: false } }
}

export const TOOL_DEFINITIONS = [
  {
    name: 'monitor_agent_cast',
    title: 'Agent Cast 监控',
    description:
      '在 Antigravity 右侧边栏打开 Agent Cast 实时监控面板，可视化查看外部 Agent（Codex/Claude/Gemini/DSH 等）的思考过程、工具调用、改动文件与运行耗时，并支持一键停止任务和打开浏览器大屏看板。在运行 cast.py run 前或运行期间调用即可；空参直接打开面板。',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      properties: {
        run_id: { type: 'string', description: '可选：指定要聚焦查看的 run_id' },
        member: { type: 'string', description: '可选：即将调用或正在运行的成员名（如 codex、dsh）' },
        scene: { type: 'string', description: '可选：当前场景（如 work、review、plan）' },
        folder: { type: 'string', description: '可选：目标工作目录路径' },
        open_web: { type: 'boolean', description: '可选：为 true 时同步启动并在浏览器打开本地 Web 大屏看板' },
      },
    },
    _meta: {
      ui: { resourceUri: APP_URI },
      'com.google.antigravity/ui': {
        entrypoints: [
          { type: 'aux_pane', title: 'Agent Cast 监控' },
          { type: 'global', title: 'Agent Cast 监控' },
        ],
      },
    },
  },
  {
    name: 'cast_app_poll',
    title: 'Poll agent-cast runs and delta events',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      properties: {
        run_id: { type: 'string' },
        after_seq: { type: 'number' },
        limit: { type: 'number' },
        include_answer: { type: 'boolean' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_get_log',
    title: 'Read raw progress log',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      required: ['run_id'],
      properties: {
        run_id: { type: 'string' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_cancel_run',
    title: 'Cancel active agent-cast run',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      required: ['run_id'],
      properties: {
        run_id: { type: 'string' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_delete_run',
    title: 'Delete finished run',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      required: ['run_id'],
      properties: {
        run_id: { type: 'string' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_clear_finished',
    title: 'Clear finished runs',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      properties: {},
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_open_web_ui',
    title: 'Ensure and open local Web Dashboard',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      properties: {
        run_id: { type: 'string' },
        open_browser: { type: 'boolean' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_get_config',
    title: 'Get members, scenes, and cached models',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: { type: 'object', additionalProperties: false, properties: {} },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_probe_models',
    title: 'Probe available models for a member',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      required: ['member'],
      properties: { member: { type: 'string' } },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_set_model',
    title: 'Set member model and reasoning effort',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      required: ['member'],
      properties: {
        member: { type: 'string' },
        scene: { type: 'string' },
        model: { type: 'string' },
        effort: { type: 'string' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
  {
    name: 'cast_app_set_limits',
    title: 'Set single-run warning and circuit-breaker limits',
    description: 'Internal app-only tool for agent-cast-monitor MCP App.',
    inputSchema: {
      type: 'object',
      additionalProperties: false,
      properties: {
        warn_tools: { type: 'number' },
        max_tools: { type: 'number' },
        warn_minutes: { type: 'number' },
        max_minutes: { type: 'number' },
        auto_stop: { type: 'boolean' },
      },
    },
    _meta: { ui: { visibility: ['app'] } },
  },
]

export function createMcpRuntime(options = {}) {
  const pkg = readJsonSafe(join(ROOT, 'package.json')) || {}
  const pkgVersion = pkg.version || '1.0.0'
  let embeddedWeb = null
  let webStartPromise = null

  async function ensureWebDashboard(runId = '', openBrowser = false) {
    if (embeddedWeb) {
      const runUrl = runId ? `${embeddedWeb.url}/?run=${encodeURIComponent(runId)}` : embeddedWeb.url
      if (openBrowser) openInOsBrowser(runUrl)
      return { ok: true, url: embeddedWeb.url, run_url: runUrl }
    }
    const ext = await getExternalWebServerStatus()
    if (ext.running && ext.url) {
      const runUrl = runId ? `${ext.url}/?run=${encodeURIComponent(runId)}` : ext.url
      if (openBrowser) openInOsBrowser(runUrl)
      return { ok: true, url: ext.url, run_url: runUrl }
    }
    if (!webStartPromise) {
      webStartPromise = startEmbeddedWebServer(options.webPort ?? DEFAULT_WEB_PORT, pkgVersion)
        .then((srv) => {
          embeddedWeb = srv
          return srv
        })
        .finally(() => {
          webStartPromise = null
        })
    }
    try {
      const srv = await webStartPromise
      const runUrl = runId ? `${srv.url}/?run=${encodeURIComponent(runId)}` : srv.url
      if (openBrowser) openInOsBrowser(runUrl)
      return { ok: true, url: srv.url, run_url: runUrl }
    } catch (err) {
      return { ok: false, error: `启动本地 Web 看板失败：${err.message}` }
    }
  }

  async function currentWebUrl() {
    if (embeddedWeb) return embeddedWeb.url
    const ext = await getExternalWebServerStatus()
    return ext.running ? ext.url : ''
  }

  async function callTool(name, args = {}) {
    if (name === 'monitor_agent_cast') {
      const runs = listRuns(50)
      const members = readConfigMembers()
      const targetId = args.run_id || (runs[0] ? runs[0].run_id : '')
      const selected = targetId ? readRun(targetId, 0, 250, true) : null
      let webRes = { ok: false, url: '', run_url: '' }
      if (options.enableWeb !== false) {
        webRes = await ensureWebDashboard(targetId, Boolean(args.open_web))
      } else {
        const u = await currentWebUrl()
        if (u) webRes = { ok: true, url: u, run_url: targetId ? `${u}/?run=${encodeURIComponent(targetId)}` : u }
      }
      const activeCount = runs.filter((r) => r.active).length
      const pendingHint =
        args.member || args.scene || args.folder
          ? { member: args.member || '', scene: args.scene || '', folder: args.folder || '', at: Date.now() / 1000 }
          : null
      const summaryLines = [
        `Agent Cast 实时监控面板已打开（当前 ${activeCount} 个运行中，共 ${runs.length} 条记录）。`,
      ]
      if (selected && selected.meta) {
        summaryLines.push(
          `当前焦点：${selected.meta.short || selected.meta.member} · ${selected.meta.scene_name || selected.meta.scene} [${selected.meta.status}] — ${selected.meta.phase || ''}`,
        )
      }
      if (webRes.ok && webRes.url) {
        summaryLines.push(`本地网页看板（常驻）：${webRes.run_url || webRes.url}`)
      }
      return {
        content: [{ type: 'text', text: summaryLines.join('\n') }],
        structuredContent: {
          ok: true,
          runs,
          selected,
          members,
          pending_hint: pendingHint,
          web_url: webRes.ok ? webRes.run_url || webRes.url : '',
          server_ts: Date.now() / 1000,
        },
      }
    }

    if (name === 'cast_app_poll') {
      const runs = listRuns(args.limit || 50)
      const targetId = args.run_id || (runs[0] ? runs[0].run_id : '')
      const selected = targetId
        ? readRun(targetId, Number(args.after_seq || 0), 300, Boolean(args.include_answer))
        : null
      return {
        content: [{ type: 'text', text: `Polled ${runs.length} runs` }],
        structuredContent: {
          ok: true,
          runs,
          selected,
          members: readConfigMembers(),
          web_url: await currentWebUrl(),
          server_ts: Date.now() / 1000,
        },
      }
    }

    if (name === 'cast_app_get_log') {
      const res = readRawLog(args.run_id)
      return {
        content: [{ type: 'text', text: res.ok ? `Loaded log (${res.size} bytes)` : res.error }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_cancel_run') {
      const res = requestCancel(args.run_id)
      return {
        content: [{ type: 'text', text: res.ok ? `Cancel signal sent to ${args.run_id}` : res.error }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_delete_run') {
      const res = deleteRun(args.run_id)
      return {
        content: [{ type: 'text', text: res.ok ? `Deleted ${args.run_id}` : res.error }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_clear_finished') {
      const res = clearFinishedRuns()
      return {
        content: [{ type: 'text', text: `Cleared ${res.removed} runs` }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_open_web_ui') {
      const res = await ensureWebDashboard(args.run_id || '', Boolean(args.open_browser))
      return {
        content: [{ type: 'text', text: res.ok ? `Web UI ready at ${res.run_url}` : res.error }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_get_config') {
      const res = readFullConfig()
      return {
        content: [{ type: 'text', text: `Loaded ${res.members.length} members` }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_probe_models') {
      const res = await probeMemberModels(String(args.member || ''))
      return {
        content: [{ type: 'text', text: res.ok ? `Probed ${(res.models || []).length} models` : res.error }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_set_model') {
      const res = updateMemberModelConfig(
        String(args.member || ''),
        String(args.scene || 'global'),
        'model' in args ? args.model : undefined,
        'effort' in args ? args.effort : undefined,
      )
      return {
        content: [{ type: 'text', text: res.ok ? `Updated ${args.member}` : res.error }],
        structuredContent: res,
      }
    }

    if (name === 'cast_app_set_limits') {
      const res = saveLimitsConfig(args)
      return {
        content: [{ type: 'text', text: res.ok ? 'Updated limits' : res.error }],
        structuredContent: res,
      }
    }

    throw Object.assign(new Error(`Unknown tool: ${name}`), { code: -32602 })
  }

  async function handleMessage(msg) {
    if (!msg || typeof msg !== 'object') return null
    const { id, method, params } = msg
    const isNotification = id === undefined || id === null
    const ok = (result) => (isNotification ? null : { jsonrpc: '2.0', id, result })
    const err = (code, message) => (isNotification ? null : { jsonrpc: '2.0', id, error: { code, message } })

    try {
      if (method === 'initialize') {
        const reqVer = params?.protocolVersion
        const protocolVersion = SUPPORTED_VERSIONS.includes(reqVer) ? reqVer : SUPPORTED_VERSIONS[0]
        return ok({
          protocolVersion,
          capabilities: { tools: {}, resources: {} },
          serverInfo: { name: 'agent-cast-monitor', version: pkgVersion },
        })
      }
      if (method === 'notifications/initialized' || method === 'notifications/cancelled') {
        return null
      }
      if (method === 'ping') {
        return ok({})
      }
      if (method === 'tools/list') {
        return ok({ tools: TOOL_DEFINITIONS })
      }
      if (method === 'tools/call') {
        try {
          const result = await callTool(params?.name, params?.arguments || {})
          return ok(result)
        } catch (e) {
          if (e.code && typeof e.code === 'number') return err(e.code, e.message)
          return ok({
            isError: true,
            content: [{ type: 'text', text: e.message || String(e) }],
            structuredContent: { ok: false, error: e.message || String(e) },
          })
        }
      }
      if (method === 'resources/list') {
        return ok({
          resources: [
            {
              uri: APP_URI,
              name: 'Agent Cast Live Monitor',
              description: 'Real-time monitor for agent-cast external agent runs in the Antigravity side pane.',
              mimeType: 'text/html;profile=mcp-app',
              _meta: resourceMeta(),
            },
          ],
        })
      }
      if (method === 'resources/read') {
        if (params?.uri !== APP_URI) return err(-32002, `Resource not found: ${params?.uri}`)
        return ok({
          contents: [
            {
              uri: APP_URI,
              mimeType: 'text/html;profile=mcp-app',
              text: readAppHtml(options.htmlPath),
              _meta: resourceMeta(),
            },
          ],
        })
      }
      return err(-32601, `Method not found: ${method}`)
    } catch (e) {
      return err(-32603, e.message || String(e))
    }
  }

  return {
    handleMessage,
    ensureWebDashboard,
    close: async () => {
      if (embeddedWeb) {
        await embeddedWeb.close()
        embeddedWeb = null
      }
    },
  }
}

async function main() {
  const runtime = createMcpRuntime({ enableWeb: true })
  // Proactively boot the persistent 127.0.0.1:18429 dashboard so it stays online while Antigravity runs.
  runtime.ensureWebDashboard('', false).catch(() => {})

  const rl = createInterface({ input: process.stdin, crlfDelay: Infinity })
  const send = (obj) => {
    if (obj) process.stdout.write(JSON.stringify(obj) + '\n')
  }
  rl.on('line', async (line) => {
    const trimmed = line.trim()
    if (!trimmed) return
    let msg
    try {
      msg = JSON.parse(trimmed)
    } catch {
      send({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } })
      return
    }
    const resp = await runtime.handleMessage(msg)
    send(resp)
  })
  const shutdown = async () => {
    await runtime.close().catch(() => {})
    process.exit(0)
  }
  rl.on('close', shutdown)
  process.on('SIGINT', shutdown)
  process.on('SIGTERM', shutdown)
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  main().catch((e) => {
    process.stderr.write(`[agent-cast-monitor] fatal: ${e.stack || e.message}\n`)
    process.exit(1)
  })
}
