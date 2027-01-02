'use strict';

require('dotenv').config();
const {
  default: makeWASocket,
  useMultiFileAuthState,
  fetchLatestBaileysVersion,
  DisconnectReason,
  downloadMediaMessage,
  normalizeMessageContent,
} = require('@whiskeysockets/baileys');
const { Boom } = require('@hapi/boom');
const QRCode = require('qrcode');
const pino = require('pino');
const OpenAI = require('openai');
const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const {
  STATES,
  PairingController,
  maskJid,
} = require('./pairing');

function loadTgFormat() {
  const candidates = [
    process.env.TG_FORMAT_JS_PATH,
    path.join(__dirname, '..', 'shared', 'tg_format', 'tg_format.js'),
    path.join(__dirname, '..', 'shared', 'tg-format', 'tg_format.js'),
    path.join(__dirname, 'shared', 'tg-format', 'tg_format.js'),
    path.join(__dirname, 'tg_format.js'),
  ].filter(Boolean);
  for (const p of candidates) {
    if (fs.existsSync(p)) return require(p);
  }
  throw new Error('tg_format.js not found');
}
const tgFormat = loadTgFormat();

// === КОНФИГУРАЦИЯ ===
const BASE_DIR = __dirname;
const SETTINGS_FILE = path.join(BASE_DIR, 'translator_settings.json');
const CONTACTS_CACHE_FILE = path.join(BASE_DIR, 'contacts_cache.json');
const AUTH_DIR = path.join(BASE_DIR, '.baileys_auth');
const UI_FILE = path.join(BASE_DIR, 'ui.html');
const FONTS_DIR = path.join(BASE_DIR, 'fonts');
const MY_LANG = 'ru';
const UI_BIND = process.env.WA_UI_BIND || '127.0.0.1';
const UI_PORT = Number(process.env.WA_UI_PORT || 8791);
const ALLOWED_FONTS = new Set([
  'onest-cyrillic.woff2',
  'onest-cyrillic-ext.woff2',
  'onest-latin.woff2',
  'onest-latin-ext.woff2',
]);
const ALLOWED_LANGS = new Set(['en', 'id', 'th', 'zh', 'mn', 'de', 'fr', 'es', 'tr', 'vi', 'ar', 'ja', 'ko', 'pt', 'hi', 'ms', 'china']);
function parseAutoContacts(raw = process.env.AUTO_TRANSLATE_CONTACTS || '') {
  return String(raw)
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
}

const AUTO_TRANSLATE_CONTACTS = parseAutoContacts();
const AUTO_TRANSLATE_LANG = String(process.env.AUTO_TRANSLATE_LANG || 'en').trim().toLowerCase();
const UI_AUTH_USER = String(process.env.WA_UI_USER || 'admin').trim();
const UI_AUTH_PASS = String(process.env.WA_UI_PASSWORD || '');
const UI_AUTH_COOKIE = 'wa_ui_auth';
const SERVICE_MSG_TYPES = new Set([
  'protocolMessage',
  'reactionMessage',
  'pollUpdateMessage',
  'keepInChatMessage',
  'pinInChatMessage',
  'senderKeyDistributionMessage',
  'encReactionMessage',
  'encEventResponseMessage',
]);

const OPENAI_API_KEY = process.env.OPENAI_API_KEY;
const ASSEMBLYAI_KEY = process.env.ASSEMBLYAI_KEY;
const TRANSLATE_MODEL = process.env.TRANSLATE_MODEL || 'gpt-4o-mini';
const TRANSLATE_FALLBACK_MODEL = process.env.TRANSLATE_FALLBACK_MODEL ?? 'gpt-4o-mini';
const REASONING_EFFORTS = new Set(['none', 'minimal', 'low', 'medium', 'high']);
const HTTP_503_BACKOFF_MS = [1500, 3000];
const STT_MODEL = process.env.STT_MODEL ?? 'gpt-4o-mini-transcribe';
const STT_TRUNCATED_TOKENS = Number(process.env.STT_TRUNCATED_TOKENS || 2000);
const STT_PRIMARY_MAX_SECONDS = Number(process.env.STT_PRIMARY_MAX_SECONDS || 1400);
const TTS_MODEL = process.env.TTS_MODEL || 'gpt-4o-mini-tts';
const FAIL_ALERT_REPEAT_MS = 6 * 3600 * 1000;
const MAX_CHAT_QUEUE_DEPTH = 10;
const MAX_LRU_IDS = 2000;
const MAX_BODY_BYTES = 16_384;

const ts = () => new Date().toISOString();
const tsMon = () => new Date().toISOString().replace('T', ' ');

function envAlertThreshold(name, def = 5) {
  const raw = String(process.env[name] ?? '').trim();
  if (raw === '') return def;
  const n = Number(raw);
  if (Number.isInteger(n)) return n;
  console.log(`${ts()} WARN ${name}=${raw.slice(0, 20)} в .env — не целое число, беру ${def}`);
  return def;
}

function envReasoningEffort(name, role = 'запасной') {
  const raw = String(process.env[name] ?? '').trim().toLowerCase();
  if (!raw) return '';
  if (REASONING_EFFORTS.has(raw)) {
    console.log(`${ts()} INFO ${name}=${raw}: ${role} модели перевода шлю reasoning_effort=${raw}`);
    return raw;
  }
  console.log(`${ts()} WARN ${name}=${raw.slice(0, 20)} в .env — не из none/minimal/low/medium/high, параметр не передаю`);
  return '';
}

const STT_PRIMARY_FAIL_ALERT = envAlertThreshold('STT_PRIMARY_FAIL_ALERT');
const TRANSLATE_FALLBACK_ALERT = envAlertThreshold('TRANSLATE_FALLBACK_ALERT');
const LLM_REASONING_EFFORT = envReasoningEffort('LLM_REASONING_EFFORT', 'основной');
const LLM_FALLBACK_REASONING_EFFORT = envReasoningEffort('LLM_FALLBACK_REASONING_EFFORT', 'запасной');
const reasoningRejected = new Set();

let openai = null;
function getOpenAI() {
  if (!openai) {
    openai = new OpenAI({ apiKey: OPENAI_API_KEY, timeout: 45_000, maxRetries: 1 });
  }
  return openai;
}

// === ВСПОМОГАТЕЛЬНЫЕ СТРУКТУРЫ ===
class BoundedIdSet {
  constructor(limit = MAX_LRU_IDS) {
    this.limit = limit;
    this.set = new Set();
  }
  has(id) {
    return Boolean(id) && this.set.has(id);
  }
  add(id) {
    if (!id) return;
    if (this.set.has(id)) this.set.delete(id);
    this.set.add(id);
    while (this.set.size > this.limit) {
      const oldest = this.set.values().next().value;
      this.set.delete(oldest);
    }
  }
  clear() {
    this.set.clear();
  }
}

function writeJsonAtomic(filePath, data, mode = 0o600) {
  const dir = path.dirname(filePath);
  const tmpPath = path.join(dir, `.${path.basename(filePath)}.tmp.${process.pid}.${Date.now()}`);
  fs.writeFileSync(tmpPath, JSON.stringify(data, null, 2), { encoding: 'utf8', mode });
  fs.renameSync(tmpPath, filePath);
  try { fs.chmodSync(filePath, mode); } catch (_) {}
}

function ruCount(n, forms) {
  const n10 = n % 10;
  const n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return `${n} ${forms[0]}`;
  if (n10 >= 2 && n10 <= 4 && !(n100 >= 12 && n100 <= 14)) return `${n} ${forms[1]}`;
  return `${n} ${forms[2]}`;
}

function failBrief(err) {
  const cls = err && err.constructor && err.constructor.name;
  const name = (err && err.name && err.name !== 'Error' ? err.name : cls) || 'Error';
  if (err && err.status) {
    const c = err.code;
    const code = typeof c === 'string' && /^[a-z][a-z0-9_.-]{0,39}$/.test(c) && !c.startsWith('sk-') ? ` (${c})` : '';
    return `HTTP ${err.status} ${name}${code}`;
  }
  if (/timeout|timed out/i.test(`${err && err.name} ${cls} ${err && err.message}`)) return `нет ответа (${name})`;
  if (typeof OpenAI.APIError === 'function' && err instanceof OpenAI.APIError) return `нет связи со шлюзом (${name})`;
  return name;
}

class FailStreak {
  constructor(threshold, degraded, recovered) {
    this.threshold = threshold;
    this.degraded = degraded;
    this.recovered = recovered;
    this.now = () => Date.now();
    this.n = 0;
    this.alertedAt = null;
  }
  fail(err) {
    try {
      this.n++;
      if (!(this.threshold > 0) || this.n < this.threshold) return;
      const t = this.now();
      if (this.alertedAt === null || t - this.alertedAt >= FAIL_ALERT_REPEAT_MS) {
        this.alertedAt = t;
        console.error(`${tsMon()} ERROR ${this.degraded(this.n, failBrief(err))}`);
      }
    } catch (_) {
      console.log(`${ts()} WARN счётчик сбоев не обновлён`);
    }
  }
  ok() {
    try {
      if (this.n) console.log(`${tsMon()} INFO ${this.recovered(this.n)}`);
    } catch (_) {
      console.log(`${ts()} WARN счётчик сбоев не обновлён`);
    }
    this.n = 0;
    this.alertedAt = null;
  }
}

const sttStreak = new FailStreak(
  STT_PRIMARY_FAIL_ALERT,
  (n, last) => `[stt] основная STT деградировала: ${ruCount(n, ['сбой', 'сбоя', 'сбоев'])} подряд, последний: ${last}; модель ${STT_MODEL}, голосовые расшифровывает AssemblyAI`,
  (n) => `[stt] основная STT восстановилась после ${ruCount(n, ['сбоя', 'сбоев', 'сбоев'])} подряд (${STT_MODEL})`,
);
const llmStreak = new FailStreak(
  TRANSLATE_FALLBACK_ALERT,
  (n, last) => `[gpt] основная модель ${TRANSLATE_MODEL} деградировала: ${ruCount(n, ['переход', 'перехода', 'переходов'])} подряд на запасную ${TRANSLATE_FALLBACK_MODEL}, последний: ${last}`,
  (n) => `[gpt] основная модель ${TRANSLATE_MODEL} восстановилась после ${ruCount(n, ['перехода', 'переходов', 'переходов'])} подряд на запасную`,
);

// === LLM / STT / TTS ===
async function createChatWithEffort(client, model, effort, params, rejected = reasoningRejected) {
  if (!effort || params.reasoning_effort !== undefined || rejected.has(model)) {
    return await client.chat.completions.create({ ...params, model }, { maxRetries: 0 });
  }
  try {
    return await client.chat.completions.create({ ...params, model, reasoning_effort: effort }, { maxRetries: 0 });
  } catch (err) {
    const about = `${err && err.param || ''} ${err && err.code || ''} ${err && err.message || ''}`;
    if (!(err && err.status === 400 && /reasoning|thinking/i.test(about))) throw err;
    rejected.add(model);
    console.log(`${ts()} WARN [gpt] ${model}: шлюз отверг reasoning_effort=${effort} (HTTP 400) — повторяю без него`);
    return await client.chat.completions.create({ ...params, model }, { maxRetries: 0 });
  }
}

async function chatCreateWithFallback(params, opts = {}) {
  const client = opts.client || getOpenAI();
  const primaryModel = opts.primaryModel ?? TRANSLATE_MODEL;
  const fallbackModel = opts.fallbackModel ?? TRANSLATE_FALLBACK_MODEL;
  const primaryEffort = opts.primaryEffort !== undefined ? opts.primaryEffort : LLM_REASONING_EFFORT;
  const fallbackEffort = opts.fallbackEffort !== undefined ? opts.fallbackEffort : LLM_FALLBACK_REASONING_EFFORT;
  const sleepFn = opts.sleepFn || ((ms) => new Promise((r) => setTimeout(r, ms)));
  const rejected = opts.rejectedSet || reasoningRejected;
  const streak = opts.streak !== undefined ? opts.streak : llmStreak;

  let response;
  try {
    try {
      response = await createChatWithEffort(client, primaryModel, primaryEffort, params, rejected);
    } catch (e0) {
      if (!(e0 && e0.status === 503)) throw e0;
      console.log(`${ts()} WARN [gpt] ${primaryModel}: HTTP 503 — пауза ${HTTP_503_BACKOFF_MS[0] / 1000} с и повтор основной модели`);
      await sleepFn(HTTP_503_BACKOFF_MS[0]);
      response = await createChatWithEffort(client, primaryModel, primaryEffort, params, rejected);
    }
  } catch (err) {
    const transient = err.status === undefined || err.status === null || err.status >= 500;
    const is503 = err && err.status === 503;
    if (!fallbackModel || fallbackModel === primaryModel) {
      if (is503) {
        console.log(`${ts()} WARN [gpt] ${primaryModel}: повторный HTTP 503 — пауза ${HTTP_503_BACKOFF_MS[1] / 1000} с и финальная попытка`);
        await sleepFn(HTTP_503_BACKOFF_MS[1]);
        response = await createChatWithEffort(client, primaryModel, primaryEffort, params, rejected);
      } else {
        throw err;
      }
    } else if (!transient) {
      throw err;
    } else {
      if (is503) {
        console.log(`${ts()} WARN [gpt] ${primaryModel}: повторный HTTP 503 — пауза ${HTTP_503_BACKOFF_MS[1] / 1000} с и переход на запасную ${fallbackModel}`);
        await sleepFn(HTTP_503_BACKOFF_MS[1]);
      } else {
        console.log(`${ts()} WARN [gpt] ${primaryModel}: ${err.status ? 'HTTP ' + err.status : 'таймаут/нет связи'} — повторяю на запасной модели ${fallbackModel}`);
      }
      if (streak) streak.fail(err);
      try {
        return await createChatWithEffort(client, fallbackModel, fallbackEffort, params, rejected);
      } catch (ef) {
        if (!(ef && ef.status === 503)) throw ef;
        console.log(`${ts()} WARN [gpt] ${fallbackModel}: HTTP 503 на запасной — пауза ${HTTP_503_BACKOFF_MS[0] / 1000} с и повтор`);
        await sleepFn(HTTP_503_BACKOFF_MS[0]);
        return await createChatWithEffort(client, fallbackModel, fallbackEffort, params, rejected);
      }
    }
  }
  if (streak) streak.ok();
  return response;
}

function detectLanguage(text) {
  if (!text) return 'none';
  const cleaned = String(text)
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`[^`\n]+`/g, ' ')
    .replace(/(?:https?|tg):\/\/\S+/gi, ' ');
  const letters = (cleaned.match(/\p{L}/gu) || []).length;
  if (letters === 0) return 'none';
  const cyrillic = (cleaned.match(/[\u0400-\u04ff]/g) || []).length;
  if (cyrillic >= 2 && cyrillic / letters >= 0.25) return 'ru';
  if (cyrillic >= 1 && cyrillic === letters) return 'ru';
  return 'unknown';
}

const hasSpeech = (t) => ((t || '').match(/\p{L}/gu) || []).length >= 2;
const sttTimeoutMs = (sec) => (sec > 0 ? Math.min(120, 30 + 0.06 * sec) : 90) * 1000;

function sttWhy(err) {
  if (err && err.status) {
    const code = typeof err.code === 'string' && !/error|unauthor/i.test(err.code) ? ` (${err.code})` : '';
    return `HTTP ${err.status}${code}`;
  }
  return /timeout|timed out/i.test(`${err && err.name} ${err && err.message}`) ? 'нет ответа за отведённое время' : 'нет связи со шлюзом';
}

async function transcribeAssemblyAI(filePath, seconds = 0) {
  if (!ASSEMBLYAI_KEY) throw new Error('ASSEMBLYAI_KEY не задан в .env');
  console.log(`  [aai] Транскрибация: ${path.basename(filePath)}`);
  const uploadResp = await fetch('https://api.assemblyai.com/v2/upload', {
    method: 'POST',
    headers: { authorization: ASSEMBLYAI_KEY },
    body: fs.readFileSync(filePath),
  });
  const { upload_url } = await uploadResp.json();

  const txResp = await fetch('https://api.assemblyai.com/v2/transcript', {
    method: 'POST',
    headers: { authorization: ASSEMBLYAI_KEY, 'content-type': 'application/json' },
    body: JSON.stringify({
      audio_url: upload_url,
      language_detection: true,
      speech_models: ['universal-3-pro', 'universal-2'],
    }),
  });
  const tx = await txResp.json();
  if (!tx.id) throw new Error(tx.error || 'No transcript ID');

  const polls = Math.min(300, Math.max(20, Math.ceil((60 + 0.5 * (Number(seconds) || 0)) / 3)));
  for (let i = 0; i < polls; i++) {
    await new Promise((r) => setTimeout(r, 3000));
    const pollResp = await fetch('https://api.assemblyai.com/v2/transcript/' + tx.id, {
      headers: { authorization: ASSEMBLYAI_KEY },
    });
    const result = await pollResp.json();
    if (result.status === 'completed') {
      console.log(`  [aai] OK: ${(result.text || '').length} символов (язык: ${result.language_code || '—'})`);
      return result.text || '';
    }
    if (result.status === 'error') {
      if (/no spoken audio/i.test(result.error || '')) {
        console.log('  [aai] Речи в записи нет');
        return '';
      }
      throw new Error(result.error);
    }
  }
  throw new Error(`AssemblyAI не ответил за ${polls * 3} с`);
}

// 3-й STT-провайдер → словарь STT_PROVIDERS, design-patterns/strategy
async function transcribeAudio(filePath, seconds = 0) {
  let partial = '';
  if (STT_MODEL && !(seconds > STT_PRIMARY_MAX_SECONDS)) {
    try {
      console.log(`  [stt] Транскрибация (${STT_MODEL}): ${path.basename(filePath)}`);
      const file = await OpenAI.toFile(fs.readFileSync(filePath), path.basename(filePath));
      const r = await getOpenAI().audio.transcriptions.create(
        { model: STT_MODEL, file, response_format: 'json' },
        { timeout: sttTimeoutMs(seconds), maxRetries: 0 },
      );
      sttStreak.ok();
      const text = (r.text || '').trim();
      const outTokens = r.usage && r.usage.output_tokens;
      if (typeof outTokens === 'number' && outTokens >= STT_TRUNCATED_TOKENS) {
        partial = hasSpeech(text) ? text : '';
        console.log(`${ts()} WARN [stt] ${STT_MODEL}: расшифровка обрезана (${outTokens} токенов) — дочитываю через AssemblyAI`);
      } else if (!hasSpeech(text)) {
        console.log('  [stt] Речи в записи нет');
        return { text: '', lang: 'unknown' };
      } else {
        console.log(`  [stt] OK: ${text.length} символов, токенов ${outTokens}`);
        return { text, lang: 'unknown' };
      }
    } catch (err) {
      if (err instanceof OpenAI.APIError) {
        console.log(`${ts()} WARN [stt] ${STT_MODEL}: ${sttWhy(err)} — переключаюсь на AssemblyAI`);
      } else {
        console.error(`${ts()} ERROR [stt] ${STT_MODEL}: сбой вызова (${err && err.name}) — переключаюсь на AssemblyAI`);
      }
      sttStreak.fail(err);
    }
  } else if (STT_MODEL) {
    console.log(`  [stt] Запись ${seconds} с длиннее лимита ${STT_PRIMARY_MAX_SECONDS} с — сразу AssemblyAI`);
  }

  try {
    const text = await transcribeAssemblyAI(filePath, seconds);
    return { text: hasSpeech(text) ? text : partial, lang: 'unknown' };
  } catch (err) {
    if (partial) {
      console.error(`${ts()} ERROR [stt] Резерв AssemblyAI не сработал (${err.message}) — отдаю неполную расшифровку`);
      return { text: partial, lang: 'unknown' };
    }
    throw new Error(`распознавание не удалось: ${err.message}`);
  }
}

function isValidFormattedSource(original, candidate, detected) {
  if (typeof candidate !== 'string' || !candidate.trim()) return false;
  const plainFmt = tgFormat.stripForTts(candidate);
  if (!hasSpeech(plainFmt)) return false;
  const srcHasCyr = /[А-Яа-яЁё]/.test(original || '');
  const fmtHasCyr = /[А-Яа-яЁё]/.test(plainFmt);
  if (detected === 'ru' && srcHasCyr && !fmtHasCyr) return false;
  if (detected === 'th' && /[\u0e00-\u0e7f]/.test(original || '') && !/[\u0e00-\u0e7f]/.test(plainFmt)) return false;
  if ((detected === 'en' || detected === 'id') && !srcHasCyr && fmtHasCyr) return false;
  const origLen = String(original || '').trim().length;
  const minLen = Math.max(2, Math.floor(origLen / 5));
  const maxLen = origLen * 2 + 120;
  return plainFmt.length >= minLen && plainFmt.length <= maxLen;
}

async function translateText(text, sourceLang, targetLang, opts = {}) {
  const langNames = {
    ru: 'Russian', en: 'English', id: 'Indonesian', th: 'Thai',
    zh: 'Chinese', china: 'Chinese', ja: 'Japanese', ko: 'Korean', fr: 'French',
    de: 'German', es: 'Spanish', pt: 'Portuguese', ar: 'Arabic',
    hi: 'Hindi', vi: 'Vietnamese', ms: 'Malay', tr: 'Turkish', mn: 'Mongolian',
  };
  const tgtName = langNames[targetLang] || targetLang;
  const autoDetect = sourceLang === 'auto' || sourceLang === 'unknown' || !sourceLang;
  const cleanSource = Boolean(opts.cleanSource);

  try {
    const formatRules = tgFormat.buildTranslationRules({
      emojis: true,
      cleanSource,
      log: (m) => console.log(`${ts()} INFO ${m}`),
    });
    const jsonSchema = cleanSource
      ? `{"detected_language": "${autoDetect ? 'ISO code (ru/en/id/th/de/etc)' : sourceLang}", "formatted_source": "cleaned original speech in detected language", "translation": "formatted translated text"}`
      : `{"detected_language": "${autoDetect ? 'ISO code (ru/en/id/th/de/etc)' : sourceLang}", "translation": "formatted translated text"}`;
    const systemPrompt = (autoDetect
      ? `You are a bilingual translator and mobile message editor. Detect the language of the input, translate it to ${tgtName}, and structure the translation strictly according to the tg-format rules below while preserving 100% of facts, numbers, dates, names, and intent. Return JSON: ${jsonSchema}. No explanations.`
      : `You are a bilingual translator and mobile message editor. Translate from ${langNames[sourceLang] || sourceLang} to ${tgtName}, and structure the translation strictly according to the tg-format rules below while preserving 100% of facts, numbers, dates, names, and intent. Return JSON: ${jsonSchema}. No explanations.`)
      + `\n\n${formatRules}`;

    const response = await chatCreateWithFallback({
      messages: [
        { role: 'system', content: systemPrompt },
        { role: 'user', content: text },
      ],
      response_format: { type: 'json_object' },
      max_completion_tokens: 2000,
    }, opts.chatOpts);

    const choice = response.choices[0];
    const raw = (choice.message.content || '').trim();
    if (!raw || choice.finish_reason === 'length') {
      throw new Error(`пустой или обрезанный ответ (finish_reason=${choice.finish_reason})`);
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (_) {
      const m = raw.match(/\{[\s\S]*\}/);
      if (!m) throw new Error('ответ модели не JSON');
      parsed = JSON.parse(m[0]);
    }
    const rawTranslation = typeof parsed.translation === 'string' ? parsed.translation.trim() : '';
    const translation = tgFormat.renderWhatsApp(rawTranslation);
    if (!translation) throw new Error('в ответе модели нет перевода');
    const detectedLang = String(parsed.detected_language || sourceLang || 'unknown').toLowerCase();
    const formattedSource = cleanSource && typeof parsed.formatted_source === 'string'
      && isValidFormattedSource(text, parsed.formatted_source, langCodeFromLlm(detectedLang) || detectedLang)
      ? tgFormat.renderWhatsApp(parsed.formatted_source.trim())
      : '';
    const blocks = translation.split(/\n\s*\n/).filter(Boolean).length;
    const hasBold = /\*[^*\n]+\*/.test(translation);
    const hasList = /(?:^|\n)(?:\d+\.\s+|-\s+)/.test(translation);
    console.log(`${ts()} INFO [tg-format] ${opts.tag || 'tr'} in=${text.length} out=${translation.length} blocks=${blocks} bold=${hasBold ? 1 : 0} list=${hasList ? 1 : 0} src_fmt=${formattedSource ? 1 : 0}`);
    return {
      text: translation,
      detectedLang,
      ...(formattedSource ? { formattedSource } : {}),
    };
  } catch (err) {
    console.error(`${ts()} ERROR [gpt] Ошибка перевода: ${err.status || ''} ${err.message}`);
    return null;
  }
}

async function generateAudio(text, lang) {
  const instructions = {
    ru: 'Speak clearly in Russian with native pronunciation.',
    en: 'Speak clearly in English with native pronunciation.',
    id: 'Speak clearly in Indonesian with native pronunciation.',
    th: 'Speak clearly in Thai with native pronunciation.',
  };
  const response = await getOpenAI().audio.speech.create({
    model: TTS_MODEL,
    voice: 'onyx',
    input: text,
    instructions: instructions[lang] || 'Speak clearly with native pronunciation.',
  });
  const buffer = Buffer.from(await response.arrayBuffer());
  const tmpFile = path.join(os.tmpdir(), `tts_${Date.now()}_${Math.random().toString(36).slice(2, 6)}.mp3`);
  fs.writeFileSync(tmpFile, buffer);
  return tmpFile;
}

// === НАСТРОЙКИ, КОНТАКТЫ (@lid ↔ @s.whatsapp.net) И ОПЦИОНАЛЬНОЕ АВТОПРАВИЛО ===
function digitsOnly(jid) {
  if (!jid || typeof jid !== 'string') return '';
  return jid.replace(/@.*$/, '').replace(/:\d+$/, '').replace(/\D/g, '');
}

function isGroupJid(jid) {
  return typeof jid === 'string' && jid.endsWith('@g.us') && Boolean(digitsOnly(jid));
}

function isPersonalJid(jid) {
  if (!jid || typeof jid !== 'string') return false;
  if (jid === 'status@broadcast') return false;
  if (jid.endsWith('@g.us') || jid.endsWith('@broadcast') || jid.endsWith('@newsletter')) return false;
  return Boolean(digitsOnly(jid));
}

function isSupportedChatJid(jid) {
  return isPersonalJid(jid) || isGroupJid(jid);
}

function matchesAutoContact(name, patterns = AUTO_TRANSLATE_CONTACTS) {
  if (typeof name !== 'string' || !Array.isArray(patterns) || patterns.length === 0) return false;
  const low = name.trim().toLowerCase();
  if (!low) return false;
  return patterns.some((p) => p && low.includes(p));
}

function makeChatKey(canonicalJid) {
  return 'k_' + crypto.createHash('sha256').update(String(canonicalJid)).digest('hex').slice(0, 16);
}

const LANG_ALIASES = {
  en: ['en', 'eng', 'english', 'англ', 'английский', 'английском', 'английского', 'инглиш'],
  id: ['id', 'ind', 'indo', 'indonesian', 'bahasa', 'индо', 'индонез', 'индонезийский', 'индонезийском', 'бахаса'],
  th: ['th', 'thai', 'тай', 'тайский', 'тайском'],
  zh: ['zh', 'cn', 'china', 'chinese', 'китай', 'китайский', 'китайском'],
  de: ['de', 'ger', 'german', 'deutsch', 'нем', 'немецкий', 'немецком'],
  fr: ['fr', 'fre', 'french', 'франц', 'французский', 'французском'],
  es: ['es', 'spa', 'spanish', 'espanol', 'español', 'исп', 'испанский', 'испанском'],
  tr: ['tr', 'tur', 'turkish', 'тур', 'турецкий', 'турецком'],
  vi: ['vi', 'vie', 'viet', 'vietnamese', 'вьет', 'вьетнамский', 'вьетнамском'],
  ar: ['ar', 'ara', 'arabic', 'араб', 'арабский', 'арабском'],
  ja: ['ja', 'jp', 'jpn', 'japanese', 'япон', 'японский', 'японском'],
  ko: ['ko', 'kr', 'kor', 'korean', 'корей', 'корейский', 'корейском'],
  pt: ['pt', 'por', 'portuguese', 'порт', 'португальский', 'португальском'],
  hi: ['hi', 'hin', 'hindi', 'хинди'],
  ms: ['ms', 'may', 'malay', 'малай', 'малайский', 'малайском'],
  mn: ['mn', 'mon', 'mongolian', 'монг', 'монгольский', 'монгольском'],
};
const LANG_ALIAS_TO_CODE = new Map();
for (const [code, aliases] of Object.entries(LANG_ALIASES)) {
  for (const alias of aliases) LANG_ALIAS_TO_CODE.set(alias, code);
}

function resolveLangInput(raw) {
  const rawTrimmed = cleanCmdText(raw);
  if (!rawTrimmed) return 'en';
  const cleaned = rawTrimmed.replace(/[*_"'`.,!?()]+/g, ' ').trim();
  if (!cleaned) return null;
  const resolveToken = (tok) => {
    if (!tok) return null;
    if (LANG_ALIAS_TO_CODE.has(tok)) {
      const mapped = LANG_ALIAS_TO_CODE.get(tok);
      return ALLOWED_LANGS.has(mapped) ? mapped : null;
    }
    return ALLOWED_LANGS.has(tok) ? tok : null;
  };
  if (/[-_/→]/.test(cleaned)) {
    const parts = cleaned.split(/[-_/→]+/).map((p) => p.trim()).filter(Boolean);
    if (parts.length !== 2) return null;
    return resolveToken(parts[1]) || resolveToken(parts[0]);
  }
  if (/\s/.test(cleaned)) return null;
  return resolveToken(cleaned);
}

function normalizeLang(lang) {
  return resolveLangInput(lang) || 'en';
}

function normalizeCmdCandidate(raw) {
  let s = cleanCmdText(raw);
  s = s.replace(/^\*([a-zа-яё]+)\*(?=\s|$)/iu, '*$1');
  if (s.startsWith('*') && /\s/.test(s) && s.endsWith('*')) {
    s = s.slice(0, -1).trim();
  }
  return s;
}

function parseCommand(raw) {
  const cmd = normalizeCmdCandidate(raw);
  if (!cmd) return null;
  const isHash = cmd.startsWith('#');
  const isAlt = cmd.startsWith('*') || cmd.startsWith('/');
  if (!isHash && !isAlt) return null;

  const body = cmd.slice(1);
  if (/^(?:stop|стоп)$/u.test(body)) return { type: 'stop' };
  if (/^(?:status|статус)$/u.test(body)) return { type: 'status' };
  const ttsMatch = /^tts\s+(on|off|вкл|выкл)$/u.exec(body);
  if (ttsMatch) return { type: 'tts', enable: ttsMatch[1] === 'on' || ttsMatch[1] === 'вкл' };

  const trMatch = /^(translate|tr|перевод|переводчик)(?:\s+(.+))?$/u.exec(body);
  if (trMatch) {
    const kw = trMatch[1];
    const arg = trMatch[2];
    if (!arg) {
      if (isHash || kw === 'translate' || kw === 'tr') return { type: 'translate', lang: 'en' };
      return null;
    }
    const lang = resolveLangInput(arg);
    if (lang) return { type: 'translate', lang };
    return isHash ? { type: 'translate_unknown' } : null;
  }

  return isHash ? { type: 'unknown_hash' } : null;
}

function isCommandText(raw) {
  return Boolean(parseCommand(raw));
}

function sanitizeLogFragment(val) {
  return String(val || '')
    .replace(/[\r\n\t]+/g, ' ')
    .replace(/[^\s@]+@(?:s\.whatsapp\.net|lid|g\.us|c\.us|broadcast|newsletter)/gi, '<jid>')
    .replace(/\+?\d[\d\s()-]{6,}\d/g, '•••')
    .replace(/\b[A-Za-z0-9+/=_-]{20,}\b/g, '<tok>')
    .replace(/\d{5,}/g, '•••')
    .replace(/error/gi, 'err')
    .replace(/\s+/g, ' ')
    .trim();
}

function makeSafeBaileysLogger() {
  return pino({ level: 'warn' }, {
    write(chunk) {
      try {
        const obj = JSON.parse(String(chunk || ''));
        const msg = sanitizeLogFragment(obj.msg || obj.message || '');
        const rawTag = obj.reasonNode && typeof obj.reasonNode.tag === 'string' ? obj.reasonNode.tag : '';
        const tag = /^[a-z0-9_-]{1,32}$/i.test(rawTag) ? ` tag=${rawTag}` : '';
        const safe = (msg + tag).slice(0, 140);
        if (safe) console.log(`${ts()} WARN [baileys] ${safe}`);
      } catch (_) {}
    },
  });
}

function langCodeFromLlm(code) {
  const map = { russian: 'ru', english: 'en', indonesian: 'id', thai: 'th', chinese: 'zh', mongolian: 'mn' };
  let c = String(code || '').trim().toLowerCase();
  c = map[c] || c.split(/[-_\s(]/)[0];
  c = map[c] || c;
  return /^[a-z]{2,3}$/.test(c) ? c : '';
}

function unwrapMessage(rawMessage) {
  if (!rawMessage) return null;
  const unwrapped = typeof normalizeMessageContent === 'function'
    ? normalizeMessageContent(rawMessage)
    : rawMessage;
  if (!unwrapped || typeof unwrapped !== 'object') return null;
  const keys = Object.keys(unwrapped).filter((k) => k !== 'messageContextInfo');
  if (keys.length === 0) return null;
  if (keys.every((k) => SERVICE_MSG_TYPES.has(k))) return null;
  return unwrapped;
}

function extractText(msg) {
  const m = unwrapMessage(msg?.message);
  if (!m) return '';
  return m.conversation
    || m.extendedTextMessage?.text
    || m.imageMessage?.caption
    || m.videoMessage?.caption
    || '';
}

function getAudioMedia(msg) {
  const m = unwrapMessage(msg?.message);
  if (!m) return null;
  return m.audioMessage || m.pttMessage || m.videoMessage || null;
}

const MIME_EXT = {
  'audio/ogg': 'ogg', 'audio/opus': 'ogg', 'audio/mp4': 'm4a', 'audio/m4a': 'm4a', 'audio/x-m4a': 'm4a',
  'audio/mpeg': 'mp3', 'audio/mp3': 'mp3', 'audio/wav': 'wav', 'audio/x-wav': 'wav', 'audio/wave': 'wav',
  'audio/webm': 'webm', 'audio/aac': 'aac', 'audio/amr': 'amr', 'audio/flac': 'flac',
  'video/mp4': 'mp4', 'video/3gpp': '3gp', 'video/quicktime': 'mov',
};

function mediaExt(msg) {
  const m = unwrapMessage(msg?.message);
  const media = m?.audioMessage || m?.pttMessage || m?.videoMessage || null;
  const mime = String(media?.mimetype || '').split(';')[0].trim().toLowerCase();
  return MIME_EXT[mime] || (m?.videoMessage ? 'mp4' : 'ogg');
}

const mediaSeconds = (msg) => Number(getAudioMedia(msg)?.seconds) || 0;

function extractMsgTimestampSec(msg) {
  const raw = msg?.messageTimestamp;
  if (raw === undefined || raw === null) return 0;
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : 0;
  if (typeof raw === 'bigint') return Number(raw);
  if (typeof raw === 'object' && typeof raw.low === 'number') return raw.low;
  const n = Number(raw);
  return Number.isFinite(n) ? n : 0;
}

function displayMask(jid) {
  if (!jid) return '—';
  if (isGroupJid(jid)) {
    const d = digitsOnly(jid);
    return `Группа ••${d.slice(-4) || '0000'}`;
  }
  if (jid.endsWith('@lid')) {
    const d = digitsOnly(jid);
    return `ID ••${d.slice(-4) || '0000'}`;
  }
  return maskJid(jid);
}

function uiPhoneMask(jid) {
  if (!jid || typeof jid !== 'string') return '—';
  const d = digitsOnly(jid);
  if (jid.endsWith('@lid')) return `ID ••${d.slice(-4) || '0000'}`;
  if (d.length >= 8) return `+${d.slice(0, 4)} ••• ${d.slice(-4)}`;
  if (d.length >= 4) return `+••• ${d.slice(-4)}`;
  return '+•••';
}

function cleanCmdText(raw) {
  return String(raw || '').replace(/[\u00a0\u200b-\u200d\ufeff\u202a-\u202e]/g, ' ').trim().toLowerCase();
}

function stripInvisible(raw) {
  return String(raw || '').replace(/[\u00a0\u200b-\u200d\ufeff\u202a-\u202e]/g, ' ');
}

class ChatStore {
  constructor(settingsFile = SETTINGS_FILE, contactsFile = CONTACTS_CACHE_FILE, log = (m) => console.log(m), authDir = AUTH_DIR) {
    this.settingsFile = settingsFile;
    this.contactsFile = contactsFile;
    this.log = log;
    this.authDir = authDir;
    this.chatSettings = {};
    this.contacts = { lidToPhone: {}, phoneToLid: {}, names: {} };
    this.phoneToLids = new Map();
    this.keyToJid = new Map();
    this.contactsDirty = false;
    this.contactsSaveTimer = null;
    this.ownDigits = new Set();
  }

  _indexLidPhone(lid, phone) {
    if (!lid || !phone) return;
    let set = this.phoneToLids.get(phone);
    if (!set) {
      set = new Set();
      this.phoneToLids.set(phone, set);
    }
    set.add(lid);
  }

  _rebuildPhoneToLids() {
    this.phoneToLids.clear();
    for (const [lid, phone] of Object.entries(this.contacts.lidToPhone)) {
      if (lid && phone) this._indexLidPhone(lid, phone);
    }
    for (const [phone, lid] of Object.entries(this.contacts.phoneToLid)) {
      if (lid && phone) this._indexLidPhone(lid, phone);
    }
  }

  importAuthLidMappings(authDir = this.authDir) {
    if (!authDir || !fs.existsSync(authDir)) return 0;
    let files;
    try {
      files = fs.readdirSync(authDir);
    } catch (_) {
      return 0;
    }
    let linked = 0;
    for (const file of files) {
      const m = /^lid-mapping-(\d+)(_reverse)?\.json$/.exec(file);
      if (!m) continue;
      let raw;
      try {
        raw = JSON.parse(fs.readFileSync(path.join(authDir, file), 'utf8'));
      } catch (_) {
        continue;
      }
      const valDigits = digitsOnly(String(raw || ''));
      if (!valDigits) continue;
      if (m[2]) {
        if (this.linkPair(`${m[1]}@lid`, `${valDigits}@s.whatsapp.net`)) linked++;
      } else {
        if (this.linkPair(`${valDigits}@lid`, `${m[1]}@s.whatsapp.net`)) linked++;
      }
    }
    if (linked > 0) {
      this.scheduleSaveContacts();
      this.log(`${ts()} INFO [store] Подтянуто ${linked} новых связок @lid ↔ телефон из .baileys_auth`);
    }
    return linked;
  }

  load() {
    if (fs.existsSync(this.settingsFile)) {
      try {
        const parsed = JSON.parse(fs.readFileSync(this.settingsFile, 'utf8'));
        if (parsed && typeof parsed === 'object') this.chatSettings = parsed;
        this.log(`${ts()} INFO [store] Загружено ${Object.keys(this.chatSettings).length} настроек чатов`);
      } catch (_) {
        this.log(`${ts()} WARN [store] translator_settings.json повреждён — чистый старт`);
        this.chatSettings = {};
      }
    }
    if (fs.existsSync(this.contactsFile)) {
      try {
        const parsed = JSON.parse(fs.readFileSync(this.contactsFile, 'utf8'));
        if (parsed && typeof parsed === 'object') {
          this.contacts = {
            lidToPhone: parsed.lidToPhone && typeof parsed.lidToPhone === 'object' ? parsed.lidToPhone : {},
            phoneToLid: parsed.phoneToLid && typeof parsed.phoneToLid === 'object' ? parsed.phoneToLid : {},
            names: parsed.names && typeof parsed.names === 'object' ? parsed.names : {},
          };
        }
      } catch (_) {
        this.contacts = { lidToPhone: {}, phoneToLid: {}, names: {} };
      }
    }
    this._rebuildPhoneToLids();
    this.importAuthLidMappings(this.authDir);
    this._rebuildKeyIndex();
  }

  setOwnUser(jid, lid) {
    this.ownDigits.clear();
    const d1 = digitsOnly(jid);
    const d2 = digitsOnly(lid);
    if (d1) this.ownDigits.add(d1);
    if (d2) this.ownDigits.add(d2);

    let removed = 0;
    for (const k of Object.keys(this.chatSettings)) {
      if (isPersonalJid(k) && this.isOwn(k) && !this.chatSettings[k]?.allowSelf) {
        delete this.chatSettings[k];
        removed++;
      }
    }
    if (removed > 0) {
      this.saveSettings();
      this.log(`${ts()} INFO [store] Очищено ${removed} ошибочных self-записей из translator_settings.json`);
    }

    if (this.ownDigits.size > 0) {
      let cleanedLinks = 0;
      for (const [lidKey, phoneVal] of Object.entries(this.contacts.lidToPhone)) {
        if (this.ownDigits.has(lidKey) !== this.ownDigits.has(phoneVal)) {
          delete this.contacts.lidToPhone[lidKey];
          cleanedLinks++;
        }
      }
      for (const [phoneKey, lidVal] of Object.entries(this.contacts.phoneToLid)) {
        if (this.ownDigits.has(phoneKey) !== this.ownDigits.has(lidVal)) {
          delete this.contacts.phoneToLid[phoneKey];
          cleanedLinks++;
        }
      }
      if (cleanedLinks > 0) {
        this._rebuildPhoneToLids();
        this.scheduleSaveContacts();
        this.log(`${ts()} INFO [store] Очищено ${cleanedLinks} отравленных self-связок из contacts_cache.json`);
      }
    }
  }

  isOwn(jid) {
    const d = digitsOnly(jid);
    return Boolean(d && this.ownDigits.has(d));
  }

  sanitizePeerAlt(chatId, altChatId, fromMe = false) {
    if (!altChatId || typeof altChatId !== 'string') return '';
    // Baileys v7 decode-wa-message.js:174 fills remoteJidAlt from senderAlt on fromMe messages (own phone!).
    if (fromMe) return '';
    if (isGroupJid(chatId)) return '';
    if (!this.isOwn(chatId) && this.isOwn(altChatId)) return '';
    return altChatId;
  }

  saveSettings() {
    writeJsonAtomic(this.settingsFile, this.chatSettings, 0o600);
    this._rebuildKeyIndex();
  }

  scheduleSaveContacts() {
    this.contactsDirty = true;
    if (this.contactsSaveTimer) return;
    this.contactsSaveTimer = setTimeout(() => {
      this.contactsSaveTimer = null;
      this.flushContacts();
    }, 1_500);
    if (typeof this.contactsSaveTimer.unref === 'function') this.contactsSaveTimer.unref();
  }

  flushContacts() {
    if (this.contactsSaveTimer) {
      clearTimeout(this.contactsSaveTimer);
      this.contactsSaveTimer = null;
    }
    if (!this.contactsDirty) return;
    this.contactsDirty = false;
    try {
      writeJsonAtomic(this.contactsFile, this.contacts, 0o600);
    } catch (_) {
      this.log(`${ts()} WARN [store] Не удалось сохранить contacts_cache.json`);
    }
  }

  resolveAliases(chatId, altChatId = '') {
    if (isGroupJid(chatId)) {
      return { canonical: chatId, aliases: [chatId] };
    }
    const targetIsOwn = this.isOwn(chatId);
    const jids = new Set();
    const queue = [];
    for (const raw of [chatId, altChatId]) {
      if (!isPersonalJid(raw)) continue;
      if (!targetIsOwn && this.isOwn(raw)) continue;
      queue.push(raw);
    }
    while (queue.length > 0) {
      const cur = queue.shift();
      if (jids.has(cur)) continue;
      jids.add(cur);
      const d = digitsOnly(cur);
      if (cur.endsWith('@lid')) {
        const phone = this.contacts.lidToPhone[d];
        if (phone && (targetIsOwn ? this.ownDigits.has(phone) : !this.ownDigits.has(phone))) {
          queue.push(`${phone}@s.whatsapp.net`);
          queue.push(`${phone}@c.us`);
        }
      } else {
        const primaryLid = this.contacts.phoneToLid[d];
        if (
          primaryLid
          && this.contacts.lidToPhone[primaryLid] === d
          && (targetIsOwn ? this.ownDigits.has(primaryLid) : !this.ownDigits.has(primaryLid))
        ) {
          queue.push(`${primaryLid}@lid`);
        }
        const multiLids = this.phoneToLids.get(d);
        if (multiLids) {
          for (const lid of multiLids) {
            if (
              this.contacts.lidToPhone[lid] === d
              && (targetIsOwn ? this.ownDigits.has(lid) : !this.ownDigits.has(lid))
            ) {
              queue.push(`${lid}@lid`);
            }
          }
        }
        queue.push(`${d}@s.whatsapp.net`);
        queue.push(`${d}@c.us`);
      }
    }
    const all = [...jids];
    // Предпочитаем существующий ключ в настройках, иначе @s.whatsapp.net, иначе первый попавшийся.
    const existing = all.find((j) => this.chatSettings[j]);
    const preferred = all.find((j) => j.endsWith('@s.whatsapp.net'));
    const canonical = existing || preferred || all[0] || chatId;
    return { canonical, aliases: all };
  }

  getSettings(chatId, altChatId = '') {
    if (isGroupJid(chatId)) {
      const s = this.chatSettings[chatId] || null;
      return { key: s ? chatId : null, canonical: chatId, settings: s, aliases: [chatId] };
    }
    const { canonical, aliases } = this.resolveAliases(chatId, altChatId);
    const digitsSet = new Set(aliases.map(digitsOnly).filter(Boolean));
    for (const j of aliases) {
      if (this.chatSettings[j]) return { key: j, canonical, settings: this.chatSettings[j], aliases };
    }
    for (const [k, v] of Object.entries(this.chatSettings)) {
      if (isGroupJid(k)) continue;
      if (digitsSet.has(digitsOnly(k))) {
        return { key: k, canonical: k, settings: v, aliases };
      }
    }
    return { key: null, canonical, settings: null, aliases };
  }

  getBestName(aliases, fallbackLabel = '') {
    for (const j of aliases) {
      const d = digitsOnly(j);
      const byJid = this.contacts.names[j];
      if (byJid) return byJid;
      if (j.endsWith('@lid') && this.contacts.names[`lid:${d}`]) return this.contacts.names[`lid:${d}`];
      if (!j.endsWith('@lid') && this.contacts.names[`p:${d}`]) return this.contacts.names[`p:${d}`];
    }
    return fallbackLabel || '';
  }

  _storeName(jid, name) {
    const clean = String(name || '').trim();
    if (!clean || !isPersonalJid(jid)) return false;
    const d = digitsOnly(jid);
    const bucket = jid.endsWith('@lid') ? `lid:${d}` : `p:${d}`;
    const prev = this.contacts.names[bucket];
    if (prev === clean) return false;
    this.contacts.names[bucket] = clean;
    return true;
  }

  linkPair(jidA, jidB) {
    if (!isPersonalJid(jidA) || !isPersonalJid(jidB)) return false;
    if (this.ownDigits.size > 0 && (this.isOwn(jidA) !== this.isOwn(jidB))) return false;
    let lid = '';
    let phone = '';
    if (jidA.endsWith('@lid') && !jidB.endsWith('@lid')) {
      lid = digitsOnly(jidA);
      phone = digitsOnly(jidB);
    } else if (!jidA.endsWith('@lid') && jidB.endsWith('@lid')) {
      phone = digitsOnly(jidA);
      lid = digitsOnly(jidB);
    }
    if (!lid || !phone) return false;
    let changed = false;
    const prevPhone = this.contacts.lidToPhone[lid];
    if (prevPhone && prevPhone !== phone) {
      const oldSet = this.phoneToLids.get(prevPhone);
      if (oldSet) {
        oldSet.delete(lid);
        if (oldSet.size === 0) this.phoneToLids.delete(prevPhone);
      }
      if (this.contacts.phoneToLid[prevPhone] === lid) {
        delete this.contacts.phoneToLid[prevPhone];
        changed = true;
      }
    }
    this._indexLidPhone(lid, phone);
    if (prevPhone !== phone) {
      this.contacts.lidToPhone[lid] = phone;
      changed = true;
    }
    const prevLid = this.contacts.phoneToLid[phone];
    if (!prevLid || this.contacts.lidToPhone[prevLid] !== phone) {
      this.contacts.phoneToLid[phone] = lid;
      changed = true;
    }
    return changed;
  }

  rememberContact(info = {}) {
    const id = info.id || '';
    const lid = info.lid || (id.endsWith('@lid') ? id : '');
    const phoneJid = info.phoneNumber
      ? `${digitsOnly(info.phoneNumber)}@s.whatsapp.net`
      : (id && !id.endsWith('@lid') ? id : '');
    const altJid = info.altJid || '';
    const target = isPersonalJid(phoneJid) ? phoneJid : (isPersonalJid(id) ? id : '');
    if (!target || this.isOwn(target) || this.isOwn(lid)) return false;

    let changed = false;
    if (lid && phoneJid) changed = this.linkPair(lid, phoneJid) || changed;
    if (id && altJid) changed = this.linkPair(id, altJid) || changed;

    const bestName = String(info.verifiedName || info.name || info.notify || '').trim();
    if (bestName) {
      if (isPersonalJid(id)) changed = this._storeName(id, bestName) || changed;
      if (isPersonalJid(lid)) changed = this._storeName(lid, bestName) || changed;
      if (isPersonalJid(phoneJid)) changed = this._storeName(phoneJid, bestName) || changed;
    }
    if (changed) this.scheduleSaveContacts();
    return this.maybeAutoEnableContact(target, altJid || lid, bestName);
  }

  maybeAutoEnableContact(chatId, altChatId = '', explicitName = '') {
    if (AUTO_TRANSLATE_CONTACTS.length === 0) return false;
    if (!isPersonalJid(chatId) || this.isOwn(chatId) || this.isOwn(altChatId)) return false;
    const found = this.getSettings(chatId, altChatId);
    const digitsSet = new Set(found.aliases.map(digitsOnly).filter(Boolean));
    for (const [k, v] of Object.entries(this.chatSettings)) {
      if (isGroupJid(k)) continue;
      if (digitsSet.has(digitsOnly(k)) && v && v.manualOff) return false;
    }
    const name = explicitName || this.getBestName(found.aliases, found.settings?.label || '');
    if (!matchesAutoContact(name)) return false;

    const targetLang = normalizeLang(AUTO_TRANSLATE_LANG);
    const cur = found.settings;
    if (cur && cur.enabled && cur.targetLang === targetLang && cur.autoRule === 'env') {
      if (name && cur.label !== name) {
        this.upsertSetting(chatId, altChatId, { label: name });
      }
      return false;
    }
    this.upsertSetting(chatId, altChatId, {
      enabled: true,
      targetLang: cur?.enabled ? normalizeLang(cur.targetLang) : targetLang,
      tts: Boolean(cur?.tts),
      label: name,
      autoRule: 'env',
      manualOff: false,
    });
    this.log(`${ts()} INFO [auto] Включён перевод по правилу AUTO_TRANSLATE_CONTACTS`);
    return true;
  }

  upsertSetting(chatId, altChatId, patch) {
    const found = this.getSettings(chatId, altChatId);
    const writeKey = found.key || found.canonical;
    const prev = found.settings || { enabled: false, targetLang: 'en', tts: false };
    const next = { ...prev, ...patch };
    next.targetLang = normalizeLang(next.targetLang);
    next.enabled = Boolean(next.enabled);
    next.tts = Boolean(next.tts);
    if (next.enabled) next.manualOff = false;
    else if (patch.manualOff !== undefined) next.manualOff = Boolean(patch.manualOff);

    // Синхронизируем дубликаты алиасов, чтобы @lid и @s.whatsapp.net не расходились.
    if (!isGroupJid(writeKey)) {
      const digitsSet = new Set(found.aliases.map(digitsOnly).filter(Boolean));
      for (const k of Object.keys(this.chatSettings)) {
        if (k !== writeKey && !isGroupJid(k) && digitsSet.has(digitsOnly(k))) {
          this.chatSettings[k] = { ...next };
        }
      }
    }
    this.chatSettings[writeKey] = next;
    this.saveSettings();
    return { key: writeKey, settings: next };
  }

  addByPhone(phoneRaw, label = '', targetLang = 'en') {
    const digits = stripInvisible(phoneRaw).replace(/\D/g, '');
    if (digits.length < 7 || digits.length > 15) {
      const err = new RangeError('Для нового номера введите 7–15 цифр с кодом страны (например +1555…), а для поиска существующего чата — строку поиска выше');
      err.statusCode = 400;
      throw err;
    }
    const jid = `${digits}@s.whatsapp.net`;
    const cleanLabel = stripInvisible(label).trim().slice(0, 60);
    if (cleanLabel) {
      this._storeName(jid, cleanLabel);
      this.scheduleSaveContacts();
    }
    const prevFound = this.getSettings(jid);
    const patch = {
      enabled: true,
      targetLang: normalizeLang(targetLang),
      manualOff: false,
    };
    if (!prevFound.settings) patch.tts = false;
    if (cleanLabel) patch.label = cleanLabel;
    const res = this.upsertSetting(jid, '', patch);
    return { chatKey: makeChatKey(res.key), maskedId: uiPhoneMask(res.key), jid, settings: res.settings };
  }

  toggleByKey(chatKey, patch = {}) {
    const jid = this.keyToJid.get(chatKey);
    if (!jid) {
      const err = new RangeError('Чат не найден — обновите список');
      err.statusCode = 404;
      throw err;
    }
    const found = this.getSettings(jid);
    const update = {};
    if (typeof patch.enabled === 'boolean') {
      update.enabled = patch.enabled;
      update.manualOff = !patch.enabled;
    }
    if (typeof patch.tts === 'boolean') {
      update.tts = patch.tts;
    }
    if (typeof patch.targetLang === 'string') {
      update.targetLang = normalizeLang(patch.targetLang);
    }
    if (!found.settings && update.enabled === undefined) {
      update.enabled = false;
    }
    const res = this.upsertSetting(jid, '', update);
    return { chatKey: makeChatKey(res.key), jid: res.key, settings: res.settings };
  }

  _rebuildKeyIndex() {
    this.keyToJid.clear();
    for (const jid of Object.keys(this.chatSettings)) {
      this.keyToJid.set(makeChatKey(jid), jid);
    }
    for (const bucket of Object.keys(this.contacts.names)) {
      const jid = bucket.startsWith('lid:')
        ? `${bucket.slice(4)}@lid`
        : bucket.startsWith('p:')
          ? `${bucket.slice(2)}@s.whatsapp.net`
          : '';
      if (jid) this.keyToJid.set(makeChatKey(jid), jid);
    }
    for (const phone of Object.keys(this.contacts.phoneToLid)) {
      const d = digitsOnly(phone);
      if (d) this.keyToJid.set(makeChatKey(`${d}@s.whatsapp.net`), `${d}@s.whatsapp.net`);
    }
    for (const lid of Object.keys(this.contacts.lidToPhone)) {
      const d = digitsOnly(lid);
      if (d) this.keyToJid.set(makeChatKey(`${d}@lid`), `${d}@lid`);
    }
  }

  listChatsForUi(query = '') {
    this._rebuildKeyIndex();
    const seenGroups = new Set();
    const items = [];
    const itemAliases = new Map();

    const consider = (rawJid, setting) => {
      if (!isSupportedChatJid(rawJid)) return;
      if (isPersonalJid(rawJid) && this.isOwn(rawJid) && !setting?.allowSelf) return;
      if (isGroupJid(rawJid)) {
        const gid = `g:${digitsOnly(rawJid)}`;
        if (seenGroups.has(gid)) return;
        seenGroups.add(gid);
        const key = makeChatKey(rawJid);
        this.keyToJid.set(key, rawJid);
        const mask = displayMask(rawJid);
        const label = setting?.label || '';
        items.push({
          chatKey: key,
          displayName: label || mask,
          maskedId: mask,
          hasName: Boolean(label),
          enabled: Boolean(setting?.enabled),
          targetLang: normalizeLang(setting?.targetLang || 'en'),
          tts: Boolean(setting?.tts),
          isAutoContact: false,
          manualOff: Boolean(setting?.manualOff),
        });
        itemAliases.set(key, [rawJid]);
        return;
      }
      const resolved = this.resolveAliases(rawJid);
      const groupId = resolved.aliases
        .map((j) => `${j.endsWith('@lid') ? 'l' : 'p'}:${digitsOnly(j)}`)
        .sort()
        .join('|');
      if (seenGroups.has(groupId)) return;
      seenGroups.add(groupId);

      const canonical = setting ? rawJid : resolved.canonical;
      const key = makeChatKey(canonical);
      this.keyToJid.set(key, canonical);
      const name = this.getBestName(resolved.aliases, setting?.label || '');
      const isAutoContact = matchesAutoContact(name) || setting?.autoRule === 'env';
      const bestPhoneJid = resolved.aliases.find((j) => !j.endsWith('@lid')) || '';
      const maskedId = uiPhoneMask(bestPhoneJid || canonical);
      items.push({
        chatKey: key,
        displayName: name || maskedId,
        maskedId,
        hasName: Boolean(name),
        enabled: Boolean(setting?.enabled),
        targetLang: normalizeLang(setting?.targetLang || 'en'),
        tts: Boolean(setting?.tts),
        isAutoContact,
        manualOff: Boolean(setting?.manualOff),
      });
      itemAliases.set(key, resolved.aliases);
    };

    for (const [jid, s] of Object.entries(this.chatSettings)) {
      consider(jid, s);
    }
    for (const bucket of Object.keys(this.contacts.names)) {
      const jid = bucket.startsWith('lid:')
        ? `${bucket.slice(4)}@lid`
        : bucket.startsWith('p:')
          ? `${bucket.slice(2)}@s.whatsapp.net`
          : '';
      if (!jid) continue;
      const found = this.getSettings(jid);
      consider(found.key || jid, found.settings);
    }
    for (const phone of Object.keys(this.contacts.phoneToLid)) {
      const d = digitsOnly(phone);
      if (!d) continue;
      const jid = `${d}@s.whatsapp.net`;
      const found = this.getSettings(jid);
      consider(found.key || jid, found.settings);
    }
    for (const lid of Object.keys(this.contacts.lidToPhone)) {
      const d = digitsOnly(lid);
      if (!d) continue;
      const jid = `${d}@lid`;
      const found = this.getSettings(jid);
      consider(found.key || jid, found.settings);
    }

    items.sort((a, b) => {
      if (a.isAutoContact !== b.isAutoContact) return a.isAutoContact ? -1 : 1;
      if (a.enabled !== b.enabled) return a.enabled ? -1 : 1;
      if (a.hasName !== b.hasName) return a.hasName ? -1 : 1;
      return a.displayName.localeCompare(b.displayName, 'ru');
    });

    const qNorm = cleanCmdText(query);
    const qDigits = qNorm.replace(/\D/g, '');
    const qDigitsTrimZero = qDigits.replace(/^0+/, '');

    const filtered = !qNorm ? items : items.filter((item) => {
      if ((item.displayName || '').toLowerCase().includes(qNorm)) return true;
      if ((item.maskedId || '').toLowerCase().includes(qNorm)) return true;
      const aliases = itemAliases.get(item.chatKey) || [];
      if (qDigits.length >= 2) {
        if (aliases.some((j) => digitsOnly(j).includes(qDigits))) return true;
      }
      if (qDigitsTrimZero.length >= 4) {
        if (aliases.some((j) => !j.endsWith('@lid') && digitsOnly(j).includes(qDigitsTrimZero))) return true;
      }
      return false;
    });

    const autoMatches = items.filter((i) => i.isAutoContact);
    return {
      chats: filtered.slice(0, 200),
      totalMatched: filtered.length,
      totalKnown: items.length,
      totalEnabled: items.filter((i) => i.enabled).length,
      autoRule: {
        configured: AUTO_TRANSLATE_CONTACTS.length > 0,
        targetLang: normalizeLang(AUTO_TRANSLATE_LANG),
        matchedCount: autoMatches.length,
        enabledCount: autoMatches.filter((i) => i.enabled).length,
      },
    };
  }
}

// === ДВИЖОК МАРШРУТИЗАЦИИ СООБЩЕНИЙ ===
function createMessageEngine({
  store,
  translateFn = translateText,
  transcribeFn = transcribeAudio,
  downloadFn = downloadMediaMessage,
  generateAudioFn = generateAudio,
  getConnectedSinceSec = () => 0,
  getCutoffSec = null,
  log = (m) => console.log(m),
} = {}) {
  const botMessageIds = new BoundedIdSet();
  const processedMsgIds = new BoundedIdSet();
  const sentProtoCache = new Map();
  const recentlyTranslated = new Map();
  const chatQueues = new Map();

  function cacheMessage(id, message) {
    if (!id || !message) return;
    if (sentProtoCache.has(id)) sentProtoCache.delete(id);
    sentProtoCache.set(id, message);
    while (sentProtoCache.size > 500) {
      const oldest = sentProtoCache.keys().next().value;
      sentProtoCache.delete(oldest);
    }
  }

  function getCachedMessage(id) {
    return id ? sentProtoCache.get(id) : undefined;
  }

  function isDuplicate(chatKey, text) {
    const hash = crypto.createHash('sha1').update(String(text || '')).digest('hex');
    const key = `${chatKey}:${hash}`;
    const now = Date.now();
    if (recentlyTranslated.has(key) && now - recentlyTranslated.get(key) < 30_000) {
      return true;
    }
    recentlyTranslated.set(key, now);
    if (recentlyTranslated.size > 150) {
      for (const [k, v] of recentlyTranslated) {
        if (now - v > 60_000) recentlyTranslated.delete(k);
      }
    }
    return false;
  }

  async function sendBotMessage(sock, chatId, content, options) {
    if (content?.edit?.id) botMessageIds.add(content.edit.id);
    const sent = await sock.sendMessage(chatId, content, options);
    if (sent?.key?.id) {
      botMessageIds.add(sent.key.id);
      if (sent.message) cacheMessage(sent.key.id, sent.message);
    }
    return sent;
  }

  function formatLabeled(emoji, tag, body) {
    const clean = String(body || '').trim();
    if (clean.includes('\n') || clean.length > 80) {
      return `${emoji} *[${tag}]:*\n${clean}`;
    }
    return `${emoji} [${tag}]: ${clean}`;
  }

  function trimSingleLineDot(translation, sourceText) {
    const out = String(translation || '').trim();
    if (!out || out.includes('\n')) return out;
    if (String(sourceText || '').trim().endsWith('.')) return out;
    return out.replace(/\.$/, '');
  }

  async function speakTranslation(sock, chatId, translation) {
    try {
      const plain = tgFormat.stripForTts(translation);
      if (!plain) return;
      const audioPath = await generateAudioFn(plain, MY_LANG);
      const audioBuffer = fs.readFileSync(audioPath);
      await sendBotMessage(sock, chatId, { audio: audioBuffer, mimetype: 'audio/mp4', ptt: true });
      try { fs.unlinkSync(audioPath); } catch (_) {}
    } catch (ttsErr) {
      log(`  [tts] Ошибка озвучки: ${ttsErr.message}`);
    }
  }

  async function handleCommand(sock, msg, body, resolvedAlt = '') {
    const chatId = msg.key.remoteJid;
    const altChatId = store.sanitizePeerAlt(chatId, resolvedAlt || msg.key.remoteJidAlt || msg.key.participantAlt || msg.key.senderPn || '', Boolean(msg?.key?.fromMe));
    const parsed = parseCommand(body);
    if (!parsed) return false;

    if (parsed.type === 'translate_unknown') {
      await sendBotMessage(sock, chatId, {
        text: '⚠️ Не удалось распознать язык. Примеры: #translate en (или *translate английский), #translate id (индонезийский), #translate th (тайский), #translate zh (китайский)',
      }, { quoted: msg });
      log(`${ts()} INFO [cmd] Неизвестный язык в команде (${displayMask(chatId)})`);
      return true;
    }

    if (parsed.type === 'translate') {
      const lang = parsed.lang;
      const patch = { enabled: true, targetLang: lang, tts: false, manualOff: false };
      if (isPersonalJid(chatId) && store.isOwn(chatId)) patch.allowSelf = true;
      store.upsertSetting(chatId, altChatId, patch);
      await sendBotMessage(sock, chatId, {
        text: `🌐 Translator ON\n→ Your messages will be translated to: ${lang}\n→ Incoming messages → Russian\n\nCommands: #stop, #tts on, #status`,
      }, { quoted: msg });
      log(`[+] Переводчик ВКЛ (${displayMask(chatId)}, →${lang})`);
      return true;
    }

    if (parsed.type === 'stop') {
      store.upsertSetting(chatId, altChatId, { enabled: false, manualOff: true });
      await sendBotMessage(sock, chatId, { text: '🔴 Translator OFF' }, { quoted: msg });
      log(`[-] Переводчик ВЫКЛ (${displayMask(chatId)})`);
      return true;
    }

    if (parsed.type === 'tts') {
      store.upsertSetting(chatId, altChatId, { tts: parsed.enable });
      await sendBotMessage(sock, chatId, {
        text: parsed.enable ? '🔊 TTS ON — переводы будут озвучиваться' : '🔇 TTS OFF',
      }, { quoted: msg });
      return true;
    }

    if (parsed.type === 'status') {
      const { settings: s } = store.getSettings(chatId, altChatId);
      if (s && s.enabled) {
        await sendBotMessage(sock, chatId, {
          text: `🌐 Translator: ON\n🎯 Target lang: ${s.targetLang}\n🔊 TTS: ${s.tts ? 'ON' : 'OFF'}`,
        }, { quoted: msg });
      } else {
        await sendBotMessage(sock, chatId, {
          text: '🔴 Translator: OFF\nSend #translate to enable',
        }, { quoted: msg });
      }
      return true;
    }

    if (parsed.type === 'unknown_hash') {
      log(`${ts()} INFO [cmd] Неизвестная #-команда (${displayMask(chatId)})`);
    }
    return false;
  }

  async function processIncoming(sock, msg, settings) {
    const chatId = msg.key.remoteJid;
    let text = extractText(msg);
    let detectedLang = '';
    const audioMedia = getAudioMedia(msg);

    if (audioMedia) {
      const tmpFile = path.join(os.tmpdir(), `wa_audio_${Date.now()}_${Math.random().toString(36).slice(2, 6)}.${mediaExt(msg)}`);
      try {
        const buffer = await downloadFn(msg, 'buffer', {}, { reuploadRequest: sock.updateMediaMessage });
        fs.writeFileSync(tmpFile, buffer);
        log(`[<<] Аудио (${displayMask(chatId)}), транскрибация...`);
        const result = await transcribeFn(tmpFile, mediaSeconds(msg));
        text = result.text;
        detectedLang = result.lang;
        if (!text || !text.trim()) {
          log('  [!] Пустая транскрипция, пропускаем');
          return;
        }
      } finally {
        try { fs.unlinkSync(tmpFile); } catch (_) {}
      }
    }

    if (!text || !text.trim()) return;
    if (!detectedLang) detectedLang = detectLanguage(text);
    if (detectedLang === 'none') return;
    detectedLang = langCodeFromLlm(detectedLang) || detectedLang;

    if (detectedLang !== MY_LANG && detectedLang !== 'unknown') {
      const tr = await translateFn(text, detectedLang, MY_LANG, { tag: audioMedia ? 'in_audio' : 'in_text', cleanSource: Boolean(audioMedia) });
      if (!tr) return;
      const translation = tr.text;
      const lang = langCodeFromLlm(tr.detectedLang) || detectedLang;
      const cleanOrig = (tr.formattedSource && String(tr.formattedSource).trim()) || tgFormat.cleanFormattedText(text);
      const replyText = audioMedia
        ? `${formatLabeled('📝', lang.toUpperCase(), cleanOrig)}\n\n${formatLabeled('🌐', 'RU', translation)}`
        : formatLabeled('🌐', 'RU', translation);
      await sendBotMessage(sock, chatId, { text: replyText }, { quoted: msg });
      log(`[<<] Перевод входящего (${lang}→ru, ${translation.length} симв.)`);
      if (settings.tts) await speakTranslation(sock, chatId, translation);
    } else if (detectedLang === 'unknown') {
      const tr = await translateFn(text, 'auto', MY_LANG, { tag: audioMedia ? 'in_audio' : 'in_text', cleanSource: Boolean(audioMedia) });
      if (!tr) return;
      const translation = tr.text;
      const actualLang = langCodeFromLlm(tr.detectedLang) || 'auto';
      if (actualLang === MY_LANG) {
        log(`[<<] ${audioMedia ? 'Голосовое' : 'Текст'} на русском — перевод не нужен`);
        return;
      }
      const cleanOrig = (tr.formattedSource && String(tr.formattedSource).trim()) || tgFormat.cleanFormattedText(text);
      const replyText = audioMedia
        ? `${formatLabeled('📝', actualLang.toUpperCase(), cleanOrig)}\n\n${formatLabeled('🌐', 'RU', translation)}`
        : formatLabeled('🌐', 'RU', translation);
      await sendBotMessage(sock, chatId, { text: replyText }, { quoted: msg });
      log(`[<<] Перевод (${actualLang}→ru, ${translation.length} симв.)`);
      if (settings.tts) await speakTranslation(sock, chatId, translation);
    }
  }

  async function processOutgoing(sock, msg, settings) {
    const chatId = msg.key.remoteJid;
    const text = extractText(msg);
    const audioMedia = getAudioMedia(msg);

    if (text && (text.startsWith('🌐') || text.startsWith('📝') || text.startsWith('🔴') || text.startsWith('🔊') || text.startsWith('🔇'))) return;

    if (audioMedia) {
      const tmpFile = path.join(os.tmpdir(), `wa_my_audio_${Date.now()}_${Math.random().toString(36).slice(2, 6)}.${mediaExt(msg)}`);
      try {
        const buffer = await downloadFn(msg, 'buffer', {}, { reuploadRequest: sock.updateMediaMessage });
        fs.writeFileSync(tmpFile, buffer);
        log('[>>] Моё аудио, транскрибация...');
        const result = await transcribeFn(tmpFile, mediaSeconds(msg));
        if (result.text && result.text.trim()) {
          const tr = await translateFn(result.text, 'auto', settings.targetLang, { tag: 'out_audio' });
          if (!tr) return;
          const translation = trimSingleLineDot(tr.text, result.text);
          const outText = translation.startsWith('```') ? `🌐\n${translation}` : `🌐 ${translation}`;
          await sendBotMessage(sock, chatId, { text: outText });
          log(`[>>] Моё аудио (${langCodeFromLlm(tr.detectedLang) || 'auto'}→${settings.targetLang}, ${translation.length} симв.)`);
        }
      } finally {
        try { fs.unlinkSync(tmpFile); } catch (_) {}
      }
      return;
    }

    if (text && text.trim() && detectLanguage(text) === MY_LANG) {
      const tr = await translateFn(text, 'ru', settings.targetLang, { tag: 'out_text' });
      if (!tr) return;
      const translation = trimSingleLineDot(tr.text, text);
      try {
        await sendBotMessage(sock, chatId, { text: translation, edit: msg.key });
        log(`[>>] EDIT (ru→${settings.targetLang}, ${translation.length} симв.)`);
      } catch (_) {
        const outText = translation.startsWith('```') ? `🌐\n${translation}` : `🌐 ${translation}`;
        await sendBotMessage(sock, chatId, { text: outText });
        log(`[>>] Мой текст (ru→${settings.targetLang}, fallback, ${translation.length} симв.)`);
      }
    }
  }

  function enqueue(queueKey, task) {
    let entry = chatQueues.get(queueKey);
    if (!entry) {
      entry = { tail: Promise.resolve(), depth: 0 };
      chatQueues.set(queueKey, entry);
    }
    if (entry.depth >= MAX_CHAT_QUEUE_DEPTH) {
      log(`${ts()} WARN [queue] Очередь чата переполнена (${MAX_CHAT_QUEUE_DEPTH}) — пропуск лишнего сообщения`);
      return entry.tail;
    }
    entry.depth += 1;
    const run = entry.tail.then(task).catch((err) => {
      console.error(`${ts()} ERROR [!] Ошибка обработки: ${err.status || ''} ${err.message}`);
    }).finally(() => {
      entry.depth -= 1;
      if (entry.depth === 0 && chatQueues.get(queueKey) === entry) {
        chatQueues.delete(queueKey);
      }
    });
    entry.tail = run;
    return run;
  }

  function scheduleMessage(sock, msg, initialAlt, text) {
    const chatId = msg.key.remoteJid;
    const dispatch = (altChatId) => {
      if (text && isCommandText(text) && msg.key.fromMe) {
        const resolved = store.resolveAliases(chatId, altChatId);
        return enqueue(`${resolved.canonical}:cmd`, () => handleCommand(sock, msg, text, altChatId));
      }

      const found = store.getSettings(chatId, altChatId);
      const settings = found.settings;
      if (!settings || !settings.enabled) return null;
      if (text && isDuplicate(found.canonical, text)) {
        log(`  [skip] Дубль (${displayMask(chatId)})`);
        return null;
      }

      const queueKey = `${found.canonical}:${msg.key.fromMe ? 'out' : 'in'}`;
      return enqueue(queueKey, async () => {
        if (msg.key.fromMe) {
          await processOutgoing(sock, msg, settings);
        } else {
          await processIncoming(sock, msg, settings);
        }
      });
    };

    const needsPnLookup = chatId.endsWith('@lid')
      && !initialAlt
      && !store.contacts.lidToPhone[digitsOnly(chatId)]
      && typeof sock?.signalRepository?.lidMapping?.getPNForLID === 'function';

    if (!needsPnLookup) {
      return dispatch(initialAlt);
    }

    let lookupPromise;
    try {
      lookupPromise = Promise.resolve(sock.signalRepository.lidMapping.getPNForLID(chatId));
    } catch (_) {
      return dispatch('');
    }
    return lookupPromise
      .then((pn) => {
        const pnDigits = digitsOnly(String(pn || ''));
        if (pnDigits) {
          const pnJid = `${pnDigits}@s.whatsapp.net`;
          store.rememberContact({ id: pnJid, lid: chatId, altJid: chatId });
          return dispatch(pnJid);
        }
        return dispatch('');
      })
      .catch(() => dispatch(''));
  }

  function handleMessages(sock, messages, type = 'notify') {
    if (type !== 'notify' && type !== 'append') return [];
    const promises = [];
    const cutoffSec = typeof getCutoffSec === 'function'
      ? (getCutoffSec() || 0)
      : (getConnectedSinceSec() ? (getConnectedSinceSec() - 20) : 0);

    for (const msg of messages || []) {
      const chatId = msg?.key?.remoteJid;
      if (!isSupportedChatJid(chatId)) continue;

      const rawAlt = msg?.key?.remoteJidAlt || msg?.key?.participantAlt || msg?.key?.senderPn || '';
      const safeAlt = store.sanitizePeerAlt(chatId, rawAlt, Boolean(msg?.key?.fromMe));

      // Всегда обновляем связку @lid ↔ телефон и имя собеседника (даже для старой истории).
      if (isPersonalJid(chatId)) {
        store.rememberContact({
          id: chatId,
          altJid: safeAlt,
          notify: !msg.key.fromMe ? msg.pushName : '',
        });
      }

      const msgId = msg.key.id;
      const content = unwrapMessage(msg.message);
      const msgTs = extractMsgTimestampSec(msg);
      const isOld = (cutoffSec > 0 && msgTs > 0 && msgTs < cutoffSec) || (type === 'append' && (!cutoffSec || msgTs < cutoffSec));
      if (!isOld && (!msgId || (!botMessageIds.has(msgId) && !processedMsgIds.has(msgId)))) {
        const contentKeys = content ? Object.keys(content).filter((k) => k !== 'messageContextInfo') : [];
        const kind = contentKeys[0] || (msg?.messageStubType ? `stub:${msg.messageStubType}` : 'empty');
        log(`${ts()} INFO [rx] type=${type} chat=${displayMask(chatId)} fromMe=${Boolean(msg?.key?.fromMe)} kind=${kind} ts=${msgTs}`);
      }
      if (!content) {
        if (msg?.messageStubType === 2) {
          log(`${ts()} WARN [decrypt] Пакет CIPHERTEXT (${displayMask(chatId)}, fromMe=${Boolean(msg?.key?.fromMe)}) — жду повтор от телефона`);
        }
        continue;
      }

      if (!msgId || botMessageIds.has(msgId) || processedMsgIds.has(msgId)) continue;
      if (isOld) continue;

      processedMsgIds.add(msgId);
      if (msg.message) cacheMessage(msgId, msg.message);

      const text = extractText(msg);
      const p = scheduleMessage(sock, msg, safeAlt, text);
      if (p) promises.push(p);
    }
    return promises;
  }

  return {
    handleMessages,
    sendBotMessage,
    getCachedMessage,
    botMessageIds,
    processedMsgIds,
    sentProtoCache,
    chatQueues,
  };
}

// === ЛОКАЛЬНЫЙ HTTP API (СТРОГО 127.0.0.1) ===
function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
  });
  res.end(body);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        const err = new RangeError('Слишком большой запрос');
        err.statusCode = 413;
        reject(err);
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (chunks.length === 0) return resolve({});
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
      } catch (_) {
        const err = new RangeError('Некорректный JSON');
        err.statusCode = 400;
        reject(err);
      }
    });
    req.on('error', reject);
  });
}

function makeSafeEqual(a, b) {
  const ha = crypto.createHash('sha256').update(String(a || '')).digest();
  const hb = crypto.createHash('sha256').update(String(b || '')).digest();
  return crypto.timingSafeEqual(ha, hb);
}

function createControlServer({
  pairing,
  store,
  bindHost = UI_BIND,
  port = UI_PORT,
  uiUser = UI_AUTH_USER,
  uiPassword = UI_AUTH_PASS,
  onResolveJid = () => {},
}) {
  if (bindHost !== '127.0.0.1' && bindHost !== '::1') {
    throw new RangeError('Отказ запуска HTTP API вне loopback (разрешены только 127.0.0.1 и ::1)');
  }
  const authEnabled = Boolean(uiPassword);
  const authSecret = authEnabled ? crypto.randomBytes(32) : null;
  const expectedToken = authEnabled
    ? crypto.createHmac('sha256', authSecret).update(`${uiUser}:${uiPassword}`).digest('hex')
    : '';
  const isAuthorized = (req) => {
    if (!authEnabled) return true;
    const hdr = String(req.headers.authorization || '');
    if (hdr.startsWith('Basic ')) {
      try {
        const decoded = Buffer.from(hdr.slice(6), 'base64').toString('utf8');
        const idx = decoded.indexOf(':');
        if (idx >= 0) {
          const u = decoded.slice(0, idx);
          const p = decoded.slice(idx + 1);
          if (makeSafeEqual(u, uiUser) && makeSafeEqual(p, uiPassword)) return true;
        }
      } catch (_) {}
    }
    const cookieHdr = String(req.headers.cookie || '');
    for (const part of cookieHdr.split(';')) {
      const [k, ...v] = part.trim().split('=');
      if (k === UI_AUTH_COOKIE && makeSafeEqual(v.join('='), expectedToken)) return true;
    }
    return false;
  };

  const server = http.createServer(async (req, res) => {
    const parsedUrl = new URL(req.url || '/', 'http://127.0.0.1');
    const urlPath = parsedUrl.pathname;
    try {
      if (urlPath !== '/health' && !isAuthorized(req)) {
        res.writeHead(401, {
          'WWW-Authenticate': 'Basic realm="WhatsApp AI Translator"',
          'Content-Type': 'application/json; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        return res.end(JSON.stringify({ ok: false, error: 'unauthorized' }));
      }
      const setAuthCookie = authEnabled && String(req.headers.authorization || '').startsWith('Basic ')
        ? { 'Set-Cookie': `${UI_AUTH_COOKIE}=${expectedToken}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200` }
        : {};
      if (req.method === 'GET' || req.method === 'HEAD') {
        if (urlPath === '/api/status') {
          const q = (parsedUrl.searchParams.get('q') || '').trim().slice(0, 80);
          const p = pairing.getPublicStatus();
          const list = store.listChatsForUi(q);
          return sendJson(res, 200, {
            ...p,
            autoRule: list.autoRule,
            totalEnabled: list.totalEnabled,
            totalMatched: list.totalMatched,
            totalKnown: list.totalKnown,
            chats: list.chats,
            models: {
              translate: TRANSLATE_MODEL,
              fallback: TRANSLATE_FALLBACK_MODEL,
              reasoningEffort: LLM_REASONING_EFFORT || null,
              fallbackReasoningEffort: LLM_FALLBACK_REASONING_EFFORT || null,
              stt: STT_MODEL,
            },
          });
        }
        if (urlPath === '/health') {
          return sendJson(res, 200, { ok: true, state: pairing.state });
        }
        if (urlPath === '/' || urlPath === '/index.html') {
          if (!fs.existsSync(UI_FILE)) return sendJson(res, 404, { error: 'ui_missing' });
          const html = fs.readFileSync(UI_FILE);
          res.writeHead(200, {
            'Content-Type': 'text/html; charset=utf-8',
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
            ...setAuthCookie,
          });
          return res.end(req.method === 'HEAD' ? undefined : html);
        }
        if (urlPath.startsWith('/fonts/')) {
          const name = path.basename(urlPath);
          if (!ALLOWED_FONTS.has(name)) return sendJson(res, 404, { error: 'not_found' });
          const full = path.join(FONTS_DIR, name);
          if (!fs.existsSync(full)) return sendJson(res, 404, { error: 'not_found' });
          const font = fs.readFileSync(full);
          res.writeHead(200, { 'Content-Type': 'font/woff2', 'Cache-Control': 'public, max-age=604800' });
          return res.end(req.method === 'HEAD' ? undefined : font);
        }
        return sendJson(res, 404, { error: 'not_found' });
      }

      if (req.method === 'POST' && urlPath.startsWith('/api/')) {
        if (req.headers['x-wa-action'] !== '1') {
          return sendJson(res, 403, { error: 'missing_action_header' });
        }
        const body = await readJsonBody(req);

        if (urlPath === '/api/pair/start') {
          const st = await pairing.startPairing();
          return sendJson(res, 200, { ok: true, ...st });
        }
        if (urlPath === '/api/pair/stop') {
          const st = pairing.stopPairing('stopped_by_user');
          return sendJson(res, 200, { ok: true, ...st });
        }
        if (urlPath === '/api/pair/switch') {
          const st = await pairing.switchAccount();
          return sendJson(res, 200, { ok: true, ...st });
        }
        if (urlPath === '/api/pair/disconnect') {
          const st = await pairing.disconnectAccount('disconnected_by_user');
          return sendJson(res, 200, { ok: true, ...st });
        }
        if (urlPath === '/api/chats/toggle') {
          const out = store.toggleByKey(String(body.chatKey || ''), body);
          if (out.jid) onResolveJid(out.jid);
          const q = String(body.query || '').trim().slice(0, 80);
          const list = store.listChatsForUi(q);
          return sendJson(res, 200, {
            ok: true,
            updated: { chatKey: out.chatKey, settings: out.settings },
            totalEnabled: list.totalEnabled,
            totalMatched: list.totalMatched,
            totalKnown: list.totalKnown,
            autoRule: list.autoRule,
            chats: list.chats,
          });
        }
        if (urlPath === '/api/chats/add') {
          const out = store.addByPhone(body.phone, body.name, body.targetLang);
          if (out.jid) onResolveJid(out.jid);
          const q = String(body.query || '').trim().slice(0, 80);
          const list = store.listChatsForUi(q);
          return sendJson(res, 200, {
            ok: true,
            added: { chatKey: out.chatKey, maskedId: out.maskedId, settings: out.settings },
            totalEnabled: list.totalEnabled,
            totalMatched: list.totalMatched,
            totalKnown: list.totalKnown,
            autoRule: list.autoRule,
            chats: list.chats,
          });
        }
        return sendJson(res, 404, { error: 'not_found' });
      }

      return sendJson(res, 405, { error: 'method_not_allowed' });
    } catch (err) {
      const code = err && Number.isInteger(err.statusCode) ? err.statusCode : 500;
      return sendJson(res, code, { ok: false, error: err && err.message ? String(err.message) : 'internal' });
    }
  });

  server.keepAliveTimeout = 15_000;
  server.headersTimeout = 20_000;
  server.listen(Number(port), bindHost);
  return server;
}

// === ЗАПУСК СЕРВИСА ===
function startService() {
  if (!OPENAI_API_KEY) {
    console.error(`${ts()} ERROR OPENAI_API_KEY не задан в .env`);
    process.exit(1);
  }
  if (!ASSEMBLYAI_KEY) {
    console.log(`${ts()} WARN ASSEMBLYAI_KEY не задан в .env — резервное распознавание речи (AssemblyAI) отключено`);
  }

  console.log('=== SergD WhatsApp AI Translator (Baileys v2.6, autonomous QR + tg-format + reasoning_effort) ===');
  console.log(`${ts()} INFO [gpt] Основная: ${TRANSLATE_MODEL} (effort=${LLM_REASONING_EFFORT || 'default'}), запасная: ${TRANSLATE_FALLBACK_MODEL || 'none'} (effort=${LLM_FALLBACK_REASONING_EFFORT || 'default'})`);
  const store = new ChatStore();
  store.load();

  let pairing;
  let currentSock = null;
  const engine = createMessageEngine({
    store,
    getConnectedSinceSec: () => pairing?.connectedSinceSec || 0,
    getCutoffSec: () => (pairing ? pairing.getMessageCutoffSec() : 0),
  });

  function resolveLiveLidPair(jid) {
    if (!currentSock || !jid || typeof jid !== 'string') return;
    const mapper = currentSock.signalRepository?.lidMapping;
    if (!mapper) return;
    try {
      if (jid.endsWith('@lid') && typeof mapper.getPNForLID === 'function') {
        Promise.resolve(mapper.getPNForLID(jid))
          .then((pn) => {
            const d = digitsOnly(String(pn || ''));
            if (d && store.linkPair(jid, `${d}@s.whatsapp.net`)) store.scheduleSaveContacts();
          })
          .catch(() => {});
      } else if (!jid.endsWith('@lid') && typeof mapper.getLIDForPN === 'function') {
        Promise.resolve(mapper.getLIDForPN(jid))
          .then((lid) => {
            const d = digitsOnly(String(lid || ''));
            if (d && store.linkPair(`${d}@lid`, jid)) store.scheduleSaveContacts();
          })
          .catch(() => {});
      }
    } catch (_) {}
  }

  let cachedWaVersion = null;
  async function getWaVersion() {
    if (!cachedWaVersion) {
      const { version, isLatest } = await fetchLatestBaileysVersion();
      cachedWaVersion = version;
      console.log(`${ts()} INFO [pairing] Baileys WA Web v${version.join('.')} (latest: ${isLatest})`);
    }
    return cachedWaVersion;
  }

  pairing = new PairingController({
    authDir: AUTH_DIR,
    DisconnectReason,
    renderQr: (qr) => QRCode.toDataURL(qr, {
      errorCorrectionLevel: 'M',
      margin: 2,
      width: 320,
      color: { dark: '#0C0C0D', light: '#FFFFFF' },
    }),
    createSocket: async ({ qrTimeout, onConnectionUpdate }) => {
      fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 });
      const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
      const version = await getWaVersion();

      const sock = makeWASocket({
        version,
        auth: state,
        qrTimeout,
        logger: makeSafeBaileysLogger(),
        browser: ['Translator', 'Chrome', '1.0.0'],
        markOnlineOnConnect: false,
        syncFullHistory: false,
        getMessage: async (key) => engine.getCachedMessage(key?.id) || undefined,
      });

      sock.ev.on('creds.update', () => {
        Promise.resolve(saveCreds()).catch(() => {});
      });
      sock.ev.on('connection.update', onConnectionUpdate);

      sock.ev.on('messaging-history.set', ({ contacts, chats }) => {
        for (const c of contacts || []) {
          store.rememberContact(c);
        }
        for (const ch of chats || []) {
          store.rememberContact({ id: ch.id, name: ch.name || ch.conversationName || '' });
        }
      });
      sock.ev.on('contacts.upsert', (contacts) => {
        for (const c of contacts || []) store.rememberContact(c);
      });
      sock.ev.on('contacts.update', (updates) => {
        for (const c of updates || []) store.rememberContact(c);
      });
      sock.ev.on('chats.upsert', (chats) => {
        for (const ch of chats || []) store.rememberContact({ id: ch.id, name: ch.name || '' });
      });
      sock.ev.on('chats.update', (updates) => {
        for (const ch of updates || []) {
          if (ch.id && ch.name) store.rememberContact({ id: ch.id, name: ch.name });
        }
      });
      sock.ev.on('lid-mapping.update', (payload) => {
        const list = Array.isArray(payload) ? payload : [payload];
        for (const item of list) {
          if (!item) continue;
          const lidDigits = digitsOnly(String(item.lid || ''));
          const pnDigits = digitsOnly(String(item.pn || ''));
          if (lidDigits && pnDigits) {
            store.rememberContact({
              id: `${pnDigits}@s.whatsapp.net`,
              lid: `${lidDigits}@lid`,
              altJid: `${lidDigits}@lid`,
            });
          }
        }
      });
      sock.ev.on('messages.upsert', ({ messages, type }) => {
        engine.handleMessages(sock, messages, type);
      });
      return sock;
    },
    onConnected: (sock) => {
      currentSock = sock;
      store.setOwnUser(sock.user?.id, sock.user?.lid);
      engine.botMessageIds.clear();
      store.importAuthLidMappings(AUTH_DIR);
      // Перепроверяем сохранённые контакты по AUTO_TRANSLATE_CONTACTS (если задано).
      if (AUTO_TRANSLATE_CONTACTS.length > 0) {
        for (const bucket of Object.keys(store.contacts.names)) {
          const jid = bucket.startsWith('lid:')
            ? `${bucket.slice(4)}@lid`
            : bucket.startsWith('p:')
              ? `${bucket.slice(2)}@s.whatsapp.net`
              : '';
          if (jid) store.maybeAutoEnableContact(jid, '', store.contacts.names[bucket]);
        }
      }
    },
    onUnlinked: () => {
      currentSock = null;
      store.setOwnUser('', '');
      engine.sentProtoCache.clear();
      engine.processedMsgIds.clear();
      engine.botMessageIds.clear();
      store.flushContacts();
    },
  });

  const server = createControlServer({ pairing, store, bindHost: UI_BIND, port: UI_PORT, onResolveJid: resolveLiveLidPair });
  server.on('listening', () => {
    console.log(`${ts()} INFO [ui] Локальный API слушает http://${UI_BIND}:${UI_PORT}`);
  });
  server.on('error', (err) => {
    console.error(`${ts()} ERROR [ui] Не удалось занять ${UI_BIND}:${UI_PORT}: ${err.code || err.message}`);
    process.exit(1);
  });

  const gracefulStop = (sig) => {
    console.log(`${ts()} INFO [svc] Получен ${sig} — сохраняю состояние и завершаю работу`);
    store.flushContacts();
    try { pairing.shutdown(); } catch (_) {}
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 2_000).unref();
  };
  process.on('SIGTERM', () => gracefulStop('SIGTERM'));
  process.on('SIGINT', () => gracefulStop('SIGINT'));
  process.on('unhandledRejection', (err) => {
    console.error(`${ts()} ERROR [svc] Необработанный сбой обещания: ${err && err.name ? err.name : 'unknown'}`);
  });

  pairing.boot().catch(() => {
    console.log(`${ts()} WARN [pairing] Ошибка холодного старта — остаюсь в ожидании`);
  });
}

if (require.main === module) {
  startService();
}

module.exports = {
  parseAutoContacts,
  matchesAutoContact,
  isGroupJid,
  isSupportedChatJid,
  detectLanguage,
  resolveLangInput,
  parseCommand,
  isCommandText,
  sanitizeLogFragment,
  normalizeLang,
  langCodeFromLlm,
  unwrapMessage,
  extractText,
  getAudioMedia,
  mediaExt,
  displayMask,
  ChatStore,
  createMessageEngine,
  createControlServer,
  BoundedIdSet,
  envReasoningEffort,
  chatCreateWithFallback,
  translateText,
  isValidFormattedSource,
};
