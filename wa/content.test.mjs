// node --test wa/  — проверка фильтра чатов и разбора сообщений
import test from 'node:test'
import assert from 'node:assert/strict'
import { normalizeMessageContent } from 'baileys'
import { describe, extFor, isPersonal } from './content.mjs'

test('только личные чаты', () => {
  assert.ok(isPersonal('79990000000@s.whatsapp.net'))
  assert.ok(isPersonal('123456789012345@lid'))
  for (const j of ['120363000000000000@g.us', 'status@broadcast', '1234567890@broadcast',
    '120363000000000000@newsletter', '13135550002@bot', '', undefined]) {
    assert.ok(!isPersonal(j), j)
  }
})

const d = m => describe(normalizeMessageContent(m))

test('текст', () => {
  assert.deepEqual(d({ conversation: 'привет' }), { text: 'привет' })
  assert.equal(d({ extendedTextMessage: { text: 'ссылка https://x.y' } }).text, 'ссылка https://x.y')
})

test('медиа', () => {
  assert.deepEqual(d({ imageMessage: { caption: 'вот' } }), { text: 'вот', kind: 'photo', download: true })
  assert.equal(d({ audioMessage: { ptt: true } }).kind, 'voice')
  assert.equal(d({ audioMessage: { ptt: true } }).download, true)
  const music = d({ audioMessage: { ptt: false } })
  assert.equal(music.kind, 'audio'); assert.ok(!music.download)
  assert.equal(d({ videoMessage: {} }).kind, 'video')
  assert.ok(!d({ videoMessage: { gifPlayback: true } }).download)
  assert.equal(d({ ptvMessage: {} }).kind, 'video_note')
  assert.equal(d({ documentMessage: { mimetype: 'image/png', fileName: 'a.png' } }).kind, 'image')
  const doc = d({ documentMessage: { mimetype: 'application/pdf', fileName: 'счёт.pdf', fileLength: 20480 } })
  assert.equal(doc.desc, '[файл: счёт.pdf, 20 КБ]')
  assert.equal(d({ documentWithCaptionMessage: { message: { documentMessage: { mimetype: 'application/pdf', fileName: 'x.pdf', caption: 'держи' } } } }).text, 'держи')
  assert.equal(d({ stickerMessage: {} }).desc, '[стикер]')
  assert.equal(d({ ephemeralMessage: { message: { conversation: 'исчезающее' } } }).text, 'исчезающее')
  assert.equal(d({ viewOnceMessageV2: { message: { imageMessage: {} } } }).kind, 'photo')
})

test('служебное отбрасывается', () => {
  assert.equal(d({ reactionMessage: { text: '👍' } }), null)
  assert.equal(d({ protocolMessage: { type: 0 } }), null)
  assert.equal(d({}), null)
})

test('расширения файлов', () => {
  assert.equal(extFor('document', { documentMessage: { fileName: 'отчёт.xlsx' } }), '.xlsx')
  assert.equal(extFor('image', { documentMessage: { mimetype: 'image/jpeg' } }), '.jpg')
  assert.equal(extFor('voice', { audioMessage: {} }), '.ogg')
})
