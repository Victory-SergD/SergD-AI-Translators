'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const crypto = require('node:crypto');
const EventEmitter = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');

const { STATES, PairingController, maskJid } = require('./pairing');
const {
  parseAutoContacts,
  matchesAutoContact,
  isGroupJid,
  detectLanguage,
  resolveLangInput,
  isCommandText,
  sanitizeLogFragment,
  unwrapMessage,
  extractText,
  ChatStore,
  createMessageEngine,
  createControlServer,
  envReasoningEffort,
  chatCreateWithFallback,
} = require('./translator');

function makeFakeClock(startMs = 1_700_000_000_000) {
  let nowMs = startMs;
  let nextId = 1;
  const timers = new Map();
  return {
    now: () => nowMs,
    setTimer: (fn, ms) => {
      const id = nextId++;
      timers.set(id, { fn, due: nowMs + ms });
      return id;
    },
    clearTimer: (id) => { timers.delete(id); },
    advance(ms) {
      const target = nowMs + ms;
      while (true) {
        let earliest = null;
        for (const [id, t] of timers) {
          if (t.due <= target && (!earliest || t.due < earliest.t.due)) {
            earliest = { id, t };
          }
        }
        if (!earliest) break;
        nowMs = earliest.t.due;
        timers.delete(earliest.id);
        earliest.t.fn();
      }
      nowMs = target;
    },
    pendingCount: () => timers.size,
  };
}

function makeFakeSocket(user = null) {
  const ev = new EventEmitter();
  return {
    ev,
    user,
    ws: { closed: false, close() { this.closed = true; } },
    ended: false,
    loggedOut: false,
    sent: [],
    end() { this.ended = true; },
    async logout() { this.loggedOut = true; },
    async sendMessage(jid, content, opts) {
      const id = `BOT_${this.sent.length + 1}`;
      this.sent.push({ jid, content, opts, id });
      return { key: { id, remoteJid: jid, fromMe: true } };
    },
  };
}

test('cold start without creds stays in STANDBY_UNLINKED with 0 sockets', async () => {
  const clock = makeFakeClock();
  let socketCalls = 0;
  const pc = new PairingController({
    authDir: '/tmp/nonexistent-wa-auth',
    hasSession: () => false,
    clearAuth: () => {},
    archiveDeadAuth: () => {},
    renderQr: async () => 'data:image/png;base64,QQ==',
    createSocket: async () => { socketCalls++; return makeFakeSocket(); },
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });
  const st = await pc.boot();
  assert.equal(st.state, STATES.STANDBY_UNLINKED);
  assert.equal(socketCalls, 0);
  assert.equal(st.qrDataUrl, null);
  assert.equal(clock.pendingCount(), 0);
});

test('loggedOut (401) archives dead auth and enters quiet STANDBY_UNLINKED without crashing', async () => {
  const clock = makeFakeClock();
  let archived = 0;
  let lastCb = null;
  const sock = makeFakeSocket({ id: '79001112233:1@s.whatsapp.net', name: 'Test' });
  const pc = new PairingController({
    authDir: '/tmp/fake',
    hasSession: () => true,
    clearAuth: () => {},
    archiveDeadAuth: () => { archived++; },
    renderQr: async () => 'data:image/png;base64,QQ==',
    createSocket: async ({ onConnectionUpdate }) => { lastCb = onConnectionUpdate; return sock; },
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });
  await pc.boot();
  assert.equal(pc.state, STATES.RECONNECTING);
  await lastCb({ connection: 'close', lastDisconnect: { error: { output: { statusCode: 401 } } } });
  assert.equal(archived, 1);
  assert.equal(pc.state, STATES.STANDBY_UNLINKED);
  assert.equal(pc.lastReason, 'logged_out');
  assert.equal(sock.ended, true);
});

test('pairing QR runs 30s QR countdown, handles 515 handshake, and auto-stops after 3 minutes', async () => {
  const clock = makeFakeClock();
  const sockets = [];
  let clearCount = 0;
  const pc = new PairingController({
    authDir: '/tmp/fake',
    hasSession: () => false,
    clearAuth: () => { clearCount++; },
    archiveDeadAuth: () => {},
    renderQr: async (raw) => `data:image/png;base64,${Buffer.from(raw).toString('base64')}`,
    createSocket: async ({ onConnectionUpdate, allowQr }) => {
      const s = makeFakeSocket();
      s.allowQr = allowQr;
      s.emitUpdate = onConnectionUpdate;
      sockets.push(s);
      return s;
    },
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });

  await pc.startPairing();
  assert.equal(pc.state, STATES.PAIRING_QR);
  assert.equal(sockets.length, 1);

  await sockets[0].emitUpdate({ qr: 'qr-one' });
  let st = pc.getPublicStatus();
  assert.ok(st.qrDataUrl.startsWith('data:image/png;base64,'));
  assert.equal(st.remainingSessionSec, 180);
  assert.equal(st.remainingQrSec, 30);

  clock.advance(10_000);
  st = pc.getPublicStatus();
  assert.equal(st.remainingSessionSec, 170);
  assert.equal(st.remainingQrSec, 20);

  // Auto-shutdown after remaining 170 seconds (total 180s).
  clock.advance(170_000);
  st = pc.getPublicStatus();
  assert.equal(st.state, STATES.STANDBY_UNLINKED);
  assert.equal(st.lastReason, 'qr_timeout_3m');
  assert.equal(st.qrDataUrl, null);
  assert.equal(sockets[0].ended, true);
  assert.ok(clearCount >= 2);

  // Fresh pairing + 515 post-scan handshake -> CONNECTED.
  await pc.startPairing();
  const s1 = sockets[1];
  await s1.emitUpdate({ qr: 'qr-two' });
  await s1.emitUpdate({ connection: 'close', lastDisconnect: { error: { output: { statusCode: 515 } } } });
  clock.advance(1_500);
  await new Promise((r) => setImmediate(r));
  assert.equal(sockets.length, 3);
  assert.equal(sockets[2].allowQr, false);
  sockets[2].user = { id: '79009998877:2@s.whatsapp.net', name: 'Sergey' };
  await sockets[2].emitUpdate({ connection: 'open' });
  st = pc.getPublicStatus();
  assert.equal(st.state, STATES.CONNECTED);
  assert.equal(st.account.maskedPhone, '+••• ••77');
  assert.equal(st.qrDataUrl, null);
  assert.equal(maskJid('79009998877:2@s.whatsapp.net'), '+••• ••77');
});

test('generic auto-contact matcher, @lid linking, history guard, echo guard, ephemeral unwrap, and per-chat queue', async () => {
  const patterns = parseAutoContacts('Alex, Maria ');
  assert.equal(matchesAutoContact('Alex Work', patterns), true);
  assert.equal(matchesAutoContact('maria', patterns), true);
  assert.equal(matchesAutoContact('John', patterns), false);
  assert.equal(matchesAutoContact('Alex', []), false);

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-test-'));
  const store = new ChatStore(
    path.join(tmpDir, 'settings.json'),
    path.join(tmpDir, 'contacts.json'),
    () => {},
  );
  store.load();
  store.setOwnUser('79000000001@s.whatsapp.net', '999999@lid');

  // Contact synced with @lid + phone JID.
  store.rememberContact({
    id: '15551234567@s.whatsapp.net',
    lid: '123456789012@lid',
    name: 'Alex Work',
  });
  store.upsertSetting('15551234567@s.whatsapp.net', '', { enabled: true, targetLang: 'en', manualOff: false });
  const foundByLid = store.getSettings('123456789012@lid');
  assert.equal(foundByLid.settings.enabled, true);
  assert.equal(foundByLid.settings.targetLang, 'en');

  // Manual stop is respected.
  store.upsertSetting('123456789012@lid', '', { enabled: false, manualOff: true });
  assert.equal(store.rememberContact({ id: '15551234567@s.whatsapp.net', name: 'Alex Work' }), false);
  // Re-enable for engine tests.
  store.upsertSetting('15551234567@s.whatsapp.net', '', { enabled: true, targetLang: 'en', manualOff: false });

  // Ephemeral wrapper unwrap.
  const eph = { message: { ephemeralMessage: { message: { extendedTextMessage: { text: 'Hello there' } } } } };
  assert.ok(unwrapMessage(eph.message));
  assert.equal(extractText(eph), 'Hello there');

  const connectedSinceSec = 1_700_000_100;
  const translated = [];
  let inFlight = 0;
  let maxInFlight = 0;
  const engine = createMessageEngine({
    store,
    getConnectedSinceSec: () => connectedSinceSec,
    translateFn: async (text, src, tgt) => {
      inFlight++;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((r) => setTimeout(r, 15));
      inFlight--;
      translated.push({ text, src, tgt });
      return { text: `[${tgt}] ${text}`, detectedLang: src === 'auto' ? 'en' : src };
    },
    log: () => {},
  });

  const sock = makeFakeSocket({ id: '79000000001@s.whatsapp.net' });

  // Historical append message MUST be skipped.
  const pOld = engine.handleMessages(sock, [{
    key: { id: 'OLD_1', remoteJid: '123456789012@lid', fromMe: false },
    messageTimestamp: connectedSinceSec - 600,
    message: { conversation: 'Old history message' },
  }], 'append');
  await Promise.all(pOld);
  assert.equal(translated.length, 0);

  // Two fresh rapid messages via @lid (ephemeral + plain) MUST run sequentially (never drop 2nd!).
  const pNew = engine.handleMessages(sock, [
    {
      key: { id: 'NEW_1', remoteJid: '123456789012@lid', fromMe: false },
      messageTimestamp: connectedSinceSec + 5,
      message: { ephemeralMessage: { message: { conversation: 'First message' } } },
    },
    {
      key: { id: 'NEW_2', remoteJid: '123456789012@lid', fromMe: false },
      messageTimestamp: connectedSinceSec + 6,
      message: { conversation: 'Second message' },
    },
  ], 'notify');
  await Promise.all(pNew);
  assert.equal(translated.length, 2);
  assert.equal(maxInFlight, 1);

  // Bot's own message ID echo MUST be skipped.
  const botId = sock.sent[0].id;
  const pEcho = engine.handleMessages(sock, [{
    key: { id: botId, remoteJid: '123456789012@lid', fromMe: true },
    messageTimestamp: connectedSinceSec + 7,
    message: { conversation: 'Привет тест' },
  }], 'notify');
  await Promise.all(pEcho);
  assert.equal(translated.length, 2);

  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('loopback control server rejects non-loopback bind and missing X-WA-Action header', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-api-'));
  const store = new ChatStore(path.join(tmpDir, 's.json'), path.join(tmpDir, 'c.json'), () => {});
  store.load();
  const clock = makeFakeClock();
  const pc = new PairingController({
    authDir: tmpDir,
    hasSession: () => false,
    clearAuth: () => {},
    archiveDeadAuth: () => {},
    renderQr: async () => 'data:image/png;base64,QQ==',
    createSocket: async () => makeFakeSocket(),
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });

  assert.throws(() => createControlServer({ pairing: pc, store, bindHost: '0.0.0.0', port: 0 }));

  const srv = createControlServer({ pairing: pc, store, bindHost: '127.0.0.1', port: 0 });
  await new Promise((r) => srv.once('listening', r));
  const { port } = srv.address();

  const reqJson = (method, urlPath, headers = {}, body = '') => new Promise((resolve, reject) => {
    const r = http.request({ host: '127.0.0.1', port, method, path: urlPath, headers }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({ status: res.statusCode, text: Buffer.concat(chunks).toString('utf8') }));
    });
    r.on('error', reject);
    if (body) r.write(body);
    r.end();
  });

  const st = await reqJson('GET', '/api/status');
  assert.equal(st.status, 200);
  assert.equal(JSON.parse(st.text).state, STATES.STANDBY_UNLINKED);

  const denied = await reqJson('POST', '/api/pair/start', { 'Content-Type': 'application/json' }, '{}');
  assert.equal(denied.status, 403);

  const okStart = await reqJson('POST', '/api/pair/start', { 'Content-Type': 'application/json', 'X-WA-Action': '1' }, '{}');
  assert.equal(okStart.status, 200);
  assert.equal(JSON.parse(okStart.text).state, STATES.PAIRING_QR);

  const okStop = await reqJson('POST', '/api/pair/stop', { 'Content-Type': 'application/json', 'X-WA-Action': '1' }, '{}');
  assert.equal(okStop.status, 200);
  assert.equal(JSON.parse(okStop.text).state, STATES.STANDBY_UNLINKED);

  srv.close();
  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('ui.html invariants and optional Basic Auth + HttpOnly cookie on control server', async () => {
  const html = fs.readFileSync(path.join(__dirname, 'ui.html'), 'utf8');
  assert.ok(!/fonts\.googleapis\.com/i.test(html), 'no Google Fonts allowed');
  assert.ok(!/font-weight\s*:\s*700/i.test(html), 'font-weight 700 forbidden');
  assert.ok(!/prefers-color-scheme/i.test(html), 'light theme must be default');
  assert.ok(html.includes('wa-zephyr-theme'));
  assert.ok(html.includes('Показать QR-код'));
  assert.ok(html.includes('SERGD'));
  assert.ok(html.includes('data-theme="dark"'));

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-auth-'));
  const store = new ChatStore(path.join(tmpDir, 's.json'), path.join(tmpDir, 'c.json'), () => {});
  store.load();
  const clock = makeFakeClock();
  const pc = new PairingController({
    authDir: tmpDir,
    hasSession: () => false,
    clearAuth: () => {},
    archiveDeadAuth: () => {},
    renderQr: async () => 'data:image/png;base64,QQ==',
    createSocket: async () => makeFakeSocket(),
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });

  const srv = createControlServer({ pairing: pc, store, bindHost: '127.0.0.1', port: 0, uiUser: 'demo', uiPassword: 'secret-value' });
  await new Promise((r) => srv.once('listening', r));
  const { port } = srv.address();

  const reqRaw = (urlPath, headers = {}) => new Promise((resolve, reject) => {
    const r = http.request({ host: '127.0.0.1', port, method: 'GET', path: urlPath, headers }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, text: Buffer.concat(chunks).toString('utf8') }));
    });
    r.on('error', reject);
    r.end();
  });

  const unauth = await reqRaw('/api/status');
  assert.equal(unauth.status, 401);
  const health = await reqRaw('/health');
  assert.equal(health.status, 200);

  const basic = 'Basic ' + Buffer.from('demo:secret-value').toString('base64');
  const page = await reqRaw('/', { authorization: basic });
  assert.equal(page.status, 200);
  const cookie = (page.headers['set-cookie'] || [])[0] || '';
  assert.ok(cookie.includes('HttpOnly'));
  assert.ok(cookie.includes('SameSite=Strict'));

  const withCookie = await reqRaw('/api/status', { cookie: cookie.split(';')[0] });
  assert.equal(withCookie.status, 200);

  srv.close();
  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('transient code 500 (badSession) reconnects fast without archiving auth; 4 consecutive 500s unlink', async () => {
  const clock = makeFakeClock();
  let archived = 0;
  let socketCalls = 0;
  const callbacks = [];
  const sockets = [];
  const pc = new PairingController({
    authDir: '/tmp/fake',
    hasSession: () => true,
    clearAuth: () => {},
    archiveDeadAuth: () => { archived++; },
    renderQr: async () => 'data:image/png;base64,QQ==',
    createSocket: async ({ onConnectionUpdate }) => {
      socketCalls++;
      const s = makeFakeSocket({ id: '79001112233:1@s.whatsapp.net', name: 'Test' });
      sockets.push(s);
      callbacks.push(onConnectionUpdate);
      return s;
    },
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });

  await pc.boot();
  await callbacks[0]({ connection: 'open' });
  assert.equal(pc.state, STATES.CONNECTED);

  // Single transient 500 -> fast reconnect in 1.5s, auth NOT archived
  await callbacks[0]({ connection: 'close', lastDisconnect: { error: { output: { statusCode: 500 } } } });
  assert.equal(archived, 0);
  assert.equal(pc.state, STATES.RECONNECTING);
  clock.advance(1_500);
  await Promise.resolve();
  assert.equal(socketCalls, 2);

  // Reopen resets streak
  await callbacks[1]({ connection: 'open' });
  assert.equal(pc.state, STATES.CONNECTED);
  assert.equal(pc.badSessionStreak, 0);

  // 4 consecutive 500s without open -> archive auth & enter STANDBY_UNLINKED
  for (let i = 1; i <= 3; i++) {
    const idx = callbacks.length - 1;
    await callbacks[idx]({ connection: 'close', lastDisconnect: { error: { output: { statusCode: 500 } } } });
    assert.equal(archived, 0);
    assert.equal(pc.state, STATES.RECONNECTING);
    clock.advance(i === 1 ? 1_500 : 120_000);
    await new Promise((r) => setImmediate(r));
  }
  const lastIdx = callbacks.length - 1;
  await callbacks[lastIdx]({ connection: 'close', lastDisconnect: { error: { output: { statusCode: 500 } } } });
  assert.equal(archived, 1);
  assert.equal(pc.state, STATES.STANDBY_UNLINKED);
  assert.equal(pc.lastReason, 'bad_session');
});

test('importAuthLidMappings syncs Baileys v7 files, enables phone search beyond 200, and handles iOS nbsp #translate', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-v22-'));
  const authDir = path.join(tmpDir, '.baileys_auth');
  fs.mkdirSync(authDir, { recursive: true });
  // Target unnamed contact beyond index 200
  fs.writeFileSync(path.join(authDir, 'lid-mapping-628001234567.json'), JSON.stringify('99887766554433'));
  fs.writeFileSync(path.join(authDir, 'lid-mapping-99887766554433_reverse.json'), JSON.stringify('628001234567'));
  // Malformed device-suffix filename must be ignored safely
  fs.writeFileSync(path.join(authDir, 'lid-mapping-628001234567_1.json'), JSON.stringify('1111'));
  // 220 named contacts so target unnamed contact would drop past slice(0, 200)
  for (let i = 1; i <= 220; i++) {
    const ph = `7900000${String(i).padStart(4, '0')}`;
    const lid = `1000000${String(i).padStart(4, '0')}`;
    fs.writeFileSync(path.join(authDir, `lid-mapping-${ph}.json`), JSON.stringify(lid));
  }

  const store = new ChatStore(path.join(tmpDir, 's.json'), path.join(tmpDir, 'c.json'), () => {}, authDir);
  store.load();
  for (let i = 1; i <= 220; i++) {
    store.rememberContact({ id: `7900000${String(i).padStart(4, '0')}@s.whatsapp.net`, name: `Alpha ${String(i).padStart(3, '0')}` });
  }

  assert.equal(store.contacts.phoneToLid['628001234567'], '99887766554433');
  assert.equal(store.contacts.lidToPhone['99887766554433'], '628001234567');
  assert.equal(store.contacts.phoneToLid['6280012345671'], undefined);

  // Full list truncated to 200, yet server-side search finds unnamed contact by full/middle/0-prefixed/last-4 digits
  assert.equal(store.listChatsForUi('').chats.length, 200);
  for (const q of ['+62 800-123-4567', '1234', '08001234', '4567']) {
    const res = store.listChatsForUi(q);
    assert.equal(res.chats.length, 1, `expected 1 hit for query ${q}`);
    assert.equal(res.chats[0].maskedId, '+6280 ••• 4567');
  }

  // Changing targetLang or tts on a contact without prior settings MUST NOT auto-enable translation
  const disabledHit = store.listChatsForUi('0001').chats[0];
  assert.equal(disabledHit.enabled, false);
  const langOnly = store.toggleByKey(disabledHit.chatKey, { targetLang: 'id' });
  assert.equal(langOnly.settings.enabled, false);
  assert.equal(langOnly.settings.targetLang, 'id');
  const ttsOnly = store.toggleByKey(disabledHit.chatKey, { tts: true });
  assert.equal(ttsOnly.settings.enabled, false);
  assert.equal(ttsOnly.settings.tts, true);

  // addByPhone on an existing contact preserves label and tts when omitted
  store.addByPhone('+62 800-123-4567', 'KeepName', 'id');
  store.toggleByKey(store.listChatsForUi('4567').chats[0].chatKey, { tts: true });
  const reAdded = store.addByPhone('+62 800-123-4567', '', 'en');
  assert.equal(reAdded.settings.label, 'KeepName');
  assert.equal(reAdded.settings.tts, true);
  assert.equal(reAdded.settings.targetLang, 'en');

  // HTTP GET /api/status?q=4567 returns it
  const clock = makeFakeClock();
  const pc = new PairingController({
    authDir,
    hasSession: () => false,
    clearAuth: () => {},
    archiveDeadAuth: () => {},
    renderQr: async () => 'data:image/png;base64,QQ==',
    createSocket: async () => makeFakeSocket(),
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });
  const srv = createControlServer({ pairing: pc, store, bindHost: '127.0.0.1', port: 0 });
  await new Promise((r) => srv.once('listening', r));
  const { port } = srv.address();
  const resp = await new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port, path: '/api/status?q=4567' }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))));
    }).on('error', reject);
  });
  srv.close();
  assert.equal(resp.chats.length, 1);
  assert.equal(resp.totalMatched, 1);
  assert.equal(resp.chats[0].maskedId, '+6280 ••• 4567');

  // Enable by phone -> incoming @lid message with NO remoteJidAlt still resolves settings!
  store.addByPhone('+62 800-123-4567', '', 'en');
  const sock = makeFakeSocket();
  const translated = [];
  const engine = createMessageEngine({
    store,
    getConnectedSinceSec: () => 1_700_000_000,
    translateFn: async (txt, src, tgt) => {
      translated.push({ txt, src, tgt });
      return { text: 'Привет!', detectedLang: 'en' };
    },
    log: () => {},
  });
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'IN_LID_1', remoteJid: '99887766554433@lid', fromMe: false },
    messageTimestamp: 1_700_000_010,
    message: { conversation: 'Hello from abroad' },
  }], 'notify'));
  assert.equal(translated.length, 1);
  assert.equal(translated[0].tgt, 'ru');

  // iOS non-breaking space in "#translate\u00a0id" switches chat to Indonesian
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'CMD_NBSP_1', remoteJid: '99887766554433@lid', fromMe: true },
    messageTimestamp: 1_700_000_011,
    message: { conversation: '#translate\u00a0id' },
  }], 'notify'));
  assert.equal(store.getSettings('628001234567@s.whatsapp.net').settings.targetLang, 'id');

  // "#tr ru-en" sets targetLang to en
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'CMD_TR_2', remoteJid: '99887766554433@lid', fromMe: true },
    messageTimestamp: 1_700_000_012,
    message: { conversation: '#tr ru-en' },
  }], 'notify'));
  assert.equal(store.getSettings('628001234567@s.whatsapp.net').settings.targetLang, 'en');

  // Async getPNForLID lookup when @lid is missing from contacts cache
  const sockWithMapper = makeFakeSocket();
  sockWithMapper.signalRepository = {
    lidMapping: {
      getPNForLID: async (lid) => (lid === '55544433322211@lid' ? '628001234567@s.whatsapp.net' : null),
    },
  };
  await Promise.all(engine.handleMessages(sockWithMapper, [{
    key: { id: 'IN_LID_MAPPER_1', remoteJid: '55544433322211@lid', fromMe: false },
    messageTimestamp: 1_700_000_013,
    message: { conversation: 'Resolved live' },
  }], 'notify'));
  assert.equal(translated.length, 2);

  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('v2.3 tg-format: no duplicate echo on text, structured audio, preserves list period, plain TTS', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-v23-'));
  const store = new ChatStore(path.join(tmpDir, 's.json'), path.join(tmpDir, 'c.json'), () => {});
  store.load();
  store.upsertSetting('628001234567@s.whatsapp.net', '', { enabled: true, targetLang: 'en', tts: true, manualOff: false });

  const ttsInputs = [];
  const sock = makeFakeSocket();
  const engine = createMessageEngine({
    store,
    getConnectedSinceSec: () => 1_700_000_000,
    downloadFn: async () => Buffer.from('fake-ogg'),
    transcribeFn: async (fp) => (fp.includes('wa_my_audio')
      ? { text: 'Ну, короче, когда забрать машину и куда подъехать?', lang: 'ru' }
      : { text: 'Hello, when can you deliver the vehicle and where?', lang: 'en' }),
    generateAudioFn: async (txt) => {
      ttsInputs.push(txt);
      const p = path.join(tmpDir, 'tts.mp3');
      fs.writeFileSync(p, 'mp3');
      return p;
    },
    translateFn: async (txt, src, tgt) => {
      if (tgt === 'ru' && txt.includes('change car')) {
        return { text: 'Мы можем поменять машину *сегодня вечером*? 🚗', detectedLang: 'en' };
      }
      if (tgt === 'ru' && txt.includes('Уже еду')) {
        return { text: 'Уже еду', detectedLang: 'ru' };
      }
      if (tgt === 'ru') {
        return { text: '*Когда забрать машину?*\n\n1. Во сколько?\n2. Куда ехать.', detectedLang: 'en' };
      }
      return { text: '*When can I pick up the car?*\n\n1. What exact time?\n2. Where exactly.', detectedLang: 'ru' };
    },
    log: () => {},
  });

  // 1. Incoming text -> NO duplicate "📝 [EN]: ..." line, quoted reply with 🌐 [RU]
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'IN_TXT_1', remoteJid: '628001234567@s.whatsapp.net', fromMe: false },
    messageTimestamp: 1_700_000_010,
    message: { conversation: "It's ok we change car tonight?" },
  }], 'notify'));
  assert.equal(sock.sent[0].content.text, '🌐 [RU]: Мы можем поменять машину *сегодня вечером*? 🚗');
  assert.equal(sock.sent[0].opts.quoted.key.id, 'IN_TXT_1');
  // TTS receives plain stripped text without *bold* markers
  assert.equal(ttsInputs[0], 'Мы можем поменять машину сегодня вечером? 🚗');

  // 2. Incoming text detected as Russian -> skipped cleanly
  const beforeRu = sock.sent.length;
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'IN_TXT_RU', remoteJid: '628001234567@s.whatsapp.net', fromMe: false },
    messageTimestamp: 1_700_000_011,
    message: { conversation: 'Уже еду' },
  }], 'notify'));
  assert.equal(sock.sent.length, beforeRu);

  // 3. Incoming audio -> includes 📝 *[EN]:* transcript + 🌐 *[RU]:* structured translation
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'IN_AUD_1', remoteJid: '628001234567@s.whatsapp.net', fromMe: false },
    messageTimestamp: 1_700_000_012,
    message: { audioMessage: { mimetype: 'audio/ogg; codecs=opus', seconds: 16 } },
  }], 'notify'));
  const audReply = sock.sent.find((s) => s.opts?.quoted?.key?.id === 'IN_AUD_1').content.text;
  assert.ok(audReply.includes('📝 [EN]:'));
  assert.ok(audReply.includes('🌐 *[RU]:*\n*Когда забрать машину?*'));
  assert.ok(audReply.includes('1. Во сколько?'));

  // 4. Outgoing audio -> multi-line translation preserves final period on numbered list
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'OUT_AUD_1', remoteJid: '628001234567@s.whatsapp.net', fromMe: true },
    messageTimestamp: 1_700_000_013,
    message: { audioMessage: { mimetype: 'audio/ogg; codecs=opus', seconds: 16 } },
  }], 'notify'));
  const outAudReply = sock.sent.find((s) => s.content.text && s.content.text.includes('When can I pick up')).content.text;
  assert.equal(outAudReply, '🌐 *When can I pick up the car?*\n\n1. What exact time?\n2. Where exactly.');

  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('v2.4 Bug A1: Baileys v7 fromMe remoteJidAlt (own phone) never hijacks #translate or self-chat', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-v24-a1-'));
  const settingsFile = path.join(tmpDir, 'settings.json');
  const ownPhone = '79001112275';
  const ownLid = '666000111222333';
  const partnerLid = '888000999111222';
  const partnerPhone = '628123456789';

  // Pre-seed poisoned self entries AND poisoned contacts_cache links.
  const contactsFile = path.join(tmpDir, 'c.json');
  fs.writeFileSync(settingsFile, JSON.stringify({
    [`${ownPhone}@c.us`]: { enabled: true, targetLang: 'en', tts: false },
    [`${ownLid}@lid`]: { enabled: true, targetLang: 'en', tts: false },
    [`${partnerPhone}@s.whatsapp.net`]: { enabled: false, targetLang: 'id', tts: false, manualOff: true },
  }));
  const poisonedLid = '999000888777666';
  fs.writeFileSync(contactsFile, JSON.stringify({
    lidToPhone: { [poisonedLid]: ownPhone, [ownLid]: ownPhone },
    phoneToLid: { [ownPhone]: poisonedLid },
    names: {},
  }));

  const logs = [];
  const store = new ChatStore(settingsFile, contactsFile, (m) => logs.push(m));
  store.load();
  store.setOwnUser(`${ownPhone}:1@s.whatsapp.net`, `${ownLid}:1@lid`);

  // Poisoned self entries AND poisoned self-peer contacts links MUST be cleaned automatically.
  assert.equal(store.chatSettings[`${ownPhone}@c.us`], undefined);
  assert.equal(store.chatSettings[`${ownLid}@lid`], undefined);
  assert.equal(store.chatSettings[`${partnerPhone}@s.whatsapp.net`].targetLang, 'id');
  assert.equal(store.contacts.lidToPhone[poisonedLid], undefined);
  assert.equal(store.contacts.phoneToLid[ownPhone], undefined);
  assert.equal(store.contacts.lidToPhone[ownLid], ownPhone);
  assert.ok(logs.some((l) => l.includes('Очищено 2 ошибочных self-записей')));
  assert.ok(logs.some((l) => l.includes('отравленных self-связок')));

  // Re-linking a LID from oldPhone to newPhone MUST remove old reverse phoneToLids entry.
  store.linkPair('444000555666777@lid', '628111000222@s.whatsapp.net');
  store.linkPair('444000555666777@lid', '628999000333@s.whatsapp.net');
  assert.equal(store.contacts.lidToPhone['444000555666777'], '628999000333');
  assert.equal(store.contacts.phoneToLid['628111000222'], undefined);
  assert.equal(store.phoneToLids.get('628111000222'), undefined);

  // Explicit #translate in self-chat sets allowSelf without leaking to any peer chat.
  assert.equal(store.resolveAliases(`${ownPhone}@s.whatsapp.net`).aliases.some((j) => j.includes(poisonedLid)), false);

  // Unlinked partner @lid sends #translate en with Baileys v7 fromMe remoteJidAlt = OWN PHONE.
  const otherLid = '777000111222333';
  let pnLookupCalls = 0;
  const sock = makeFakeSocket({ id: `${ownPhone}:1@s.whatsapp.net`, lid: `${ownLid}:1@lid` });
  sock.signalRepository = {
    lidMapping: {
      getPNForLID: async (lid) => {
        pnLookupCalls++;
        return lid === `${otherLid}@lid` ? `${partnerPhone}@s.whatsapp.net` : null;
      },
    },
  };
  const translated = [];
  const engine = createMessageEngine({
    store,
    getConnectedSinceSec: () => 1_700_000_000,
    translateFn: async (txt, src, tgt) => {
      translated.push({ txt, src, tgt });
      return { text: `*Translated* (${tgt})`, detectedLang: 'en' };
    },
    log: (m) => logs.push(m),
  });

  await Promise.all(engine.handleMessages(sock, [{
    key: {
      id: 'CMD_OWN_ALT_1',
      remoteJid: `${otherLid}@lid`,
      remoteJidAlt: `${ownPhone}@s.whatsapp.net`,
      fromMe: true,
    },
    messageTimestamp: 1_700_000_010,
    message: { conversation: '#translate en' },
  }], 'notify'));

  // Own phone/lid MUST NOT be created in chatSettings; lookup MUST have run on fromMe; peer chat enabled!
  assert.equal(store.chatSettings[`${ownPhone}@s.whatsapp.net`], undefined);
  assert.equal(store.chatSettings[`${ownPhone}@c.us`], undefined);
  assert.equal(store.chatSettings[`${ownLid}@lid`], undefined);
  assert.ok(pnLookupCalls >= 1, 'getPNForLID must run on fromMe even when remoteJidAlt was own phone');
  assert.equal(store.getSettings(`${otherLid}@lid`).settings.enabled, true);

  // Unlinked brand-new @lid with NO phone mapping and remoteJidAlt=ownPhone MUST save partner @lid itself.
  await Promise.all(engine.handleMessages(sock, [{
    key: {
      id: 'CMD_OWN_ALT_2',
      remoteJid: `${partnerLid}@lid`,
      remoteJidAlt: `${ownPhone}@s.whatsapp.net`,
      fromMe: true,
    },
    messageTimestamp: 1_700_000_011,
    message: { conversation: '#translate th' },
  }], 'notify'));
  assert.equal(store.chatSettings[`${partnerLid}@lid`].enabled, true);
  assert.equal(store.chatSettings[`${partnerLid}@lid`].targetLang, 'th');
  assert.equal(store.chatSettings[`${ownPhone}@s.whatsapp.net`], undefined);

  // Incoming message from partnerLid (with NO remoteJidAlt) MUST now translate!
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'IN_AFTER_CMD', remoteJid: `${partnerLid}@lid`, fromMe: false },
    messageTimestamp: 1_700_000_012,
    message: { conversation: 'Hello!' },
  }], 'notify'));
  assert.equal(translated.length, 1);
  assert.equal(translated[0].tgt, 'ru');

  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('v2.4 Bugs A2-A5 & B: multi-LID, URL detectLanguage, @g.us groups, reconnect cutoff, CIPHERTEXT retry, fence prefix', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-v24-all-'));
  const authDir = path.join(tmpDir, '.baileys_auth');
  fs.mkdirSync(authDir, { recursive: true });
  // A2: 1 phone mapped to 2 distinct @lid files (reverse mappings)
  fs.writeFileSync(path.join(authDir, 'lid-mapping-11100000000001_reverse.json'), JSON.stringify('628555000111'));
  fs.writeFileSync(path.join(authDir, 'lid-mapping-22200000000002_reverse.json'), JSON.stringify('628555000111'));
  fs.writeFileSync(path.join(authDir, 'lid-mapping-628555000111.json'), JSON.stringify('11100000000001'));

  const store = new ChatStore(path.join(tmpDir, 's.json'), path.join(tmpDir, 'c.json'), () => {}, authDir);
  store.load();
  // Second importAuthLidMappings MUST produce 0 changes (no ping-pong!).
  assert.equal(store.importAuthLidMappings(authDir), 0);
  store.upsertSetting('628555000111@s.whatsapp.net', '', { enabled: true, targetLang: 'en', manualOff: false });
  assert.equal(store.getSettings('11100000000001@lid').settings.enabled, true);
  assert.equal(store.getSettings('22200000000002@lid').settings.enabled, true);

  // A3: detectLanguage strips URLs/code and skips letterless strings
  assert.equal(detectLanguage('Ок https://example.com/very/long/path/1234567890'), 'ru');
  assert.equal(detectLanguage('Посмотри Google Maps https://maps.google.com/?q=12345'), 'ru');
  assert.equal(detectLanguage('Hi ok thanks'), 'unknown');
  assert.equal(detectLanguage('https://example.com/foo'), 'none');
  assert.equal(detectLanguage('👍 12345'), 'none');
  assert.equal(isGroupJid('120363000111@g.us'), true);

  // A4: PairingController reconnect cutoff preserves messages during 50-min code 500 window
  const clock = makeFakeClock(1_700_000_000_000);
  const cbs = [];
  const pc = new PairingController({
    authDir,
    hasSession: () => true,
    clearAuth: () => {},
    archiveDeadAuth: () => {},
    renderQr: async () => '',
    createSocket: async ({ onConnectionUpdate }) => {
      cbs.push(onConnectionUpdate);
      return makeFakeSocket({ id: '79001112233:1@s.whatsapp.net' });
    },
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: () => {},
  });
  await pc.boot();
  await cbs[0]({ connection: 'open' });
  const tOpen1 = Math.floor(clock.now() / 1000);
  clock.advance(3000_000); // 50 minutes later
  const tClose = Math.floor(clock.now() / 1000);
  await cbs[0]({ connection: 'close', lastDisconnect: { error: { output: { statusCode: 500 } } } });
  clock.advance(4_000);
  await new Promise((r) => setImmediate(r));
  await cbs[1]({ connection: 'open' });
  assert.ok(pc.getMessageCutoffSec() <= tClose - 20);
  assert.ok(pc.getMessageCutoffSec() > tOpen1);

  // A3 group #translate + A5 CIPHERTEXT retry + getCachedMessage + B fence prefix
  const logs = [];
  const sock = makeFakeSocket();
  const translated = [];
  const engine = createMessageEngine({
    store,
    getCutoffSec: () => pc.getMessageCutoffSec(),
    downloadFn: async () => Buffer.from('ogg'),
    transcribeFn: async () => ({ text: 'адрес офиса', lang: 'ru' }),
    translateFn: async () => {
      translated.push(1);
      return { text: '```\nJl. Example 1\n```', detectedLang: 'ru' };
    },
    log: (m) => logs.push(m),
  });
  // Group command works
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'GRP_CMD', remoteJid: '120363000111@g.us', fromMe: true },
    messageTimestamp: tClose + 5,
    message: { conversation: '#translate id' },
  }], 'notify'));
  assert.equal(store.getSettings('120363000111@g.us').settings.enabled, true);
  assert.ok(store.listChatsForUi('Группа').chats.some((c) => c.maskedId === 'Группа ••0111'));

  // Message arriving in reconnect window as 'append' is NOT dropped
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'APP_RECON', remoteJid: '120363000111@g.us', fromMe: false },
    messageTimestamp: tClose + 2,
    message: { conversation: 'Hello group' },
  }], 'append'));
  assert.equal(translated.length, 1);

  // CIPHERTEXT stub logs warning and does NOT block retry with same ID
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'RETRY_1', remoteJid: '120363000111@g.us', fromMe: false },
    messageTimestamp: tClose + 6,
    messageStubType: 2,
  }], 'notify'));
  assert.ok(logs.some((l) => l.includes('CIPHERTEXT')));
  assert.equal(engine.processedMsgIds.has('RETRY_1'), false);
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'RETRY_1', remoteJid: '120363000111@g.us', fromMe: false },
    messageTimestamp: tClose + 6,
    message: { conversation: 'Decrypted retry' },
  }], 'notify'));
  assert.equal(translated.length, 2);
  assert.deepEqual(engine.getCachedMessage('RETRY_1'), { conversation: 'Decrypted retry' });

  // Bug B: outgoing audio starting with ``` puts newline after 🌐
  await Promise.all(engine.handleMessages(sock, [{
    key: { id: 'OUT_FENCE', remoteJid: '120363000111@g.us', fromMe: true },
    messageTimestamp: tClose + 7,
    message: { audioMessage: { mimetype: 'audio/ogg; codecs=opus', seconds: 5 } },
  }], 'notify'));
  assert.ok(sock.sent.some((s) => s.content.text === '🌐\n```\nJl. Example 1\n```'));

  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('v2.5 reasoning_effort + 503 backoff & fallback', async () => {
  const prev = process.env.TEST_WA_EFF;
  try {
    for (const val of ['none', 'minimal', 'low', 'medium', 'high', 'LOW']) {
      process.env.TEST_WA_EFF = val;
      assert.equal(envReasoningEffort('TEST_WA_EFF', 'основной'), val.toLowerCase());
    }
    process.env.TEST_WA_EFF = 'invalid_level';
    assert.equal(envReasoningEffort('TEST_WA_EFF', 'основной'), '');
  } finally {
    if (prev === undefined) delete process.env.TEST_WA_EFF;
    else process.env.TEST_WA_EFF = prev;
  }

  const calls = [];
  const sleeps = [];
  const script = [
    Object.assign(new Error('Service Unavailable'), { status: 503 }),
    Object.assign(new Error('Service Unavailable'), { status: 503 }),
    { choices: [{ message: { content: '{"translation":"ok"}' } }] },
  ];
  const fakeClient = {
    chat: {
      completions: {
        create: async (body) => {
          calls.push({ model: body.model, effort: body.reasoning_effort });
          const next = script.shift();
          if (next instanceof Error) throw next;
          return next;
        },
      },
    },
  };
  const out = await chatCreateWithFallback(
    { messages: [{ role: 'user', content: 'hi' }] },
    {
      client: fakeClient,
      primaryModel: 'gpt-6-luna',
      fallbackModel: 'gemini-3.8-flash',
      primaryEffort: 'low',
      fallbackEffort: 'minimal',
      sleepFn: async (ms) => { sleeps.push(ms); },
      rejectedSet: new Set(),
      streak: null,
    },
  );
  assert.equal(out.choices[0].message.content, '{"translation":"ok"}');
  assert.deepEqual(sleeps, [1500, 3000]);
  assert.deepEqual(calls, [
    { model: 'gpt-6-luna', effort: 'low' },
    { model: 'gpt-6-luna', effort: 'low' },
    { model: 'gemini-3.8-flash', effort: 'minimal' },
  ]);

  const calls2 = [];
  const rejected = new Set();
  let throw400 = true;
  const fakeClient2 = {
    chat: {
      completions: {
        create: async (body) => {
          calls2.push({ model: body.model, effort: body.reasoning_effort });
          if (throw400) {
            throw400 = false;
            throw Object.assign(new Error('Unsupported parameter: reasoning_effort'), { status: 400, param: 'reasoning_effort' });
          }
          return { choices: [{ message: { content: 'ok' } }] };
        },
      },
    },
  };
  await chatCreateWithFallback(
    { messages: [{ role: 'user', content: '1' }] },
    { client: fakeClient2, primaryModel: 'gpt-6-luna', fallbackModel: 'gemini-3.8-flash', primaryEffort: 'low', fallbackEffort: 'minimal', sleepFn: async () => {}, rejectedSet: rejected, streak: null },
  );
  await chatCreateWithFallback(
    { messages: [{ role: 'user', content: '2' }] },
    { client: fakeClient2, primaryModel: 'gpt-6-luna', fallbackModel: 'gemini-3.8-flash', primaryEffort: 'low', fallbackEffort: 'minimal', sleepFn: async () => {}, rejectedSet: rejected, streak: null },
  );
  assert.equal(rejected.has('gpt-6-luna'), true);
  assert.deepEqual(calls2, [
    { model: 'gpt-6-luna', effort: 'low' },
    { model: 'gpt-6-luna', effort: undefined },
    { model: 'gpt-6-luna', effort: undefined },
  ]);
});

test('v2.6 commands: *translate английский, *translate english, /tr индонезийский, *translate* th, unknown lang hint, and *bold* non-command safety', async () => {
  assert.equal(resolveLangInput('английский'), 'en');
  assert.equal(resolveLangInput('english'), 'en');
  assert.equal(resolveLangInput('индонезийский'), 'id');
  assert.equal(resolveLangInput('indonesian'), 'id');
  assert.equal(resolveLangInput('тайский'), 'th');
  assert.equal(resolveLangInput('китайский'), 'zh');
  assert.equal(resolveLangInput('русский-английский'), 'en');
  assert.equal(resolveLangInput('zh-tw'), 'zh');
  assert.equal(resolveLangInput('en-us'), 'en');
  assert.equal(resolveLangInput('---'), null);
  assert.equal(resolveLangInput('марсианский'), null);

  assert.equal(isCommandText('*Привет!* Как дела?'), false);
  assert.equal(isCommandText('*Важно:* встреча завтра в 10 утра'), false);
  assert.equal(isCommandText('*Stop* talking'), false);
  assert.equal(isCommandText('*Status* update'), false);
  assert.equal(isCommandText('*Перевод* отправил'), false);
  assert.equal(isCommandText('*Перевод*'), false);
  assert.equal(isCommandText('*translate* this sentence please'), false);
  assert.equal(isCommandText('*translate английский'), true);
  assert.equal(isCommandText('*translate* тайский'), true);
  assert.equal(isCommandText('*translate китайский*'), true);
  assert.equal(isCommandText('/tr indonesian'), true);
  assert.equal(isCommandText('*stop'), true);
  assert.equal(isCommandText('*status*'), true);
  assert.equal(isCommandText('#translate марсианский'), true);

  const sanitized = sanitizeLogFragment('TypeError 628123456789@s.whatsapp.net +62 812-3456-7890 ABCDEFGHIJKLMNOPQRSTUVWX1234\nFOO_ERROR');
  assert.ok(!sanitized.includes('628123456789'));
  assert.ok(!sanitized.includes('ABCDEFGHIJ'));
  assert.ok(!/error/i.test(sanitized));
  assert.ok(!sanitized.includes('\n'));
});
