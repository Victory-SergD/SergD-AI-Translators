'use strict';

const fs = require('fs');
const path = require('path');

const STATES = Object.freeze({
  STANDBY_UNLINKED: 'STANDBY_UNLINKED',
  PAIRING_QR: 'PAIRING_QR',
  CONNECTED: 'CONNECTED',
  RECONNECTING: 'RECONNECTING',
});

// Явная таблица переходов (design-patterns/state: 4 статуса жизненного цикла сокета).
const TRANSITIONS = Object.freeze({
  [STATES.STANDBY_UNLINKED]: Object.freeze({
    START_PAIRING: STATES.PAIRING_QR,
    BOOT_RESUME: STATES.RECONNECTING,
    STOP: STATES.STANDBY_UNLINKED,
  }),
  [STATES.PAIRING_QR]: Object.freeze({
    START_PAIRING: STATES.PAIRING_QR,
    OPEN: STATES.CONNECTED,
    TIMEOUT: STATES.STANDBY_UNLINKED,
    STOP: STATES.STANDBY_UNLINKED,
    UNLINKED: STATES.STANDBY_UNLINKED,
  }),
  [STATES.CONNECTED]: Object.freeze({
    DISCONNECT: STATES.STANDBY_UNLINKED,
    UNLINKED: STATES.STANDBY_UNLINKED,
    LOST: STATES.RECONNECTING,
    OPEN: STATES.CONNECTED,
  }),
  [STATES.RECONNECTING]: Object.freeze({
    OPEN: STATES.CONNECTED,
    DISCONNECT: STATES.STANDBY_UNLINKED,
    UNLINKED: STATES.STANDBY_UNLINKED,
    LOST: STATES.RECONNECTING,
  }),
});

const PAIRING_WINDOW_MS = 180_000;
const QR_STEP_MS = 30_000;
const POST_SCAN_GRACE_MS = 20_000;
const FAST_RECONNECT_MS = 1_500;
const BACKOFF_MS = Object.freeze([30_000, 60_000, 120_000, 300_000, 900_000]);

function maskJid(jid) {
  if (!jid || typeof jid !== 'string') return '—';
  const digits = jid.replace(/@.*$/, '').replace(/:\d+$/, '').replace(/\D/g, '');
  if (digits.length < 4) return '+•••';
  return `+••• ••${digits.slice(-2)}`;
}

function hasValidSession(authDir) {
  const credsPath = path.join(authDir, 'creds.json');
  try {
    if (!fs.existsSync(credsPath)) return false;
    const raw = fs.readFileSync(credsPath, 'utf8');
    const creds = JSON.parse(raw);
    return Boolean(creds && (creds.me?.id || creds.registered === true));
  } catch (_) {
    return false;
  }
}

function defaultClearAuth(authDir) {
  if (fs.existsSync(authDir)) {
    fs.rmSync(authDir, { recursive: true, force: true });
  }
  fs.mkdirSync(authDir, { recursive: true, mode: 0o700 });
}

function defaultArchiveDeadAuth(authDir) {
  const backupDir = `${authDir}.last_dead`;
  try {
    if (fs.existsSync(authDir) && fs.readdirSync(authDir).length > 0) {
      fs.rmSync(backupDir, { recursive: true, force: true });
      fs.renameSync(authDir, backupDir);
      try { fs.chmodSync(backupDir, 0o700); } catch (_) {}
    }
  } catch (_) {
    // Fallback to clean deletion if rename fails across mounts.
    try { fs.rmSync(authDir, { recursive: true, force: true }); } catch (_) {}
  }
  fs.mkdirSync(authDir, { recursive: true, mode: 0o700 });
}

class PairingController {
  constructor(opts = {}) {
    this.authDir = opts.authDir;
    this.createSocket = opts.createSocket;
    this.renderQr = opts.renderQr;
    this.DisconnectReason = opts.DisconnectReason || {
      loggedOut: 401,
      forbidden: 403,
      timedOut: 408,
      connectionClosed: 428,
      connectionReplaced: 440,
      badSession: 500,
      restartRequired: 515,
      connectionLost: 408,
    };
    this.clearAuth = opts.clearAuth || (() => defaultClearAuth(this.authDir));
    this.archiveDeadAuth = opts.archiveDeadAuth || (() => defaultArchiveDeadAuth(this.authDir));
    this.hasSession = opts.hasSession || (() => hasValidSession(this.authDir));
    this.onConnected = opts.onConnected || (() => {});
    this.onUnlinked = opts.onUnlinked || (() => {});
    this.now = opts.now || (() => Date.now());
    this.setTimer = opts.setTimer || ((fn, ms) => {
      const t = setTimeout(fn, ms);
      if (t && typeof t.unref === 'function') t.unref();
      return t;
    });
    this.clearTimer = opts.clearTimer || ((t) => { if (t) clearTimeout(t); });
    this.log = opts.log || ((msg) => console.log(msg));
    this.pairingWindowMs = Number(opts.pairingWindowMs) || PAIRING_WINDOW_MS;
    this.qrStepMs = Number(opts.qrStepMs) || QR_STEP_MS;
    this.postScanGraceMs = Number(opts.postScanGraceMs) || POST_SCAN_GRACE_MS;
    this.fastReconnectMs = Number(opts.fastReconnectMs) || FAST_RECONNECT_MS;
    this.backoffMs = opts.backoffMs || BACKOFF_MS;
    this.logoutTimeoutMs = Number(opts.logoutTimeoutMs) || 3_000;
    this.badSessionMaxStreak = Number(opts.badSessionMaxStreak) || 4;

    this.state = STATES.STANDBY_UNLINKED;
    this.lastReason = null;
    this.sock = null;
    this.sockGeneration = 0;
    this.allowQr = false;
    this.postScanGrace = false;
    this.sessionTimer = null;
    this.reconnectTimer = null;
    this.reconnectAttempt = 0;
    this.badSessionStreak = 0;
    this.pairingStartedAt = null;
    this.pairingDeadlineAt = null;
    this.qrIssuedAt = null;
    this.qrExpiresAt = null;
    this.qrSeq = 0;
    this.qrDataUrl = null;
    this.firstConnectedSinceSec = null;
    this.connectedSinceSec = null;
    this.lastDisconnectedAtSec = null;
    this.account = null;
    this.shuttingDown = false;
  }

  _ts() {
    return new Date(this.now()).toISOString();
  }

  _transition(event) {
    const allowed = TRANSITIONS[this.state];
    const next = allowed ? allowed[event] : undefined;
    if (!next) {
      throw new RangeError(`Недопустимый переход: ${this.state} + ${event}`);
    }
    this.state = next;
    return next;
  }

  _clearTimers() {
    if (this.sessionTimer) {
      this.clearTimer(this.sessionTimer);
      this.sessionTimer = null;
    }
    if (this.reconnectTimer) {
      this.clearTimer(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  _destroySocket(sock) {
    if (!sock) return;
    try {
      if (sock.ev && typeof sock.ev.removeAllListeners === 'function') {
        sock.ev.removeAllListeners();
      }
    } catch (_) {}
    try {
      if (sock.ws && typeof sock.ws.close === 'function') {
        sock.ws.close();
      }
    } catch (_) {}
    try {
      if (typeof sock.end === 'function') {
        sock.end();
      }
    } catch (_) {}
  }

  _clearPairingFields() {
    this.allowQr = false;
    this.postScanGrace = false;
    this.pairingStartedAt = null;
    this.pairingDeadlineAt = null;
    this.qrIssuedAt = null;
    this.qrExpiresAt = null;
    this.qrDataUrl = null;
  }

  _scheduleSessionTimeout() {
    if (this.sessionTimer) {
      this.clearTimer(this.sessionTimer);
      this.sessionTimer = null;
    }
    const waitMs = Math.max(0, (this.pairingDeadlineAt || this.now()) - this.now());
    const gen = this.sockGeneration;
    this.sessionTimer = this.setTimer(() => {
      this.sessionTimer = null;
      if (gen !== this.sockGeneration || this.state !== STATES.PAIRING_QR) return;
      if (this.postScanGrace && this.now() < (this.pairingDeadlineAt || 0)) {
        this._scheduleSessionTimeout();
        return;
      }
      this.log(`${this._ts()} INFO [pairing] Окно QR (3 мин) истекло — возврат в ожидание`);
      this.stopPairing('qr_timeout_3m');
    }, waitMs);
  }

  async _openSocket(gen, { allowQr }) {
    if (this.shuttingDown || gen !== this.sockGeneration) return;
    this.allowQr = Boolean(allowQr);
    let sock;
    try {
      sock = await this.createSocket({
        gen,
        qrTimeout: this.qrStepMs,
        allowQr: this.allowQr,
        onConnectionUpdate: (update) => this._handleConnectionUpdate(gen, sock, update),
      });
    } catch (err) {
      if (gen !== this.sockGeneration || this.shuttingDown) return;
      this.log(`${this._ts()} WARN [pairing] Не удалось открыть соединение WhatsApp (код ${err && err.code ? String(err.code).replace(/error|unauthor/gi, 'err') : 'сбой'})`);
      if (this.state === STATES.PAIRING_QR) {
        const left = (this.pairingDeadlineAt || 0) - this.now();
        if (left > 5_000) {
          this.reconnectTimer = this.setTimer(() => {
            this.reconnectTimer = null;
            if (gen !== this.sockGeneration || this.shuttingDown || this.state !== STATES.PAIRING_QR) return;
            this._openSocket(gen, { allowQr: !this.postScanGrace }).catch(() => {});
          }, this.fastReconnectMs);
        } else {
          this.stopPairing('connect_failed');
        }
      } else if (this.state === STATES.RECONNECTING) {
        this._scheduleReconnect(null);
      }
      return;
    }
    if (gen !== this.sockGeneration || this.shuttingDown) {
      this._destroySocket(sock);
      return;
    }
    this.sock = sock;
  }

  async boot() {
    this.shuttingDown = false;
    if (!this.hasSession()) {
      this.lastReason = 'no_session';
      this.log(`${this._ts()} INFO [pairing] Нет активной сессии WhatsApp — тихий режим ожидания (0 сокетов, 0 QR)`);
      return this.getPublicStatus();
    }
    this._transition('BOOT_RESUME');
    this.lastReason = 'resuming';
    this.reconnectAttempt = 0;
    this.badSessionStreak = 0;
    const gen = ++this.sockGeneration;
    this.log(`${this._ts()} INFO [pairing] Найдена сохранённая сессия — восстанавливаю подключение`);
    await this._openSocket(gen, { allowQr: false });
    return this.getPublicStatus();
  }

  async startPairing() {
    if (this.shuttingDown) return this.getPublicStatus();
    if (this.state === STATES.CONNECTED || this.state === STATES.RECONNECTING) {
      const err = new RangeError('Номер уже подключён — используйте смену аккаунта');
      err.statusCode = 409;
      throw err;
    }
    this._clearTimers();
    const prev = this.sock;
    this.sock = null;
    const gen = ++this.sockGeneration;
    this._destroySocket(prev);

    try {
      this.clearAuth();
    } catch (err) {
      this.log(`${this._ts()} WARN [pairing] Очистка незавершённой сессии не удалась (${err && err.code ? err.code : 'fs'})`);
    }

    const t = this.now();
    this._transition('START_PAIRING');
    this.lastReason = null;
    this.account = null;
    this.firstConnectedSinceSec = null;
    this.connectedSinceSec = null;
    this.lastDisconnectedAtSec = null;
    this.reconnectAttempt = 0;
    this.badSessionStreak = 0;
    this.postScanGrace = false;
    this.pairingStartedAt = t;
    this.pairingDeadlineAt = t + this.pairingWindowMs;
    this.qrIssuedAt = null;
    this.qrExpiresAt = null;
    this.qrSeq = 0;
    this.qrDataUrl = null;
    this._scheduleSessionTimeout();
    this.log(`${this._ts()} INFO [pairing] Открыто окно привязки QR на ${Math.round(this.pairingWindowMs / 1000)} с`);
    await this._openSocket(gen, { allowQr: true });
    return this.getPublicStatus();
  }

  stopPairing(reason = 'stopped_by_user') {
    if (this.state === STATES.STANDBY_UNLINKED) {
      return this.getPublicStatus();
    }
    if (this.state !== STATES.PAIRING_QR) {
      return this.getPublicStatus();
    }
    this._clearTimers();
    const prev = this.sock;
    this.sock = null;
    this.sockGeneration++;
    this._destroySocket(prev);
    try {
      this.clearAuth();
    } catch (_) {}
    this._clearPairingFields();
    this.lastReason = reason;
    this.firstConnectedSinceSec = null;
    this.connectedSinceSec = null;
    this.lastDisconnectedAtSec = null;
    this.badSessionStreak = 0;
    this._transition('STOP');
    this.onUnlinked(reason);
    this.log(`${this._ts()} INFO [pairing] Окно QR закрыто (${reason}) — тихий режим ожидания`);
    return this.getPublicStatus();
  }

  async disconnectAccount(reason = 'disconnected_by_user') {
    this._clearTimers();
    const prev = this.sock;
    const wasConnected = this.state === STATES.CONNECTED;
    this.sock = null;
    this.sockGeneration++;

    if (prev && wasConnected && typeof prev.logout === 'function') {
      let logoutTimer = null;
      await Promise.race([
        Promise.resolve().then(() => prev.logout()).catch(() => {}),
        new Promise((resolve) => { logoutTimer = this.setTimer(resolve, this.logoutTimeoutMs); }),
      ]);
      if (logoutTimer) this.clearTimer(logoutTimer);
    }
    this._destroySocket(prev);
    try {
      this.clearAuth();
    } catch (_) {}
    this._clearPairingFields();
    this.account = null;
    this.firstConnectedSinceSec = null;
    this.connectedSinceSec = null;
    this.lastDisconnectedAtSec = null;
    this.reconnectAttempt = 0;
    this.badSessionStreak = 0;
    this.lastReason = reason;
    if (this.state !== STATES.STANDBY_UNLINKED) {
      const ev = this.state === STATES.PAIRING_QR ? 'STOP' : 'DISCONNECT';
      this._transition(ev);
    }
    this.onUnlinked(reason);
    this.log(`${this._ts()} INFO [pairing] Номер отключён (${reason}) — тихий режим ожидания`);
    return this.getPublicStatus();
  }

  async switchAccount() {
    await this.disconnectAccount('switch_account');
    return this.startPairing();
  }

  _scheduleReconnect(statusCode, { forceFast = false } = {}) {
    if (this.shuttingDown || this.state !== STATES.RECONNECTING) return;
    const DR = this.DisconnectReason;
    const isFast = forceFast
      || statusCode === DR.restartRequired
      || statusCode === DR.timedOut
      || statusCode === DR.connectionLost
      || statusCode === DR.connectionClosed;

    let delay;
    if (isFast) {
      delay = this.fastReconnectMs;
    } else {
      if (this.reconnectAttempt >= this.backoffMs.length) {
        this._clearTimers();
        const prev = this.sock;
        this.sock = null;
        this.sockGeneration++;
        this._destroySocket(prev);
        this._clearPairingFields();
        this.firstConnectedSinceSec = null;
        this.connectedSinceSec = null;
        this.lastDisconnectedAtSec = null;
        this.lastReason = 'reconnect_limit';
        this._transition('UNLINKED');
        this.onUnlinked('reconnect_limit');
        this.log(`${this._ts()} WARN [pairing] Лимит повторных попыток исчерпан — переход в ожидание`);
        return;
      }
      delay = this.backoffMs[this.reconnectAttempt];
      this.reconnectAttempt++;
    }

    const gen = ++this.sockGeneration;
    this.log(`${this._ts()} INFO [pairing] Повторное подключение через ${Math.round(delay / 1000)} с (код ${statusCode ?? '—'})`);
    this.reconnectTimer = this.setTimer(() => {
      this.reconnectTimer = null;
      if (gen !== this.sockGeneration || this.shuttingDown || this.state !== STATES.RECONNECTING) return;
      this._openSocket(gen, { allowQr: false }).catch(() => {});
    }, delay);
  }

  async _handleConnectionUpdate(gen, sock, update) {
    if (this.shuttingDown || gen !== this.sockGeneration || !update) return;
    const { connection, lastDisconnect, qr } = update;
    const DR = this.DisconnectReason;

    if (qr) {
      if (this.state !== STATES.PAIRING_QR || !this.allowQr) return;
      if (this.now() >= (this.pairingDeadlineAt || 0)) {
        this.stopPairing('qr_timeout_3m');
        return;
      }
      try {
        const dataUrl = await this.renderQr(qr);
        if (this.shuttingDown || gen !== this.sockGeneration || this.state !== STATES.PAIRING_QR || !this.allowQr) return;
        const issued = this.now();
        this.qrDataUrl = dataUrl;
        this.qrIssuedAt = issued;
        this.qrExpiresAt = Math.min(this.pairingDeadlineAt || issued + this.qrStepMs, issued + this.qrStepMs);
        this.qrSeq += 1;
        this.log(`${this._ts()} INFO [pairing] Выдан QR #${this.qrSeq}`);
      } catch (err) {
        this.log(`${this._ts()} WARN [pairing] Не удалось отрисовать QR (сбой)`);
      }
    }

    if (connection === 'open') {
      this._clearTimers();
      this._clearPairingFields();
      this.reconnectAttempt = 0;
      this.badSessionStreak = 0;
      const nowSec = Math.floor(this.now() / 1000);
      if (!this.firstConnectedSinceSec) this.firstConnectedSinceSec = nowSec;
      this.connectedSinceSec = nowSec;
      const user = (sock && sock.user) || {};
      this.account = {
        id: user.id || '',
        maskedPhone: maskJid(user.id),
        name: String(user.name || '').trim(),
      };
      this.lastReason = null;
      this._transition('OPEN');
      this.log(`${this._ts()} INFO [pairing] WhatsApp подключён (${this.account.maskedPhone})`);
      this.onConnected(sock, this.connectedSinceSec);
      return;
    }

    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      if (this.state === STATES.CONNECTED && this.connectedSinceSec) {
        this.lastDisconnectedAtSec = Math.floor(this.now() / 1000);
      }
      this.sock = null;
      this._destroySocket(sock);

      if (code === DR.loggedOut || code === DR.forbidden) {
        const reason = code === DR.loggedOut ? 'logged_out' : 'forbidden';
        this._clearTimers();
        this.sockGeneration++;
        try {
          this.archiveDeadAuth();
        } catch (_) {}
        this._clearPairingFields();
        this.account = null;
        this.firstConnectedSinceSec = null;
        this.connectedSinceSec = null;
        this.lastDisconnectedAtSec = null;
        this.reconnectAttempt = 0;
        this.badSessionStreak = 0;
        this.lastReason = reason;
        if (this.state !== STATES.STANDBY_UNLINKED) {
          this._transition('UNLINKED');
        }
        this.onUnlinked(reason);
        this.log(`${this._ts()} INFO [pairing] Сессия WhatsApp завершена (${reason}, код ${code}) — тихий режим ожидания`);
        return;
      }

      if (code === DR.badSession && this.state !== STATES.PAIRING_QR) {
        this.badSessionStreak += 1;
        if (this.badSessionStreak >= this.badSessionMaxStreak) {
          this._clearTimers();
          this.sockGeneration++;
          try {
            this.archiveDeadAuth();
          } catch (_) {}
          this._clearPairingFields();
          this.account = null;
          this.firstConnectedSinceSec = null;
          this.connectedSinceSec = null;
          this.lastDisconnectedAtSec = null;
          this.reconnectAttempt = 0;
          this.badSessionStreak = 0;
          this.lastReason = 'bad_session';
          if (this.state !== STATES.STANDBY_UNLINKED) {
            this._transition('UNLINKED');
          }
          this.onUnlinked('bad_session');
          this.log(`${this._ts()} INFO [pairing] Сессия WhatsApp завершена (bad_session, ${this.badSessionMaxStreak}×500 подряд) — тихий режим ожидания`);
          return;
        }
        const forceFast = this.badSessionStreak === 1 && this.reconnectAttempt === 0;
        const msgStr = String(lastDisconnect?.error?.message || '').trim();
        let streamReason = '';
        const sm = /^Stream Errored \(([a-z0-9_ -]{1,24})\)$/i.exec(msgStr);
        if (sm) streamReason = `, stream=${sm[1].replace(/\s+/g, '_')}`;
        else if (/^Connection Failure$/i.test(msgStr)) streamReason = ', connection_failure';
        else if (/^Timed Out$/i.test(msgStr)) streamReason = ', timeout';
        this.log(`${this._ts()} WARN [pairing] Сброс потока (код 500, попытка ${this.badSessionStreak}/${this.badSessionMaxStreak}${streamReason}) — переподключаю без сброса сессии`);
        this._transition('LOST');
        this._scheduleReconnect(code, { forceFast });
        return;
      }

      if (code === DR.connectionReplaced) {
        this._clearTimers();
        this.sockGeneration++;
        this._clearPairingFields();
        this.account = null;
        this.firstConnectedSinceSec = null;
        this.connectedSinceSec = null;
        this.lastDisconnectedAtSec = null;
        this.reconnectAttempt = 0;
        this.badSessionStreak = 0;
        this.lastReason = 'connection_replaced';
        if (this.state !== STATES.STANDBY_UNLINKED) {
          this._transition('UNLINKED');
        }
        this.onUnlinked('connection_replaced');
        this.log(`${this._ts()} INFO [pairing] Подключение заменено другим устройством — тихий режим ожидания`);
        return;
      }

      if (this.state === STATES.PAIRING_QR) {
        if (code === DR.restartRequired) {
          // Штатный перезапуск WhatsApp сразу после сканирования QR на телефоне.
          this.postScanGrace = true;
          this.allowQr = false;
          this.qrDataUrl = null;
          this.pairingDeadlineAt = Math.max(this.pairingDeadlineAt || 0, this.now() + this.postScanGraceMs);
          this._scheduleSessionTimeout();
          const nextGen = ++this.sockGeneration;
          this.log(`${this._ts()} INFO [pairing] QR отсканирован — завершаю рукопожатие (код 515)`);
          this.reconnectTimer = this.setTimer(() => {
            this.reconnectTimer = null;
            if (nextGen !== this.sockGeneration || this.shuttingDown || this.state !== STATES.PAIRING_QR) return;
            this._openSocket(nextGen, { allowQr: false }).catch(() => {});
          }, 1_200);
          return;
        }
        const left = (this.pairingDeadlineAt || 0) - this.now();
        if (left > 5_000) {
          const nextGen = ++this.sockGeneration;
          this.log(`${this._ts()} INFO [pairing] Обновление сокета привязки (код ${code ?? '—'}), осталось ${Math.round(left / 1000)} с`);
          this.reconnectTimer = this.setTimer(() => {
            this.reconnectTimer = null;
            if (nextGen !== this.sockGeneration || this.shuttingDown || this.state !== STATES.PAIRING_QR) return;
            this._openSocket(nextGen, { allowQr: !this.postScanGrace }).catch(() => {});
          }, 1_200);
        } else {
          this.stopPairing('qr_timeout_3m');
        }
        return;
      }

      if (this.state === STATES.CONNECTED || this.state === STATES.RECONNECTING) {
        this._transition('LOST');
        this._scheduleReconnect(code);
      }
    }
  }

  getMessageCutoffSec() {
    if (!this.connectedSinceSec) return 0;
    if (
      this.lastDisconnectedAtSec
      && this.firstConnectedSinceSec
      && (this.connectedSinceSec - this.lastDisconnectedAtSec) <= 300
    ) {
      return Math.max(this.firstConnectedSinceSec - 20, this.lastDisconnectedAtSec - 30);
    }
    return this.connectedSinceSec - 20;
  }

  shutdown() {
    this.shuttingDown = true;
    this._clearTimers();
    const prev = this.sock;
    this.sock = null;
    this.sockGeneration++;
    this._destroySocket(prev);
  }

  getPublicStatus() {
    const nowMs = this.now();
    const inPairing = this.state === STATES.PAIRING_QR;
    const remainingSessionSec = inPairing && this.pairingDeadlineAt
      ? Math.max(0, Math.ceil((this.pairingDeadlineAt - nowMs) / 1000))
      : 0;
    const remainingQrSec = inPairing && this.qrExpiresAt
      ? Math.max(0, Math.ceil((this.qrExpiresAt - nowMs) / 1000))
      : 0;

    return {
      state: this.state,
      lastReason: this.lastReason,
      connectedSinceSec: this.connectedSinceSec,
      account: this.account ? {
        maskedPhone: this.account.maskedPhone,
        name: this.account.name,
      } : null,
      serverTimeMs: nowMs,
      pairingStartedAt: inPairing ? this.pairingStartedAt : null,
      pairingDeadlineAt: inPairing ? this.pairingDeadlineAt : null,
      qrIssuedAt: inPairing ? this.qrIssuedAt : null,
      qrExpiresAt: inPairing ? this.qrExpiresAt : null,
      qrSeq: inPairing ? this.qrSeq : 0,
      remainingSessionSec,
      remainingQrSec,
      postScanGrace: inPairing ? this.postScanGrace : false,
      qrDataUrl: inPairing ? this.qrDataUrl : null,
    };
  }
}

module.exports = {
  STATES,
  TRANSITIONS,
  PAIRING_WINDOW_MS,
  QR_STEP_MS,
  POST_SCAN_GRACE_MS,
  maskJid,
  hasValidSession,
  PairingController,
};
