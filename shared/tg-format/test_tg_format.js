'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const tgFormat = require('./tg_format');

test('SKILL.md parsing and 5s throttled mtime hot-reload', () => {
  const prev = process.env.TG_FORMAT_SKILL_PATH;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tgfmt-js-'));
  const file = path.join(dir, 'SKILL.md');
  try {
    fs.writeFileSync(
      file,
      'абзац — **2–3 строки (до ~240 знаков)**, целевой объём — **до 900–1 500 знаков**, ' +
      'максимум — **~2 000 знаков**. вставк от **~600–700 знаков**. ставь **1–2** подходящих. ' +
      'Без приветствия (3008) и без извинений (2715). # Заголовки > Цитаты | a | b |',
    );
    process.env.TG_FORMAT_SKILL_PATH = file;
    const logs = [];
    const s1 = tgFormat.getSpec({ force: true, now: 1000, log: (m) => logs.push(m) });
    assert.equal(s1.paragraphLines, '2–3');
    assert.equal(s1.paragraphChars, 240);
    assert.equal(s1.cardThreshold, 600);
    assert.equal(s1.emojiRange, '1–2');
    assert.equal(logs.length, 1);

    fs.writeFileSync(
      file,
      'абзац — **1–2 строки (до ~180 знаков)**, целевой объём — **до 700–1 100 знаков**, ' +
      'максимум — **~1 500 знаков**. вставк от **~500–600 знаков**. ставь **0–1** подходящих.',
    );
    const st = fs.statSync(file);
    fs.utimesSync(file, st.atime, new Date(st.mtimeMs + 2000));
    const throttled = tgFormat.getSpec({ now: 3000, log: (m) => logs.push(m) });
    assert.equal(throttled.sha12, s1.sha12);
    assert.equal(logs.length, 1);

    const s2 = tgFormat.getSpec({ now: 7000, log: (m) => logs.push(m) });
    assert.notEqual(s2.sha12, s1.sha12);
    assert.equal(s2.paragraphLines, '1–2');
    assert.equal(s2.paragraphChars, 180);
    assert.equal(s2.cardThreshold, 500);
    assert.equal(logs.length, 2);

    const rules = tgFormat.buildTranslationRules({ emojis: true });
    assert.ok(rules.includes(s2.sha12));
    assert.ok(rules.includes('~180'));
    assert.ok(rules.includes('~500'));
    assert.ok(rules.includes('~80 chars'));
    assert.ok(rules.includes('Line 1 (mandatory)'));
    assert.ok(rules.includes('3008'));
  } finally {
    if (prev === undefined) delete process.env.TG_FORMAT_SKILL_PATH;
    else process.env.TG_FORMAT_SKILL_PATH = prev;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('renderWhatsApp and stripForTts handle Bohol rental, links, dunders, and fences', () => {
  const sample =
    '# Заголовок\n' +
    '> Цитата <tag> & __init__\n' +
    'См. https://example.com/__init__.py и my__var и [сайт](https://x.ru/a).\n' +
    '```\n**не жирный** <a&b>\n```';
  const wa = tgFormat.renderWhatsApp(sample);
  assert.ok(wa.includes('*Заголовок*'));
  assert.ok(wa.includes('```\nЦитата <tag> & __init__\n```'));
  assert.ok(wa.includes('https://example.com/__init__.py'));
  assert.ok(wa.includes('my__var'));
  assert.ok(wa.includes('сайт (https://x.ru/a)'));
  assert.ok(wa.includes('```\n**не жирный** <a&b>\n```'));

  const bohol =
    '**When will I be able to pick up the car?**\n\n' +
    'Not now, only **tonight** — right?\n\n' +
    '1. What exact time can I get in?\n' +
    '2. Where exactly? 🚗';
  assert.equal(
    tgFormat.renderWhatsApp(bohol),
    '*When will I be able to pick up the car?*\n\nNot now, only *tonight* — right?\n\n1. What exact time can I get in?\n2. Where exactly? 🚗',
  );
  assert.equal(
    tgFormat.stripForTts(bohol),
    'When will I be able to pick up the car?\n\nNot now, only tonight — right?\n\n1. What exact time can I get in?\n2. Where exactly? 🚗',
  );
  assert.equal(
    tgFormat.stripForTts('*Важно* и __деталь__ на [сайте](https://x.ru)'),
    'Важно и деталь на сайте',
  );
  assert.equal(
    tgFormat.renderWhatsApp('<b>Важно</b>\n\n<i>Деталь</i>'),
    '*Важно*\n\n_Деталь_',
  );
  // Regression tests for reviewer blockers 2a/2b/2c & 3:
  assert.equal(tgFormat.renderWhatsApp('<b>a &amp; b</b>'), '*a & b*');
  assert.equal(tgFormat.renderWhatsApp('<b>run `ls`</b>'), '*run `ls`*');
  assert.equal(tgFormat.renderWhatsApp('**run `ls`**'), '*run `ls`*');
  assert.equal(tgFormat.renderWhatsApp('<b>Important: </b>text'), '*Important:* text');
  assert.equal(tgFormat.renderWhatsApp('<pre>a &lt; b &amp; c</pre>'), '```\na < b & c\n```');
  assert.equal(
    tgFormat.renderWhatsApp('__Bohol__, __Grab__, <i>world</i>, __init__'),
    '_Bohol_, _Grab_, _world_, __init__',
  );
  assert.equal(
    tgFormat.stripForTts('__Bohol__ **run `ls`** __init__'),
    'Bohol run ls __init__',
  );
  // Regression tests for WhatsApp multiline formatting and leading '* ' bullets:
  assert.equal(
    tgFormat.renderWhatsApp('**line 1\nline 2**'),
    '*line 1*\n*line 2*',
  );
  assert.equal(
    tgFormat.renderWhatsApp('* bullet with **bold**'),
    '- bullet with *bold*',
  );
});

test('v1.3 mobile rhythm splitter, abbreviations, bold spans, and cleanSource rules', () => {
  const wall =
    "I wouldn't have flown to Bali otherwise; some friends are nearby, and there'll be photos—dozens of them. " +
    "Then on the 11th, we'll go to Jakarta to extend the documents and get the Indonesian paperwork sorted out. " +
    'We also need to get a one-year visa for Russia. ' +
    'That seems to be everything. ' +
    "Oh, and after that, I don't know where I'm going.";
  const split = tgFormat.cleanFormattedText(wall);
  const blocks = split.split('\n\n');
  assert.ok(blocks.length >= 3);
  for (const b of blocks) assert.ok(b.length <= 240, `block too long: ${b.length}`);
  assert.equal(split.replace(/\n\n/g, ' '), wall);

  const abbr =
    'Встретимся в г. Москва, ул. Ленина, д. 5. ' +
    'Адрес на карте [очень длинная ссылка](https://example.com/a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p/q/r/s/t/u/v/w/x/y/z) и ' +
    '**Bold one. Bold two.** Следующее предложение длинное, чтобы точно перевалить за двести сорок символов и проверить разбиение на мобильном экране. ' +
    'Jl. Raya 10. Next line stays intact and concise.';
  const cleanedAbbr = tgFormat.cleanFormattedText(abbr);
  assert.ok(cleanedAbbr.includes('г. Москва, ул. Ленина, д. 5.'));
  assert.ok(cleanedAbbr.includes('**Bold one. Bold two.**'));
  assert.ok(cleanedAbbr.includes('Jl. Raya 10. Next line stays intact'));

  const rules = tgFormat.buildTranslationRules({ emojis: true, cleanSource: true });
  assert.ok(rules.includes('formatted_source'));
  assert.ok(rules.includes('routes, stages, dates, steps'));
});
