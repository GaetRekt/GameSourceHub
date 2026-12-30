/* GameSourceHub 0.1.308 — presentation helpers, no business logic.
   1. Native file inputs get a French button and the chosen file name.
   2. Status messages that start with an emoji (✅ ❌ ⚠️ ⏳ …) get a coloured dot instead.
   3. 0.1.397: counts are written in plain French — « 13 source(s) » becomes « 13 sources »,
      « 1 fichier(s) sélectionné(s) » becomes « 1 fichier sélectionné » — a status emoji left
      inside a sentence is dropped, and a one-sentence caption loses its final period.
      Logs (<pre>, job log), code, form values and data are never rewritten. */
(() => {
  'use strict';
  const STATES = [
    [/^\s*(?:✅|✔️|✓)️?\s*/u, 'ok'],
    [/^\s*(?:❌|⛔|✖️|✕)️?\s*/u, 'error'],
    [/^\s*(?:⚠️|⚠)️?\s*/u, 'warn'],
    [/^\s*(?:⏳|⌛|🔄)️?\s*/u, 'busy'],
    [/^\s*(?:🆕|ℹ️|❔|🧹|📦|🔒)️?\s*/u, 'info'],
  ];
  // Result panels are <pre id="…-result">: decorated; real logs and code are not.
  const SKIP = 'code, textarea, script, style, #job-log, .gsh-ca-detail-raw';
  const RESULT_PRE = 'pre[id$="-result"]';

  function decorate(el) {
    if (!el || el.nodeType !== 1 || el.closest(SKIP)) return;
    if (el.closest('pre') && !el.closest(RESULT_PRE)) return;
    const first = el.firstChild;
    if (!first || first.nodeType !== 3) return;
    if (el.dataset.dsClean !== undefined && first.nodeValue === el.dataset.dsClean) return;
    for (const [re, state] of STATES) {
      if (re.test(first.nodeValue)) {
        const clean = first.nodeValue.replace(re, '');
        el.dataset.dsClean = clean;
        el.dataset.dsState = state;
        first.nodeValue = clean;
        return;
      }
    }
    // New text without a status prefix: drop a stale dot.
    if (el.dataset.dsState) { delete el.dataset.dsState; delete el.dataset.dsClean; }
  }

  // The plain-count rule (« 13 source(s) » → « 13 sources ») lives in i18n.js (window.gshPlain),
  // shared with the translation; a page without i18n.js keeps the text as it is.
  const plain = (text, before) => (typeof window.gshPlain === 'function' ? window.gshPlain(text, before) : text);
  const INLINE_EMOJI = /\s*(?:✅|✔️|❌|⛔|⚠️|⚠|⏳|⌛|🔄|🆕|ℹ️|🧹|📦|🔒)\ufe0f?/gu;
  const CAPTION = 'small, .muted, .small, .gsh-ca-muted, .source-status, .publish-files span, figcaption';

  function readable(node) {
    const el = node.parentElement;
    if (!el || el.closest(SKIP)) return;
    if (el.closest('pre') && !el.closest(RESULT_PRE)) return;
    let text = node.nodeValue;
    if (!text || text.length > 4000) return;
    const before = node.previousSibling ? node.previousSibling.textContent : '';
    text = plain(text, before);
    if (INLINE_EMOJI.test(text)) text = text.replace(INLINE_EMOJI, '');
    INLINE_EMOJI.lastIndex = 0;
    if (node === el.lastChild && text.length <= 140 && /[^.…]\.\s*$/u.test(text) && !/[.!?…:]\s+\S/u.test(text) && el.matches(CAPTION)) {
      text = text.replace(/\.\s*$/u, '');
    }
    if (text !== node.nodeValue) node.nodeValue = text;
  }

  function readableIn(root) {
    if (root.nodeType === 3) { readable(root); return; }
    if (root.nodeType !== 1) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) readable(node);
  }

  let fileNames = 0;
  function enhanceFile(input) {
    if (input.dataset.dsFile) return;
    input.dataset.dsFile = '1';
    // 0.1.445: inside the field's own <label>, the box is a <span> (no label in a label: the
    // name was read twice); the outer label still opens the picker. The field keeps its own
    // name, and the chosen file is its description.
    const outer = input.closest('label');
    const box = document.createElement(outer ? 'span' : 'label');
    box.className = 'ds-file';
    const btn = document.createElement('span');
    btn.className = 'ds-file-button button-link';
    btn.textContent = input.multiple ? 'Choisir des fichiers' : 'Choisir un fichier';
    if (outer) btn.setAttribute('aria-hidden', 'true');
    const name = document.createElement('span');
    name.className = 'ds-file-name';
    name.id = 'ds-file-name-' + (++fileNames);
    name.setAttribute('aria-hidden', 'true');
    name.textContent = 'Aucun fichier sélectionné';
    input.setAttribute('aria-describedby', [input.getAttribute('aria-describedby'), name.id].filter(Boolean).join(' '));
    input.parentNode.insertBefore(box, input);
    box.append(input, btn, name);
    input.addEventListener('change', () => {
      const files = [...(input.files || [])];
      box.classList.toggle('has-file', files.length > 0);
      name.textContent = files.length ? files.map(f => f.name).join(', ') : 'Aucun fichier sélectionné';
    });
  }

  function scan(root) {
    if (!root || root.nodeType !== 1) return;
    if (root.matches?.('input[type=file]')) enhanceFile(root);
    root.querySelectorAll?.('input[type=file]').forEach(enhanceFile);
    decorate(root);
    root.querySelectorAll?.('[id$="-result"],[id$="-status"],[id$="-out"],.result,.status-line,.gsh-ca-sync,small,p,div,span,b,strong').forEach(decorate);
    readableIn(root);
  }

  let queued = new Set(), scheduled = false;
  function flush() {
    scheduled = false;
    const items = [...queued]; queued = new Set();
    items.forEach(n => {
      if (!n.isConnected) return;
      if (n.nodeType === 3) { decorate(n.parentElement); readable(n); } else scan(n);
    });
  }
  const observer = new MutationObserver(records => {
    for (const r of records) {
      if (r.type === 'characterData') queued.add(r.target);
      else r.addedNodes.forEach(n => queued.add(n));
      if (r.type === 'childList' && r.target.nodeType === 1) queued.add(r.target.firstChild || r.target);
    }
    if (!scheduled) { scheduled = true; requestAnimationFrame(flush); }
  });

  function start() {
    scan(document.body);
    observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})();
