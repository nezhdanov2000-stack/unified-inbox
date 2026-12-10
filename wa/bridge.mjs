// WhatsApp bridge (Baileys) for inbox.wa_collector. READ-ONLY.
//
// Sends nothing: no messages, no "read", no "typing", never sets "online"
// (markOnlineOnConnect: false). The code has no calls to sendMessage,
// readMessages, sendPresenceUpdate and no media re-upload requests to the phone.
//
// Modes:
//   node wa/bridge.mjs --login              log in with a QR code (interactive, in the terminal)
//   node wa/bridge.mjs --since <unix_ts>    run under inbox.wa_collector
//
// Protocol with Python: stdout carries only JSON lines, one per event:
//   {"type":"ready","me":...}
//   {"type":"message", id, jid, sender, ts, text, media_kind, media_desc, download}
//   {"type":"media", id, path | error}        — after the download (if download=true)
//   {"type":"outgoing", jid, ts, text}       — what Gleb wrote from his phone (for context)
//   {"type":"stopped", reason, code, fatal}  — connection closed for good
// Baileys logs go to stderr.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import makeWASocket, {
  Browsers, DisconnectReason, downloadMediaMessage, isPnUser, jidDecode, jidNormalizedUser,
  normalizeMessageContent, useMultiFileAuthState,
} from 'baileys'
import pino from 'pino'
import QRCode from 'qrcode'
import { describe, extFor, isPersonal, mediaSize } from './content.mjs'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const env = (k, d) => (process.env[k] ?? d)
const abs = p => (path.isAbsolute(p) ? p : path.join(ROOT, p))
const AUTH_DIR = abs(env('WA_SESSION_DIR', 'secrets/whatsapp'))
const DATA_DIR = abs(env('DATA_DIR', 'data'))
const MEDIA_DIR = path.join(DATA_DIR, 'media')
const CONTACTS_FILE = path.join(DATA_DIR, 'wa_contacts.json')
const PID_FILE = path.join(DATA_DIR, 'wa_bridge.pid')
const MAX_DOWNLOAD = Number(env('MAX_DOWNLOAD_MB', '50')) * 1024 * 1024
// Network drops: a limited number of retries, then stop (no endless reconnects)
const MAX_NET_RETRIES = Number(env('WA_MAX_RECONNECTS', '6'))

const args = process.argv.slice(2)
const LOGIN = args.includes('--login')
const sinceIdx = args.indexOf('--since')
const SINCE = sinceIdx >= 0 ? Number(args[sinceIdx + 1]) : Math.floor(Date.now() / 1000)

const logger = pino({ level: env('WA_LOG_LEVEL', 'warn') }, pino.destination(2))
const out = obj => process.stdout.write(JSON.stringify(obj) + '\n')
const info = msg => process.stderr.write(`[wa] ${msg}\n`)

// ---------- one process per session ----------
// WhatsApp treats two connections with the same keys as a takeover (440) — do not allow it.
function takePidLock () {
  fs.mkdirSync(DATA_DIR, { recursive: true })
  try {
    const pid = Number(fs.readFileSync(PID_FILE, 'utf8'))
    if (pid && pid !== process.pid) {
      try { process.kill(pid, 0); return pid } catch { /* no such process */ }
    }
  } catch { /* no file */ }
  fs.writeFileSync(PID_FILE, String(process.pid))
  const release = () => { try { if (Number(fs.readFileSync(PID_FILE, 'utf8')) === process.pid) fs.unlinkSync(PID_FILE) } catch {} }
  process.on('exit', release)
  return 0
}

// ---------- contacts (names from the phone's address book) ----------
let contacts = {}
try { contacts = JSON.parse(fs.readFileSync(CONTACTS_FILE, 'utf8')) } catch {}
let contactsDirty = false
function rememberContacts (list) {
  for (const c of list) {
    if (!c?.id) continue
    const id = jidNormalizedUser(c.id)
    const cur = contacts[id] || {}
    const next = { ...cur }
    if (c.name) next.name = c.name
    if (c.notify) next.notify = c.notify
    if (c.verifiedName) next.verifiedName = c.verifiedName
    if (c.phoneNumber) next.pn = c.phoneNumber
    if (c.lid) next.lid = c.lid
    if (JSON.stringify(next) !== JSON.stringify(cur)) { contacts[id] = next; contactsDirty = true }
  }
}
setInterval(() => {
  if (!contactsDirty) return
  contactsDirty = false
  fs.writeFile(CONTACTS_FILE, JSON.stringify(contacts), { mode: 0o600 }, () => {})
}, 30000).unref()

function phoneOf (jid, alt) {
  for (const j of [jid, alt, contacts[jid]?.pn]) {
    if (j && isPnUser(j)) return '+' + jidDecode(j).user
  }
  return ''
}

function senderName (m, jid) {
  const alt = m.key.remoteJidAlt
  const c = contacts[jid] || (alt && contacts[jidNormalizedUser(alt)]) || {}
  const name = c.name || m.pushName || c.notify || c.verifiedName || ''
  const phone = phoneOf(jid, alt)
  if (name && phone) return `${name} (${phone})`
  return name || phone || jid
}

async function download (m, id, kind, content, ts) {
  const size = mediaSize(content)
  if (size > MAX_DOWNLOAD) return out({ type: 'media', id, error: `not downloaded, ${Math.round(size / 1048576)} MB` })
  const day = new Date(ts * 1000).toLocaleDateString('sv-SE') // YYYY-MM-DD, local date
  const dir = path.join(MEDIA_DIR, day)
  fs.mkdirSync(dir, { recursive: true })
  const safe = id.replace(/[^A-Za-z0-9_-]/g, '_')
  const file = path.join(dir, `wa_${safe}${extFor(kind, content)}`)
  try {
    // no reuploadRequest: do not ask the phone to re-upload media (that would be an outgoing request)
    const buf = await downloadMediaMessage(m, 'buffer', {}, { logger })
    fs.writeFileSync(file, buf)
    out({ type: 'media', id, path: path.relative(ROOT, file) })
  } catch (e) {
    out({ type: 'media', id, error: `download failed: ${String(e?.message || e).slice(0, 150)}` })
  }
}

function onMessage (m, myIds) {
  const rawJid = m.key?.remoteJid
  if (!isPersonal(rawJid)) return // groups, channels, statuses, broadcasts, bots
  const jid = jidNormalizedUser(rawJid)
  const ts = Number(m.messageTimestamp || 0) || Math.floor(Date.now() / 1000)
  if (ts < SINCE) return // old (history / catch-up) — leave it
  const content = normalizeMessageContent(m.message)
  if (!content) return // not decrypted or a service message
  const d = describe(content)
  if (!d) return
  if (m.key.fromMe) {
    if (myIds.has(jid)) return // "notes to self"
    return out({ type: 'outgoing', jid, ts, text: d.text || d.desc || `[${d.kind}]` })
  }
  if (myIds.has(jid)) return
  const id = `wa:${jid}:${m.key.id}`
  out({
    type: 'message', id, jid, sender: senderName(m, jid), ts, wa_id: m.key.id,
    text: d.text || '', media_kind: d.kind || null, media_desc: d.desc || null, download: !!d.download,
  })
  if (d.download) download(m, id, d.kind, content, ts)
}

// ---------- connection ----------
const FATAL = {
  [DisconnectReason.loggedOut]: 'device unlinked (logged out of WhatsApp on this device or removed it in "Linked devices")',
  [DisconnectReason.forbidden]: 'WhatsApp denied access (403) — possibly a ban or a restriction',
  [DisconnectReason.connectionReplaced]: 'the session was taken over by another connection with the same keys (440)',
  [DisconnectReason.multideviceMismatch]: 'multi-device mismatch (411)',
  [DisconnectReason.badSession]: 'session is corrupted (500)',
}

async function main () {
  const other = takePidLock()
  if (other) {
    info(`another bridge process is already running (pid ${other}). Stop the service: systemctl --user stop inbox-whatsapp`)
    out({ type: 'stopped', reason: 'already_running', code: 0, fatal: true, text: `already running, pid ${other}` })
    process.exit(3)
  }
  fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 })
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR)
  const registered = !!state.creds.registered || !!state.creds.me?.id
  if (!LOGIN && !registered) {
    out({ type: 'stopped', reason: 'not_logged_in', code: 0, fatal: true, text: 'WhatsApp is not connected: QR login needed' })
    process.exit(2)
  }

  let stopping = false
  const sock = makeWASocket({
    auth: state,
    logger,
    browser: Browsers.ubuntu('Chrome'),
    markOnlineOnConnect: false, // do not show as "online", notifications stay on the phone
    syncFullHistory: false,
    // shouldSyncHistoryMessage default: initial sync (needed for the LID <-> number
    // mapping, the session is unstable without it), no full history. Old messages
    // from it are not processed: messaging-history.set is used only for contact names.
    fireInitQueries: true,
    generateHighQualityLinkPreview: false,
    autoConnect: false,
    reconnect: ({ statusCode, initiatedBy, attempt, isLoggedIn }) => {
      if (stopping || initiatedBy === 'local') return false
      if (statusCode === DisconnectReason.restartRequired) return 0 // normal right after scanning the QR
      let why = null
      if (FATAL[statusCode]) why = ['fatal', FATAL[statusCode]]
      else if (!isLoggedIn) why = [LOGIN ? 'login_failed' : 'qr_requested', 'device not linked (QR not scanned or the session is invalid)']
      else if (attempt > MAX_NET_RETRIES) why = ['network', `connection lost, ${MAX_NET_RETRIES} reconnect attempts did not help`]
      if (why) {
        setImmediate(() => stop(why[0], statusCode, why[1], LOGIN ? 1 : 2))
        return false
      }
      const delay = Math.min(300000, 5000 * 2 ** (attempt - 1)) + Math.floor(Math.random() * 1000)
      info(`connection dropped (${statusCode ?? 'network'}), attempt ${attempt}/${MAX_NET_RETRIES} in ${Math.round(delay / 1000)} s`)
      return delay
    },
  })

  let myIds = new Set()
  const stop = (reason, code, text, exitCode) => {
    if (stopping) return
    stopping = true
    out({ type: 'stopped', reason, code: code ?? 0, fatal: true, text })
    sock.destroy().catch(() => {}).finally(() => setTimeout(() => process.exit(exitCode), 300))
  }

  sock.ev.on('creds.update', saveCreds)
  sock.ev.on('contacts.upsert', rememberContacts)
  sock.ev.on('contacts.update', rememberContacts)
  sock.ev.on('messaging-history.set', ({ contacts: list }) => rememberContacts(list || []))

  sock.ev.on('connection.update', async u => {
    if (u.qr) {
      if (!LOGIN) return stop('qr_requested', 0, 'WhatsApp asks for a new QR login — the session is no longer valid', 2)
      process.stderr.write('\nScan the QR: WhatsApp on the phone → Settings → Linked devices → Link a device\n\n')
      process.stderr.write(await QRCode.toString(u.qr, { type: 'terminal', small: true }))
    }
    if (u.connection === 'open') {
      const me = sock.user || {}
      myIds = new Set([me.id, me.lid].filter(Boolean).map(jidNormalizedUser))
      info(`connected as ${phoneOf(jidNormalizedUser(me.id || '')) || me.id}`)
      if (LOGIN) {
        info('Logged in. Waiting 20 s for the initial sync...')
        await saveCreds()
        stopping = true
        // close the socket without logout: the device stays linked
        setTimeout(() => sock.destroy().finally(() => {
          info('Done, the session is saved. Now run: systemctl --user start inbox-whatsapp')
          process.exit(0)
        }), 20000)
        return
      }
      out({ type: 'ready', me: phoneOf(jidNormalizedUser(me.id || '')) || me.id || '', name: me.name || '' })
    }
    if (u.connection === 'close' && !stopping) {
      const err = u.lastDisconnect?.error
      info(`connection closed: ${err?.output?.statusCode ?? ''} ${String(err?.message || '').slice(0, 150)}`)
    }
  })

  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (LOGIN) return
    if (type !== 'notify' && type !== 'append') return
    for (const m of messages) {
      try { onMessage(m, myIds) } catch (e) { info(`message parse error: ${e?.message || e}`) }
    }
  })

  for (const sig of ['SIGTERM', 'SIGINT']) {
    process.on(sig, () => {
      stopping = true
      sock.destroy().catch(() => {}).finally(() => process.exit(0))
    })
  }
  // Python closed stdin — the parent died; exit so we do not hang as an orphan
  if (!LOGIN) process.stdin.on('end', () => { stopping = true; sock.destroy().finally(() => process.exit(0)) }).resume()

  try {
    await sock.connect()
  } catch (e) {
    // the policy refused to reconnect — stop() was already called; this is a safety net
    const code = e?.output?.statusCode
    stop(FATAL[code] ? 'fatal' : 'network', code, FATAL[code] || `could not connect: ${String(e?.message || e).slice(0, 150)}`, LOGIN ? 1 : 2)
  }
}

main().catch(e => {
  info(`error: ${e?.stack || e}`)
  out({ type: 'stopped', reason: 'crash', code: 0, fatal: true, text: String(e?.message || e).slice(0, 200) })
  process.exit(1)
})
