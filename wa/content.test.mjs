// node --test wa/  — tests for the chat filter and message parsing
import test from 'node:test'
import assert from 'node:assert/strict'
import { normalizeMessageContent } from 'baileys'
import { describe, extFor, isPersonal } from './content.mjs'

test('personal chats only', () => {
  assert.ok(isPersonal('79990000000@s.whatsapp.net'))
  assert.ok(isPersonal('123456789012345@lid'))
  for (const j of ['120363000000000000@g.us', 'status@broadcast', '1234567890@broadcast',
    '120363000000000000@newsletter', '13135550002@bot', '', undefined]) {
    assert.ok(!isPersonal(j), j)
  }
})

const d = m => describe(normalizeMessageContent(m))

test('text', () => {
  assert.deepEqual(d({ conversation: 'hello' }), { text: 'hello' })
  assert.equal(d({ extendedTextMessage: { text: 'link https://x.y' } }).text, 'link https://x.y')
})

test('media', () => {
  assert.deepEqual(d({ imageMessage: { caption: 'here' } }), { text: 'here', kind: 'photo', download: true })
  assert.equal(d({ audioMessage: { ptt: true } }).kind, 'voice')
  assert.equal(d({ audioMessage: { ptt: true } }).download, true)
  const music = d({ audioMessage: { ptt: false } })
  assert.equal(music.kind, 'audio'); assert.ok(!music.download)
  assert.equal(d({ videoMessage: {} }).kind, 'video')
  assert.ok(!d({ videoMessage: { gifPlayback: true } }).download)
  assert.equal(d({ ptvMessage: {} }).kind, 'video_note')
  assert.equal(d({ documentMessage: { mimetype: 'image/png', fileName: 'a.png' } }).kind, 'image')
  const doc = d({ documentMessage: { mimetype: 'application/pdf', fileName: 'invoice.pdf', fileLength: 20480 } })
  assert.equal(doc.desc, '[file: invoice.pdf, 20 KB]')
  assert.equal(d({ documentWithCaptionMessage: { message: { documentMessage: { mimetype: 'application/pdf', fileName: 'x.pdf', caption: 'take it' } } } }).text, 'take it')
  assert.equal(d({ stickerMessage: {} }).desc, '[sticker]')
  assert.equal(d({ ephemeralMessage: { message: { conversation: 'disappearing' } } }).text, 'disappearing')
  assert.equal(d({ viewOnceMessageV2: { message: { imageMessage: {} } } }).kind, 'photo')
})

test('service messages are dropped', () => {
  assert.equal(d({ reactionMessage: { text: '👍' } }), null)
  assert.equal(d({ protocolMessage: { type: 0 } }), null)
  assert.equal(d({}), null)
})

test('file extensions', () => {
  assert.equal(extFor('document', { documentMessage: { fileName: 'report.xlsx' } }), '.xlsx')
  assert.equal(extFor('image', { documentMessage: { mimetype: 'image/jpeg' } }), '.jpg')
  assert.equal(extFor('voice', { audioMessage: {} }), '.ogg')
})
