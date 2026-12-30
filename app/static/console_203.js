/* GameSourceHub 0.1.203 — local-only editing safeguards and guided settings.
   No network requests, no storage of tokens, no additional polling. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const sourceBaseline = new Map();
  let sourcesReady = false, sourcesLoadedAt = 0;
  let publisherBaseline = null, publisherLoadedAt = 0;
  let federationBaseline = null;
  let updateBaseline = null;
  let scheduleBaseline = null, scheduleTouched = false, maintenanceBaseline = null, maintenanceLoadedAt = 0;
  const maintenanceFields = ['maint-retention','maint-cleanup-hours','maint-guard-enabled','maint-drop','maint-min-items'];
  const scheduleFields = () => [...document.querySelectorAll('.schedule-editor input:not([type="hidden"]),.schedule-editor select,.schedule-editor textarea')];
  const dirtySchedule = () => scheduleBaseline !== null && capture(scheduleFields()) !== scheduleBaseline;
  const dirtyMaintenance = () => maintenanceBaseline !== null && fieldCapture(maintenanceFields) !== maintenanceBaseline;
  const publisherFields = [
    'pub-kind','pub-base','pub-owner','pub-repo','pub-branch','pub-prefix','pub-token',
    'resolver-advertise-enabled','resolver-public-url','resolver-policy',
    'media-advertise-enabled','media-same-url','media-public-url','media-max-age',
    'media-max-cache-gib','media-optimize-images','media-webp-quality'
  ];
  const updateFields = ['update-repo-url','update-channel','update-token'];
  // NAV-10: the global Cloudflare solver of the Sources page; the IGDB rankings of the catalogue settings.
  const cloudflareFields = ['cf-solver-mode','cf-solver-url'];
  const discoverFields = ['discover-provider-enabled','discover-refresh-hours'];
  let cloudflareBaseline = null, discoverBaseline = null;
  const dirtyCloudflare = () => cloudflareBaseline !== null && fieldCapture(cloudflareFields) !== cloudflareBaseline;
  const dirtyDiscover = () => discoverBaseline !== null && fieldCapture(discoverFields) !== discoverBaseline;

  const read = el => el.type === 'checkbox' ? !!el.checked : el.value;
  const capture = els => JSON.stringify(els.filter(el => el && !el.disabled).map(el => [el.id || el.dataset.key || '', read(el)]));
  const fieldCapture = ids => capture(ids.map($));
  const sourceCard = slug => [...document.querySelectorAll('[data-plugin]')].find(el => el.dataset.plugin === slug);
  const sourceFields = card => card ? [...card.querySelectorAll('input.enabled,[data-key],[data-clear-secret]')] : [];
  const snapshotSource = slug => capture(sourceFields(sourceCard(slug)));
  const dirtySources = () => [...sourceBaseline.keys()].filter(slug => snapshotSource(slug) !== sourceBaseline.get(slug));
  const dirtyPublisher = () => publisherBaseline !== null && fieldCapture(publisherFields) !== publisherBaseline;
  const dirtyFederation = () => federationBaseline !== null && ($('gamedeck-federation-lines')?.value ?? '') !== federationBaseline;
  const dirtyUpdate = () => updateBaseline !== null && fieldCapture(updateFields) !== updateBaseline;
  const dirtyCount = () => dirtySources().length + Number(dirtyPublisher()) + Number(dirtyFederation()) + Number(dirtyUpdate()) + Number(dirtySchedule()) + Number(dirtyMaintenance()) + Number(dirtyCloudflare()) + Number(dirtyDiscover());
  const navTo = id => document.querySelector(`#primary-navigation button[data-tab="${id}"]`)?.click();

  function toast(message, tone = 'info') {
    let stack = $('ux-toast-stack');
    if (!stack) {
      stack = document.createElement('div'); stack.id = 'ux-toast-stack';
      stack.setAttribute('aria-live', 'polite'); stack.className = 'ux-toast-stack';
      document.body.append(stack);
    }
    const item = document.createElement('div');
    item.className = `ux-toast ux-toast-${['success','error','info'].includes(tone) ? tone : 'info'}`;
    // 0.1.445: the tone carries the state, so a leading status emoji is dropped.
    message = String(message || '').replace(/^\s*(?:✅|✔️|❌|⛔|⚠️|⚠|⏳|ℹ️)\ufe0f?\s*/u, '');
    if (tone === 'error') {
      // An error stays until it is closed and is announced at once (role=alert).
      item.setAttribute('role', 'alert');
      const body = document.createElement('span'); body.className = 'ux-toast-text'; body.textContent = message;
      const close = document.createElement('button');
      close.type = 'button'; close.className = 'ux-toast-close'; close.textContent = 'Fermer';
      close.addEventListener('click', () => item.remove());
      item.append(body, close);
      stack.append(item);
      return;
    }
    item.textContent = message;
    stack.append(item);
    setTimeout(() => item.remove(), 4500);
  }
  function refreshSource(slug) {
    const card = sourceCard(slug);
    if (!card) return;
    const modified = sourceBaseline.has(slug) && snapshotSource(slug) !== sourceBaseline.get(slug);
    card.classList.toggle('ux-is-dirty', !!modified);
    const status = card.querySelector('.source-save-indicator');
    if (status) status.textContent = modified ? 'Modifications non enregistrées' : 'Configuration à jour';
    const save = card.querySelector('[data-source-save]');
    if (save) save.disabled = !modified;
    const reset = card.querySelector('.source-reset-button');
    if (reset) reset.hidden = !modified;
  }
  function refreshDirty() {
    for (const slug of sourceBaseline.keys()) refreshSource(slug);
    const num = dirtyCount(), banner = $('ux-unsaved-button');
    if (banner) {
      banner.hidden = num === 0;
      banner.textContent = `${num} modification${num > 1 ? 's' : ''} non enregistrée${num > 1 ? 's' : ''}`;
    }
    $('publisher')?.classList.toggle('ux-is-dirty', dirtyPublisher());
    $('gamedeck-federation-settings')?.classList.toggle('ux-is-dirty', dirtyFederation());
    $('self-update')?.classList.toggle('ux-is-dirty', dirtyUpdate());
    const sch = $('ux-schedule-status'); if(sch) sch.textContent = dirtySchedule() ? '● Planification modifiée — pense à enregistrer' : 'Aucune modification en attente';
    const maint = $('ux-maintenance-status'); if(maint) maint.textContent = dirtyMaintenance() ? '● Réglages de maintenance non enregistrés' : 'Aucune modification en attente';
    $('cf-solver-card')?.classList.toggle('ux-is-dirty', dirtyCloudflare());
    $('discover-provider-settings')?.classList.toggle('ux-is-dirty', dirtyDiscover());
    refreshPublishGuide();
  }

  function beforeReloadSources({force = false} = {}) {
    if (!sourcesReady) return true;
    const edits = dirtySources();
    if (edits.length) {
      if (!force) { const status = $('sources-status'); if (status) status.textContent = `${edits.length} source(s) avec changements en attente : chargement conservé.`; return false; }
      if (!confirm(`Tu as ${edits.length} configuration(s) de source non enregistrée(s). Les remplacer par les valeurs du serveur ?`)) return false;
    }
    // Avoid re-rendering every source card on routine tab switches.
    return force || Date.now() - sourcesLoadedAt > 120000;
  }
  function afterSourcesLoaded() {
    sourceBaseline.clear();
    for (const card of document.querySelectorAll('[data-plugin]')) sourceBaseline.set(card.dataset.plugin, snapshotSource(card.dataset.plugin));
    sourcesReady = true;
    sourcesLoadedAt = Date.now();
    if (!scheduleTouched) afterScheduleLoaded();
    document.querySelectorAll('#sources input[type="password"][data-secret="1"]').forEach(addRevealControl);
    refreshDirty();
  }
  function afterSourceSaved(slug, submitted) {
    const card = sourceCard(slug);
    if (!card) return;
    if (submitted === snapshotSource(slug)) {
      // Clear typed passwords after a successful save; they remain server-side only.
      card.querySelectorAll('[data-clear-secret]').forEach(el => { el.checked = false; });
      card.querySelectorAll('[data-key][data-secret="1"]').forEach(el => {
        if (el.value) { el.value = ''; el.placeholder = '•••••••• — enregistré côté serveur'; }
        if (el.type === 'text') { el.type = 'password'; const button = el.nextElementSibling; if (button?.classList.contains('ux-reveal-secret')) { button.textContent = 'Afficher'; button.setAttribute('aria-pressed','false'); } }
      });
      sourceBaseline.set(slug, snapshotSource(slug));
    } else if (submitted !== undefined) {
      // Another edit happened while the request was in flight; don't mark it saved.
      sourceBaseline.set(slug, submitted);
    }
    refreshDirty();
  }
  function resetSource(slug) {
    const card = sourceCard(slug), baseline = sourceBaseline.get(slug);
    if (!card || baseline === undefined) return;
    const values = JSON.parse(baseline);
    const fields = sourceFields(card);
    fields.forEach((el, i) => {
      const value = values[i]?.[1];
      if (value === undefined) return;
      if (el.type === 'checkbox') el.checked = !!value;
      else el.value = String(value);
    });
    // S8: the checklists follow their restored hidden value; « clear » boxes are unticked.
    card.querySelectorAll('.field-choices').forEach(block => {
      const hidden = block.querySelector('input[data-choices]'); let chosen = [];
      try { chosen = JSON.parse(hidden?.value || '[]'); } catch { chosen = []; }
      const set = new Set(chosen);
      block.querySelectorAll('.choices-list input[type=checkbox]').forEach(box => { box.checked = set.has(box.value); });
      const status = block.querySelector('.choices-status'); if (status) status.textContent = `${chosen.length} sélectionné(s)`;
    });
    card.querySelectorAll('[data-clear-secret]').forEach(el => { el.checked = false; });
    refreshDirty();
    toast('Les modifications locales de cette source ont été annulées.');
  }
  function beforeReloadPublisher({force = false} = {}) {
    if (publisherBaseline === null) return true;
    if (dirtyPublisher() || dirtyUpdate()) {
      if (!force) return false;
      if (!confirm('Remplacer les réglages de publication ou de mise à jour non enregistrés par ceux du serveur ?')) return false;
    }
    return force || Date.now() - publisherLoadedAt > 120000;
  }
  function afterPublisherLoaded() {
    publisherBaseline = fieldCapture(publisherFields);
    publisherLoadedAt = Date.now();
    updateBaseline = fieldCapture(updateFields);
    refreshDirty();
  }
  function afterPublisherSaved() {
    publisherBaseline = fieldCapture(publisherFields);
    refreshDirty();
  }
  function beforeReloadFederation({force = false} = {}) {
    if (federationBaseline === null) return true;
    if (dirtyFederation() && !force) return false;
    if (dirtyFederation() && force && !confirm('Abandonner les changements des catalogues communautaires ?')) return false;
    return force || Date.now() - publisherLoadedAt > 120000;
  }
  function afterFederationLoaded() {
    federationBaseline = $('gamedeck-federation-lines')?.value ?? '';
    refreshDirty();
  }
  function afterUpdateSaved() {
    updateBaseline = fieldCapture(updateFields);
    refreshDirty();
  }
  function beforeScheduleSwitch() {
    return !dirtySchedule() || confirm('Cette planification contient des modifications non enregistrées. Les abandonner ?');
  }
  function afterScheduleLoaded() { scheduleTouched = false; scheduleBaseline = capture(scheduleFields()); refreshDirty(); }
  function beforeReloadMaintenance({force = false} = {}) {
    if (maintenanceBaseline === null) return true;
    if (dirtyMaintenance()) {
      if (!force) return false;
      if (!confirm('Abandonner les réglages de maintenance non enregistrés ?')) return false;
    }
    return force || Date.now() - maintenanceLoadedAt > 120000;
  }
  function afterMaintenanceLoaded() { maintenanceBaseline = fieldCapture(maintenanceFields); maintenanceLoadedAt = Date.now(); refreshDirty(); }
  function afterMaintenanceSaved() { maintenanceBaseline = fieldCapture(maintenanceFields); refreshDirty(); }
  function afterCloudflareLoaded() { cloudflareBaseline = fieldCapture(cloudflareFields); refreshDirty(); }
  function afterDiscoverSettingsLoaded() { discoverBaseline = fieldCapture(discoverFields); refreshDirty(); }
  function addRevealControl(input) {
    if (!input || input.dataset.uxRevealer) return;
    input.dataset.uxRevealer = 'true';
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'ux-reveal-secret';
    button.textContent = 'Afficher'; button.setAttribute('aria-label', 'Afficher ou masquer le secret');
    button.setAttribute('aria-pressed','false');
    button.addEventListener('click', e => {
      e.preventDefault();
      const reveal = input.type === 'password';
      input.type = reveal ? 'text' : 'password';
      button.textContent = reveal ? 'Masquer' : 'Afficher';
      button.setAttribute('aria-pressed', String(reveal));
    });
    input.insertAdjacentElement('afterend', button);
  }
  function option(label, ok, note, target = null) {
    const row = document.createElement('div'); row.className = `ux-guide-step ${ok ? 'is-ready' : 'needs-attention'}`;
    const dot = document.createElement('span'); dot.textContent = ok ? '✓' : '!'; dot.className = 'ux-guide-dot';
    const copy = document.createElement('div');
    const title = document.createElement('strong'); title.textContent = label;
    const subtitle = document.createElement('small'); subtitle.textContent = note;
    copy.append(title, subtitle); row.append(dot, copy);
    if (target) {
      const button = document.createElement('button'); button.type = 'button'; button.className = 'secondary';
      button.textContent = 'Configurer'; button.addEventListener('click', () => {
        const el = $(target); if (!el) return;
        const disclosure = el.closest('details.settings-disclosure'); if (disclosure) disclosure.open = true;
        el.scrollIntoView({block:'center', behavior:'smooth'});
      });
      row.append(button);
    }
    return row;
  }
  function refreshPublishGuide() {
    const checklist = $('ux-publish-checks'); if (!checklist) return;
    const kind = $('pub-kind')?.value;
    const destOk = !!$('pub-owner')?.value.trim() && !!$('pub-repo')?.value.trim() && !!$('pub-branch')?.value.trim() && (kind !== 'gitea' || /^https:\/\/[^\s/]+/i.test($('pub-base')?.value ?? ''));
    const files = document.querySelectorAll('.pub-file:checked');
    const mediaOk = !$('media-advertise-enabled')?.checked || /^https:\/\/[^\s/]+/i.test($('media-public-url')?.value ?? '');
    const resolverOk = !$('resolver-advertise-enabled')?.checked || /^https:\/\/[^\s/]+/i.test($('resolver-public-url')?.value ?? '');
    checklist.replaceChildren(
      option('Destination de publication', destOk, destOk ? 'Dépôt et branche renseignés' : 'Renseigne le dépôt, la branche et l’URL HTTPS si Gitea', 'pub-base'),
      option('Fichiers sélectionnés', files.length > 0, `${files.length} fichier(s) sélectionné(s) · catalog.index.json conseillé pour GameDeck`, 'pub-exports'),
      option('Services GameDeck', mediaOk && resolverOk, mediaOk && resolverOk ? 'URL des services annoncés cohérentes' : 'Les URL du service média et de la résolution des liens doivent être en HTTPS', !mediaOk ? 'pub-media' : 'pub-resolver'),
      option('Enregistrement', !dirtyPublisher(), dirtyPublisher() ? 'Enregistre tes modifications avant de publier' : 'Aucun changement de configuration en attente')
    );
    const chosen = [...files].some(el => el.value.endsWith('/catalog.index.json'));
    const advisory = document.createElement('p'); advisory.className = 'ux-publish-advice';
    advisory.textContent = chosen ? 'L’index compact est sélectionné pour GameDeck.' : 'Conseil : coche catalog.index.json pour faciliter la synchronisation de GameDeck.';
    // S11: two different public hosts for the resolver and the media service are worth a look.
    const host = id => { try { return new URL($(id)?.value || '').host; } catch { return ''; } };
    const resolverHost = host('resolver-public-url'), mediaHost = host('media-public-url');
    if ($('media-advertise-enabled')?.checked && $('resolver-advertise-enabled')?.checked && resolverHost && mediaHost && resolverHost !== mediaHost)
      checklist.append(option('Adresse publique', false, 'La résolution des liens et le service média annoncent deux adresses différentes', 'pub-media'));
    checklist.append(advisory);
  }

  document.addEventListener('input', e => {
    if (e.target.closest?.('#sources') && e.target.closest('[data-plugin]')) refreshDirty();
    else if (e.target.closest?.('.schedule-editor')) { scheduleTouched = true; refreshDirty(); }
    else if (e.target.closest?.('#publisher, #self-update, #maintenance, #cf-solver-card, #discover-provider-settings')) refreshDirty();
  });
  document.addEventListener('change', e => {
    if (e.target.closest?.('#sources') && e.target.closest('[data-plugin]')) refreshDirty();
    else if (e.target.closest?.('.schedule-editor')) { scheduleTouched = true; refreshDirty(); }
    else if (e.target.closest?.('#publisher, #self-update, #maintenance, #cf-solver-card, #discover-provider-settings')) refreshDirty();
  });
  $('ux-unsaved-button')?.addEventListener('click', () => {
    const source = dirtySources()[0];
    if (source) {
      navTo('sources'); const card = sourceCard(source);
      const details = card?.querySelector('details.source-config-details'); if (details) details.open = true;
      card?.scrollIntoView({block:'center', behavior:'smooth'});
    } else if (dirtySchedule()) {
      navTo('automation'); $('schedule-name')?.scrollIntoView({block:'center', behavior:'smooth'});
    } else if (dirtyMaintenance()) {
      navTo('maintenance'); $('maint-retention')?.scrollIntoView({block:'center', behavior:'smooth'});
    } else if (dirtyCloudflare()) {
      navTo('sources'); $('cf-solver-card')?.scrollIntoView({block:'center', behavior:'smooth'});
    } else if (dirtyDiscover()) {
      navTo('catalog-settings'); $('discover-provider-settings')?.scrollIntoView({block:'center', behavior:'smooth'});
    } else if (dirtyPublisher() || dirtyFederation() || dirtyUpdate()) {
      navTo('publisher');
      const target = dirtyFederation() ? $('gamedeck-federation-settings') : dirtyUpdate() ? $('self-update') : $('pub-base');
      const details = target?.closest('details'); if (details) details.open = true;
      target?.scrollIntoView({block:'center', behavior:'smooth'});
    }
  });
  $('ux-reload-publisher')?.addEventListener('click', () => window.loadPublisher?.({force:true}));
  $('ux-publish-details')?.addEventListener('click', e => {
    const target = $('ux-publish-checks'); if (!target) return;
    target.hidden = !target.hidden;
    e.currentTarget.textContent = target.hidden ? 'Afficher les conseils' : 'Masquer les conseils';
    e.currentTarget.setAttribute('aria-expanded', String(!target.hidden));
  });
  window.addEventListener('beforeunload', e => {
    if (!dirtyCount()) return;
    e.preventDefault(); e.returnValue = '';
  });

  ['pub-token','update-token'].forEach(id => addRevealControl($(id)));
  afterScheduleLoaded();
  window.gshUX = {
    snapshotSource, beforeReloadSources, afterSourcesLoaded, afterSourceSaved, resetSource,
    beforeReloadPublisher, afterPublisherLoaded, afterPublisherSaved,
    beforeReloadFederation, afterFederationLoaded, afterUpdateSaved,
    beforeScheduleSwitch, afterScheduleLoaded,
    beforeReloadMaintenance, afterMaintenanceLoaded, afterMaintenanceSaved,
    afterCloudflareLoaded, afterDiscoverSettingsLoaded,
    dirtyCount, dirtyMaintenance, dirtyPublisher, dirtyCloudflare, toast, refreshDirty
  };
})();
