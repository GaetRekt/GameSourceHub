/* GameSourceHub console languages (0.1.409).
 *
 * The console is written in French. In English the text the page shows is translated in the
 * browser from a dictionary (static/i18n_en.js, plus the strings of the installed extensions),
 * including the text added later by scripts. The language is the one chosen with the FR/EN
 * switch, else the browser's (which follows the system's): French when it is French, English
 * otherwise. Game titles, logs and other data are never translated.
 */
(function () {
  'use strict';
  const KEY = 'gsh-lang';
  function chosen() {
    try { const v = localStorage.getItem(KEY); if (v === 'fr' || v === 'en') return v; } catch (e) { /* private mode */ }
    const first = (navigator.languages && navigator.languages[0]) || navigator.language || 'en';
    return /^fr\b/i.test(first) ? 'fr' : 'en';
  }
  const lang = chosen();
  window.gshLang = lang;
  document.documentElement.lang = lang;

  const DICT = Object.assign({}, window.GSH_I18N_EN || {});
  const PATTERNS = [];
  function addPatterns(list) {
    for (const [source, target] of list || []) {
      try { PATTERNS.push([new RegExp('^' + source + '$'), target]); } catch (e) { /* ignore a bad pattern */ }
    }
  }
  addPatterns(window.GSH_I18N_EN_PATTERNS);
  const NUM = /\d[\d   .,]*\d|\d/g;
  const LETTERS = /[A-Za-zÀ-ÿ]/;
  const UNITS = { o: 'B', Kio: 'KiB', Mio: 'MiB', Gio: 'GiB', Tio: 'TiB' };
  const UNIT = /(\d) (o|Kio|Mio|Gio|Tio)(?![\p{L}\d])/gu;
  // EN-06: a half translation is refused when the part left over still reads as French.
  const FRENCHISH = /[éèêàùçâîôûœ]|\b(?:le|la|les|des|du|de|un|une|et|ou|pour|avec|sans|sur|dans|par|au|aux|ce|cette|en)\b/i;

  // EN-05: « mot(s) », « jeu(x) », « local(aux) » written after a number become plain words
  // (« 13 source(s) » → « 13 sources »). Shared with ui_polish.js through window.gshPlain.
  const MARK = /(\p{L}+)\((s|x|es|aux)\)/gu;
  const HAS_MARK = /\p{L}\((?:s|x|es|aux)\)/u;
  const NUMBERS = /\d[\d\u00a0\u202f ]*(?:[.,]\d+)?/g;
  const NUMBERS_EN = /\d[\d,]*(?:\.\d+)?/g;
  function lastNumber(text) {
    const english = globalThis.gshLang === 'en';
    const found = String(text || '').match(english ? NUMBERS_EN : NUMBERS);
    if (!found) return null;
    const raw = found[found.length - 1].replace(/[\u00a0\u202f ]/g, '');
    // In English the scripts write "1,234.5" (see below), in French "1 234,5".
    const value = Number(english ? raw.replace(/,/g, '') : raw.replace(',', '.'));
    return Number.isFinite(value) ? value : null;
  }
  // The number that governs a word is the last one written before it, in the same text or
  // in the element just before (« <b>3</b> fichier(s) »). Without a number, nothing changes:
  // « URL http(s) » and « Intervalle (s) » stay as they are.
  function plain(text, before) {
    if (!HAS_MARK.test(text)) return text;
    return text.replace(MARK, (whole, word, mark, offset) => {
      let count = lastNumber(text.slice(0, offset));
      if (count === null) count = lastNumber(before);
      if (count === null) return whole;
      const many = Math.abs(count) >= 2;
      if (mark === 'aux') return many ? word.replace(/al$/u, 'aux') : word;
      return many ? word + mark : word;
    });
  }
  window.gshPlain = plain;

  function lookup(core) {
    if (Object.prototype.hasOwnProperty.call(DICT, core)) return DICT[core];
    const nums = core.match(NUM);
    if (nums) {
      const key = core.replace(NUM, '#');
      if (Object.prototype.hasOwnProperty.call(DICT, key)) {
        let i = 0;
        return DICT[key].replace(/#/g, () => (i < nums.length ? nums[i++] : '#'));
      }
    }
    return undefined;
  }
  function translateCore(core, depth) {
    let out = lookup(core);
    if (out !== undefined) return out;
    if (HAS_MARK.test(core)) {
      out = lookup(plain(core, ''));
      if (out !== undefined) return out;
    }
    // The console drops the final period of short help texts; dictionaries may have it or not.
    if (core.endsWith('.')) {
      out = lookup(core.slice(0, -1));
      if (out !== undefined) return out.endsWith('.') ? out : out + '.';
    } else {
      out = lookup(core + '.');
      if (out !== undefined) return out.replace(/\.$/, '');
    }
    if (depth > 2) return undefined;
    // « ⚠️ texte », « ✅ texte » : the sign stays, the text after it is looked up.
    const sign = core.match(/^([^\p{L}\p{N}«“"'(\[#]+) (.+)$/u);
    if (sign) {
      const t = translateCore(sign[2], depth + 1);
      if (t !== undefined) return sign[1] + ' ' + t;
    }
    for (const [re, target] of PATTERNS) {
      const m = core.match(re);
      if (m) {
        return target.replace(/\$(\d)/g, (_, n) => {
          const part = m[Number(n)] || '';
          const t = translateCore(part.trim(), depth + 1);
          return t === undefined ? part : t;
        });
      }
    }
    // EN-04 (after the patterns, which may hold the sign themselves): « Libellé : », « Question ? » : the sign stays, the words before it are looked up.
    const punct = core.match(/^(.+?)\s*([:?!])$/);
    if (punct) {
      const t = translateCore(punct[1], depth + 1);
      if (t !== undefined) return t + punct[2];
    }
    // « a · b · c » : each part on its own (numbers, statuses, short labels).
    for (const sep of [' · ', ' — ', ' : ']) {
      if (core.includes(sep)) {
        const parts = core.split(sep);
        // After « : » comes a value (a server message, a name): it may stay as it is.
        let changed = false, french = false;
        const done = parts.map(p => { const t = translateCore(p.trim(), depth + 1); if (t !== undefined) { changed = true; return t; } if (sep !== ' : ' && FRENCHISH.test(p)) french = true; return p; });
        if (changed && !french) return done.join(sep === ' : ' ? ': ' : sep);
      }
    }
    // « 12 fichier(s) supprimé(s). », « Valeur invalide pour chemin » : a known phrase of two
    // words or more next to a value (a number, a name), which stays as it is. One known word
    // is not enough: titles and names would get half translated.
    const words = core.split(' ');
    if (words.length > 2 && words.length <= 40) {
      for (let i = 1; i < words.length - 1; i++) {
        const known = lookup(words.slice(i).join(' '));
        if (known !== undefined) {
          const left = words.slice(0, i).join(' '), t = translateCore(left, depth + 1);
          if (t === undefined && FRENCHISH.test(left)) continue;
          return (t === undefined ? left : t) + ' ' + known;
        }
      }
      for (let i = words.length - 1; i > 1; i--) {
        const known = lookup(words.slice(0, i).join(' '));
        if (known !== undefined) {
          const right = words.slice(i).join(' '), t = translateCore(right, depth + 1);
          if (t === undefined && FRENCHISH.test(right)) continue;
          return known + ' ' + (t === undefined ? right : t);
        }
      }
    }
    return undefined;
  }
  function trUncached(text) {
    if (lang !== 'en' || !text || !LETTERS.test(text)) return text;
    // A text made of several lines (status blocks) is translated line by line.
    if (/\n/.test(text.trim())) return text.split('\n').map(tr).join('\n');
    const core = text.replace(/\s+/g, ' ').trim();
    let out = translateCore(core, 0);
    out = out === undefined ? core : out;
    // EN-04: English has no space before « : ; ? ! ».
    out = out.replace(/(\S)[ \u00a0\u202f]([:;?!])(?=\s|$)/g, '$1$2');
    // Sizes are written in French units (« 1,2 Gio ») by the scripts.
    out = out.replace(UNIT, (_, d, u) => d + ' ' + UNITS[u]);
    // EN-12: a French decimal comma left before a unit, and « 12 % », written the English way.
    out = out.replace(/(\d),(\d)(?=\s?(?:(?:B|KiB|MiB|GiB|TiB|s)\b|%))/g, '$1.$2').replace(/(\d)[ \u00a0\u202f]%/g, '$1%');
    if (out === core) return text;
    const lead = text.match(/^\s*/)[0], trail = text.match(/\s*$/)[0];
    return lead + out + trail;
  }
  // UIPERF-02: the same texts come back on every refresh; their translation is kept.
  const MEMO = new Map();
  function tr(text) {
    if (lang !== 'en' || !text) return text;
    let out = MEMO.get(text);
    if (out === undefined) {
      out = trUncached(text);
      if (MEMO.size > 5000) MEMO.clear();
      MEMO.set(text, out);
    }
    return out;
  }
  window.gshT = tr;

  const ATTRS = ['placeholder', 'title', 'aria-label', 'alt'];
  // Game titles and other data are marked translate="no" (or data-no-i18n) by the scripts.
  const SKIP = 'script,style,code,pre,textarea,[data-no-i18n],[translate="no"]';
  function translateNode(node) {
    if (lang !== 'en' || !node) return;
    if (node.nodeType === 3) {
      const parent = node.parentElement;
      if (!parent || parent.closest(SKIP)) return;
      const t = tr(node.nodeValue);
      if (t !== node.nodeValue) node.nodeValue = t;
      return;
    }
    if (node.nodeType !== 1 || node.closest(SKIP)) return;
    for (const a of ATTRS) {
      const v = node.getAttribute(a);
      if (v) { const t = tr(v); if (t !== v) node.setAttribute(a, t); }
    }
    if (node.tagName === 'INPUT' && (node.type === 'button' || node.type === 'submit') && node.value) {
      const t = tr(node.value); if (t !== node.value) node.value = t;
    }
    for (const child of Array.from(node.childNodes)) translateNode(child);
  }
  window.gshTranslate = translateNode;

  function addDictionary(extra) {
    if (!extra) return;
    // EN-09: an extension adds its own strings; it never replaces the console's.
    for (const [k, v] of Object.entries(extra.strings || {})) if (!Object.prototype.hasOwnProperty.call(DICT, k)) DICT[k] = v;
    addPatterns(extra.patterns);
    MEMO.clear();
    if (lang === 'en' && document.body) translateNode(document.body);
  }
  window.gshAddTranslations = addDictionary;

  function switcher() {
    const box = document.getElementById('language-switch');
    if (!box) return;
    box.querySelectorAll('button[data-lang]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.lang === lang));
      button.addEventListener('click', () => {
        try { localStorage.setItem(KEY, button.dataset.lang); } catch (e) { /* ignore */ }
        location.reload();
      });
    });
  }

  function start() {
    switcher();
    if (lang !== 'en') return;
    document.title = tr(document.title);
    translateNode(document.body);
    new MutationObserver(records => {
      for (const r of records) {
        if (r.type === 'childList') r.addedNodes.forEach(translateNode);
        else translateNode(r.target);
      }
    }).observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRS.concat(['value']) });
    // Strings of the installed source extensions (their settings, help, descriptions).
    fetch('/api/source-packages/translations?lang=en', { headers: { Accept: 'application/json' } })
      .then(r => (r.ok ? r.json() : null)).then(addDictionary).catch(() => {});
  }
  if (lang === 'en') {
    // Numbers and dates are written for French readers by the scripts (« 1 234,5 », « 30/11/2026 ») ;
    // in English the same calls give « 1,234.5 ».
    const english = l => ((typeof l === 'string' && /^fr\b/i.test(l)) || (Array.isArray(l) && l.some(x => /^fr\b/i.test(x)))) ? 'en-GB' : l;
    const numberLocale = Number.prototype.toLocaleString;
    Number.prototype.toLocaleString = function (l, o) { return numberLocale.call(this, english(l), o); };
    for (const m of ['toLocaleString', 'toLocaleDateString', 'toLocaleTimeString']) {
      const native = Date.prototype[m];
      Date.prototype[m] = function (l, o) { return native.call(this, english(l), o); };
    }
    const confirmNative = window.confirm.bind(window), alertNative = window.alert.bind(window);
    window.confirm = message => confirmNative(tr(String(message)));
    window.alert = message => alertNative(tr(String(message)));
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
