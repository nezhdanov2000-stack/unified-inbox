// Parsing WhatsApp messages: what chat it is and what is inside. No side effects (tested separately).
import path from 'node:path'
import {
  getContentType, isJidBot, isJidBroadcast, isJidGroup, isJidMetaAI, isJidNewsletter, isLidUser, isPnUser,
} from 'baileys'

const KB = n => Math.round(Number(n || 0) / 1024)

// -> { text, kind, desc, download }
export function describe (content) {
  const type = getContentType(content)
  const c = type ? content[type] : null
  switch (type) {
    case 'conversation': return { text: content.conversation }
    case 'extendedTextMessage': return { text: c.text }
    case 'imageMessage': return { text: c.caption, kind: 'photo', download: true }
    case 'videoMessage':
      return { text: c.caption, kind: c.gifPlayback ? 'gif' : 'video', download: !c.gifPlayback, desc: c.gifPlayback ? '[GIF]' : null }
    case 'ptvMessage': return { kind: 'video_note', download: true }
    case 'audioMessage':
      if (c.ptt) return { kind: 'voice', download: true }
      return { kind: 'audio', desc: '[audio file]' } // music: name only, not downloaded
    case 'documentMessage': {
      const mime = c.mimetype || ''
      const name = c.fileName || c.title || mime
      if (mime.startsWith('image/') && mime !== 'image/gif') return { text: c.caption, kind: 'image', download: true }
      if (mime.startsWith('audio/')) return { text: c.caption, kind: 'audio', desc: `[music: ${name}]` }
      return { text: c.caption, kind: 'document', desc: `[file: ${name}, ${KB(c.fileLength)} KB]`, download: true }
    }
    case 'stickerMessage': return { kind: 'sticker', desc: '[sticker]' }
    case 'locationMessage': case 'liveLocationMessage':
      return { kind: 'location', desc: `[location${c.name ? ': ' + c.name : ''}${c.address ? ', ' + c.address : ''}]` }
    case 'contactMessage': return { kind: 'contact', desc: `[contact: ${c.displayName || ''}]` }
    case 'contactsArrayMessage': return { kind: 'contact', desc: `[contacts: ${(c.contacts || []).map(x => x.displayName).join(', ')}]` }
    case 'pollCreationMessage': case 'pollCreationMessageV2': case 'pollCreationMessageV3':
      return { kind: 'poll', desc: `[poll: ${c.name || ''}]` }
    case 'eventMessage': return { kind: 'event', desc: `[event: ${c.name || ''}${c.description ? ' — ' + c.description : ''}]` }
    // service messages and anything that is not a new message
    case undefined: case null:
    case 'protocolMessage': case 'reactionMessage': case 'senderKeyDistributionMessage':
    case 'pollUpdateMessage': case 'keepInChatMessage': case 'encReactionMessage':
    case 'messageContextInfo': case 'pinInChatMessage': case 'encEventResponseMessage':
      return null
    default: return { kind: 'other', desc: `[attachment: ${type.replace(/Message$/, '')}]` }
  }
}

export function mediaSize (content) {
  const type = getContentType(content)
  return Number(content?.[type]?.fileLength || 0)
}

export const EXT = { photo: '.jpg', image: '.jpg', voice: '.ogg', video: '.mp4', video_note: '.mp4' }
export function extFor (kind, content) {
  const type = getContentType(content)
  const c = content[type] || {}
  if (kind === 'document' && c.fileName && path.extname(c.fileName)) return path.extname(c.fileName).slice(0, 10)
  if (kind === 'image' && c.mimetype) return '.' + c.mimetype.split('/')[1].replace('jpeg', 'jpg').slice(0, 5)
  return EXT[kind] || '.bin'
}

// Personal chats only: no groups, statuses, broadcasts, channels, bots or Meta AI
export const isPersonal = jid => !!jid && (isPnUser(jid) || isLidUser(jid)) &&
  !isJidGroup(jid) && !isJidBroadcast(jid) && !isJidNewsletter(jid) && !isJidBot(jid) && !isJidMetaAI(jid)

