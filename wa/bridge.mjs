// Мост WhatsApp (Baileys) для inbox.wa_collector. ТОЛЬКО ЧТЕНИЕ.
//
// Ничего не отправляет: ни сообщений, ни «прочитано», ни «печатает», статус «в сети»
// не включает (markOnlineOnConnect: false). В коде нет вызовов sendMessage,
// readMessages, sendPresenceUpdate и запросов повторной загрузки медиа у телефона.
//
// Режимы:
//   node wa/bridge.mjs --login              вход по QR-коду (интерактивно, в терминале)
//   node wa/bridge.mjs --since <unix_ts>    работа под inbox.wa_collector
//
// Протокол с Python: stdout — только JSON-строки, по одной на событие:
//   {"type":"ready","me":...}
//   {"type":"message", id, jid, sender, ts, text, media_kind, media_desc, download}
//   {"type":"media", id, path | error}        — после скачивания (если download=true)
//   {"type":"outgoing", jid, ts, text}       — то, что Глеб написал с телефона (для контекста)
//   {"type":"stopped", reason, code, fatal}  — соединение закрыто окончательно
// Логи Baileys идут в stderr.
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
// Сетевые обрывы: ограниченное число повторов, потом остановка (никаких бесконечных переподключений)
const MAX_NET_RETRIES = Number(env('WA_MAX_RECONNECTS', '6'))

const args = process.argv.slice(2)
const LOGIN = args.includes('--login')
const sinceIdx = args.indexOf('--since')
const SINCE = sinceIdx >= 0 ? Number(args[sinceIdx + 1]) : Math.floor(Date.now() / 1000)

const logger = pino({ level: env('WA_LOG_LEVEL', 'warn') }, pino.destination(2))
const out = obj => process.stdout.write(JSON.stringify(obj) + '\n')
const info = msg => process.stderr.write(`[wa] ${msg}\n`)

// ---------- один процесс на сессию ----------
// Два подключения с одними ключами WhatsApp считает подменой (440) — не допускаем.
function takePidLock () {
  fs.mkdirSync(DATA_DIR, { recursive: true })
  try {
    const pid = Number(fs.readFileSync(PID_FILE, 'utf8'))
    if (pid && pid !== process.pid) {
      try { process.kill(pid, 0); return pid } catch { /* процесса нет */ }
    }
  } catch { /* файла нет */ }
  fs.writeFileSync(PID_FILE, String(process.pid))
  const release = () => { try { if (Number(fs.readFileSync(PID_FILE, 'utf8')) === process.pid) fs.unlinkSync(PID_FILE) } catch {} }
  process.on('exit', release)
  return 0
}

// ---------- контакты (имена из адресной книги телефона) ----------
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
  if (size > MAX_DOWNLOAD) return out({ type: 'media', id, error: `не скачан, ${Math.round(size / 1048576)} МБ` })
  const day = new Date(ts * 1000).toLocaleDateString('sv-SE') // YYYY-MM-DD, локальная дата
  const dir = path.join(MEDIA_DIR, day)
  fs.mkdirSync(dir, { recursive: true })
  const safe = id.replace(/[^A-Za-z0-9_-]/g, '_')
  const file = path.join(dir, `wa_${safe}${extFor(kind, content)}`)
  try {
    // без reuploadRequest: не просим телефон перезалить медиа (это был бы исходящий запрос)
    const buf = await downloadMediaMessage(m, 'buffer', {}, { logger })
    fs.writeFileSync(file, buf)
    out({ type: 'media', id, path: path.relative(ROOT, file) })
  } catch (e) {
    out({ type: 'media', id, error: `не удалось скачать: ${String(e?.message || e).slice(0, 150)}` })
  }
}

function onMessage (m, myIds) {
  const rawJid = m.key?.remoteJid
  if (!isPersonal(rawJid)) return // группы, каналы, статусы, рассылки, боты
  const jid = jidNormalizedUser(rawJid)
  const ts = Number(m.messageTimestamp || 0) || Math.floor(Date.now() / 1000)
  if (ts < SINCE) return // старое (история/догонялка) — не трогаем
  const content = normalizeMessageContent(m.message)
  if (!content) return // не расшифровалось или служебное
  const d = describe(content)
  if (!d) return
  if (m.key.fromMe) {
    if (myIds.has(jid)) return // «заметки себе»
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

// ---------- соединение ----------
const FATAL = {
  [DisconnectReason.loggedOut]: 'устройство отвязано (вышли из WhatsApp на этом устройстве или удалили его в «Связанных устройствах»)',
  [DisconnectReason.forbidden]: 'WhatsApp запретил доступ (403) — возможна блокировка или ограничение',
  [DisconnectReason.connectionReplaced]: 'сессию перехватило другое подключение с теми же ключами (440)',
  [DisconnectReason.multideviceMismatch]: 'несовпадение мультиустройства (411)',
  [DisconnectReason.badSession]: 'повреждена сессия (500)',
}

async function main () {
  const other = takePidLock()
  if (other) {
    info(`уже запущен другой процесс моста (pid ${other}). Остановите службу: systemctl --user stop inbox-whatsapp`)
    out({ type: 'stopped', reason: 'already_running', code: 0, fatal: true, text: `уже запущен pid ${other}` })
    process.exit(3)
  }
  fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 })
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR)
  const registered = !!state.creds.registered || !!state.creds.me?.id
  if (!LOGIN && !registered) {
    out({ type: 'stopped', reason: 'not_logged_in', code: 0, fatal: true, text: 'WhatsApp не подключён: нужен вход по QR' })
    process.exit(2)
  }

  let stopping = false
  const sock = makeWASocket({
    auth: state,
    logger,
    browser: Browsers.ubuntu('Chrome'),
    markOnlineOnConnect: false, // не светимся «в сети», уведомления остаются на телефоне
    syncFullHistory: false,
    // shouldSyncHistoryMessage по умолчанию: начальная синхронизация (нужна для соответствия
    // LID ↔ номер, без неё сессия нестабильна), без полной истории. Старые сообщения
    // из неё не обрабатываются: messaging-history.set берём только ради имён контактов.
    fireInitQueries: true,
    generateHighQualityLinkPreview: false,
    autoConnect: false,
    reconnect: ({ statusCode, initiatedBy, attempt, isLoggedIn }) => {
      if (stopping || initiatedBy === 'local') return false
      if (statusCode === DisconnectReason.restartRequired) return 0 // штатно сразу после сканирования QR
      let why = null
      if (FATAL[statusCode]) why = ['fatal', FATAL[statusCode]]
      else if (!isLoggedIn) why = [LOGIN ? 'login_failed' : 'qr_requested', 'устройство не привязано (QR не отсканирован или сессия недействительна)']
      else if (attempt > MAX_NET_RETRIES) why = ['network', `связь потеряна, ${MAX_NET_RETRIES} попыток переподключения не помогли`]
      if (why) {
        setImmediate(() => stop(why[0], statusCode, why[1], LOGIN ? 1 : 2))
        return false
      }
      const delay = Math.min(300000, 5000 * 2 ** (attempt - 1)) + Math.floor(Math.random() * 1000)
      info(`соединение прервано (${statusCode ?? 'сеть'}), попытка ${attempt}/${MAX_NET_RETRIES} через ${Math.round(delay / 1000)} с`)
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
      if (!LOGIN) return stop('qr_requested', 0, 'WhatsApp просит новый вход по QR — сессия больше не действует', 2)
      process.stderr.write('\nСканируйте QR: WhatsApp на телефоне → Настройки → Связанные устройства → Привязка устройства\n\n')
      process.stderr.write(await QRCode.toString(u.qr, { type: 'terminal', small: true }))
    }
    if (u.connection === 'open') {
      const me = sock.user || {}
      myIds = new Set([me.id, me.lid].filter(Boolean).map(jidNormalizedUser))
      info(`подключено как ${phoneOf(jidNormalizedUser(me.id || '')) || me.id}`)
      if (LOGIN) {
        info('Вход выполнен. Жду 20 с, пока пройдёт начальная синхронизация...')
        await saveCreds()
        stopping = true
        // закрываем сокет без logout: устройство остаётся привязанным
        setTimeout(() => sock.destroy().finally(() => {
          info('Готово, сессия сохранена. Запускайте: systemctl --user start inbox-whatsapp')
          process.exit(0)
        }), 20000)
        return
      }
      out({ type: 'ready', me: phoneOf(jidNormalizedUser(me.id || '')) || me.id || '', name: me.name || '' })
    }
    if (u.connection === 'close' && !stopping) {
      const err = u.lastDisconnect?.error
      info(`соединение закрыто: ${err?.output?.statusCode ?? ''} ${String(err?.message || '').slice(0, 150)}`)
    }
  })

  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (LOGIN) return
    if (type !== 'notify' && type !== 'append') return
    for (const m of messages) {
      try { onMessage(m, myIds) } catch (e) { info(`ошибка разбора сообщения: ${e?.message || e}`) }
    }
  })

  for (const sig of ['SIGTERM', 'SIGINT']) {
    process.on(sig, () => {
      stopping = true
      sock.destroy().catch(() => {}).finally(() => process.exit(0))
    })
  }
  // Python закрыл stdin — значит, родитель умер; выходим, чтобы не висеть сиротой
  if (!LOGIN) process.stdin.on('end', () => { stopping = true; sock.destroy().finally(() => process.exit(0)) }).resume()

  try {
    await sock.connect()
  } catch (e) {
    // политика отказалась переподключаться — stop() уже вызван; это страховка
    const code = e?.output?.statusCode
    stop(FATAL[code] ? 'fatal' : 'network', code, FATAL[code] || `не удалось подключиться: ${String(e?.message || e).slice(0, 150)}`, LOGIN ? 1 : 2)
  }
}

main().catch(e => {
  info(`ошибка: ${e?.stack || e}`)
  out({ type: 'stopped', reason: 'crash', code: 0, fatal: true, text: String(e?.message || e).slice(0, 200) })
  process.exit(1)
})
