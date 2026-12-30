/* v0.1.202: navigation and command palette only. No polling, no extra API requests. */
(() => {
  'use strict';
  const nav = document.getElementById('primary-navigation');
  const sidebar = document.getElementById('app-sidebar');
  const backdrop = document.getElementById('sidebar-backdrop');
  const menu = document.getElementById('nav-menu-button');
  const dialog = document.getElementById('command-dialog');
  const query = document.getElementById('command-query');
  const results = document.getElementById('command-results');
  const pageTitle = document.getElementById('workspace-page-title');
  const breadcrumb = document.getElementById('workspace-breadcrumb');
  if (!nav || !dialog || !results) return;

  // NAV-14: the pages come from the sidebar itself (title = entry text, group = its group label);
  // the catalogue panes are hidden entries of the « Catalogue » group. Only the search words live here
  // (the old words stay searchable: job, logs, plugin, rollback, resolver, discover, unified, snapshot).
  const KEYWORDS = {
    overview:['dashboard accueil supervision','overview dashboard home status'],
    jobs:['job jobs taches logs journaux erreurs diagnostic','jobs tasks logs errors diagnostics'],
    health:['sante etat qualite sources echecs','source health status quality failures'],
    sources:['scraper plugin sites scans PC ROM extensions','sources scrapers sites scans extensions'],
    automation:['planifications scheduler recurrence santé des liens','automation schedules scheduler link health'],
    discovery:['discover explorer recherche jeux genres catalogue découverte consoles rom','browse catalogue catalog games search consoles'],
    identities:['steam igdb binding doublons jaquettes correction bibliothèque','identities duplicates bindings covers'],
    'system-assets':['bios firmware switch prodkeys retrobios emulateurs prerequis ps1 ps2 ps3 psx playstation','bios firmware emulators keys ps1 ps2 ps3 playstation'],
    'catalog-settings':['igdb twitch steam clé api classements fournisseurs','catalogue settings providers igdb steam key rankings'],
    gamedeck:['jaquettes images media resolver clients','clients api gamedeck romdeck media journal'],
    exports:['hydra json romdeck unified snapshot fichiers','exports files json formats'],
    publisher:['gitea github mises a jour federation rollback','publishing publish gitea github updates'],
    maintenance:['backup restauration nettoyage sauvegarde retention','backups restore cleanup maintenance retention'],
  };
  const pages = [...nav.querySelectorAll('button[data-tab]')].map(button => ({
    id: button.dataset.tab,
    title: (button.dataset.pageTitle || button.textContent || '').replace(/\s+/g,' ').trim(),
    group: (button.closest('.nav-group')?.querySelector('.nav-group-label')?.textContent || '').trim(),
    catalogPane: button.matches('[data-catalog-pane],[data-catalog-nav]'),
    keywords: (KEYWORDS[button.dataset.tab]||[])[0] || '',
    keywordsEn: (KEYWORDS[button.dataset.tab]||[])[1] || '',
  }));
  const pathActions = [
    {title:'Diagnostic global (ZIP)', group:'Action rapide', keywords:'support logs zip exporter diagnostics', keywordsEn:'support logs zip diagnostics export', href:'/api/job-exports/diagnostics.zip'},
    {title:'Configurer les catalogues liés', group:'Action rapide', keywords:'federation sources communautaires', keywordsEn:'federated community catalogues', page:'publisher', anchor:'gamedeck-federation-settings'},
    {title:'Corriger les identités (Catalogue)', group:'Action rapide', keywords:'IGDB Steam qualité contrôler', keywordsEn:'fix identities igdb steam', page:'identities'},
    {title:'Reconstruire les exports', group:'Publication & administration', keywords:'rebuild unified exports catalogue', keywordsEn:'rebuild exports', page:'exports', anchor:'exports-rebuild'},
    {title:'Échantillon d’audit du catalogue', group:'Publication & administration', keywords:'audit echantillon json', keywordsEn:'catalogue audit sample', page:'exports', anchor:'catalog-audit-card'},
    {title:'Extensions de sources', group:'Collecte', keywords:'plugin gshsource importer exporter', keywordsEn:'source extensions import export', page:'sources', anchor:'source-packages-panel'},
    {title:'Solveur Cloudflare', group:'Collecte', keywords:'byparr flaresolverr cloudflare', keywordsEn:'cloudflare solver byparr flaresolverr', page:'sources', anchor:'cf-solver-card'},
    {title:'Identités consoles', group:'Catalogue', keywords:'rom igdb enrichissement jaquettes', keywordsEn:'console identities rom igdb enrichment', page:'identities', anchor:'discover-rom-enrichment'},
    {title:'Classements IGDB du magasin', group:'Catalogue', keywords:'discover store classements', keywordsEn:'igdb store rankings', page:'catalog-settings', anchor:'discover-provider-settings'},
    // Settings that live in collapsed sections deep inside pages.
    {title:'Règles de publication des identités', group:'Publication', keywords:'contrôle gate validation identités', keywordsEn:'identity gate publishing rules', page:'publisher', anchor:'pub-identity-gate'},
    {title:'Résolution des liens par ce serveur', group:'Publication', keywords:'resolver url publique', keywordsEn:'remote resolver link resolution public url', page:'publisher', anchor:'pub-resolver'},
    {title:'Jaquettes & cache média', group:'Publication', keywords:'images quota webp préchargement', keywordsEn:'covers media cache images quota', page:'publisher', anchor:'pub-media'},
    {title:'Fichiers publiés', group:'Publication', keywords:'unified hydra catalog index romdeck', keywordsEn:'published files exports', page:'publisher', anchor:'pub-exports'},
    {title:'Jeton Gitea / GitHub', group:'Publication', keywords:'token dépôt branche jeton', keywordsEn:'token repository branch', page:'publisher', anchor:'pub-token'},
    {title:'Mises à jour de GameSourceHub', group:'Publication', keywords:'version rollback mise à jour', keywordsEn:'updates version rollback self-update', page:'publisher', anchor:'self-update'},
    {title:'Clés Steam et IGDB', group:'Catalogue', keywords:'clé api twitch client secret', keywordsEn:'keys steam igdb api twitch secret', page:'catalog-settings', anchor:'steam-web-api-key'},
    {title:'Sauvegardes et restauration', group:'Sauvegardes & maintenance', keywords:'backup configuration résultats restaurer', keywordsEn:'backups restore configuration results', page:'maintenance', anchor:'backup-file'},
    {title:'Maintenance et garde-fous', group:'Sauvegardes & maintenance', keywords:'rétention nettoyage garde-fou', keywordsEn:'maintenance retention cleanup guard', page:'maintenance', anchor:'maint-retention'},
    {title:'Journal des requêtes', group:'Clients & API', keywords:'trace requêtes journal logs', keywordsEn:'request journal trace logs', page:'gamedeck', sub:'journal'},
    {title:'Clients actifs', group:'Clients & API', keywords:'versions ip clients', keywordsEn:'active clients versions', page:'gamedeck', sub:'clients'},
    {title:'Origines des images', group:'Clients & API', keywords:'cdn hébergeurs images', keywordsEn:'media origins cdn hosts', page:'gamedeck', sub:'media'},
    {title:'Connexion & services', group:'Clients & API', keywords:'bootstrap index services url', keywordsEn:'connection api services', page:'gamedeck', sub:'api'},
    {title:'Santé des liens', group:'Automatisation', keywords:'liens automatisation pause reconstruction', keywordsEn:'link health automation pause', page:'automation', anchor:'link-health-card'},
  ];
  const escHtml = v => String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const tr = v => (typeof window.gshT==='function'?window.gshT(v):v);
  const icons = {discovery:'book','catalog-settings':'book','system-assets':'book',overview:'layout',sources:'layers',automation:'calendar',jobs:'activity',gamedeck:'gamepad',identities:'fingerprint',exports:'download',health:'heart',publisher:'upload',maintenance:'shield'};
  let matches=[];
  let selected=0;
  const norm = s => String(s||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim();
  const pageButton = id => [...nav.querySelectorAll('button[data-tab]')].find(b=>b.dataset.tab===id);
  // 0.1.356: the Catalogue entry stays highlighted for its three panes, so read the shown section.
  const currentPage = () => document.querySelector('section.tab.active')?.id || nav.querySelector('button[data-tab].active')?.dataset.tab || 'overview';
  let previousPage=currentPage();
  const svgIcon = id => `<svg class="shell-icon" aria-hidden="true" viewBox="0 0 24 24"><use href="#i-${icons[id]||'search'}"/></svg>`;

  // 0.1.445: below 1101 px the menu is a drawer. Closed, it leaves the keyboard order (inert);
  // open, the page behind it is inert and focus goes to the current page's entry.
  const narrow=window.matchMedia('(max-width:1100px)');
  const workspace=document.querySelector('.app-workspace');
  const skipLink=document.querySelector('.skip-link');
  function setMenu(open) {
    const isOpen=!!open;
    sidebar?.classList.toggle('is-open',isOpen);
    document.body.classList.toggle('nav-drawer-open',isOpen);
    if(backdrop) backdrop.hidden=!isOpen;
    menu?.setAttribute('aria-expanded',String(isOpen));
    menu?.setAttribute('aria-label',isOpen?'Fermer la navigation':'Ouvrir la navigation');
    if(sidebar)sidebar.inert=narrow.matches&&!isOpen;
    if(workspace)workspace.inert=narrow.matches&&isOpen;
    if(skipLink)skipLink.inert=narrow.matches&&isOpen;
  }
  menu?.addEventListener('click',()=>{
    const opening=!sidebar?.classList.contains('is-open');
    setMenu(opening);
    if(opening&&narrow.matches)(nav.querySelector('button[data-tab][aria-current=page]:not([hidden])')||nav.querySelector('button[data-tab]:not([hidden])'))?.focus();
  });
  backdrop?.addEventListener('click',()=>{setMenu(false);menu?.focus()});
  window.matchMedia('(min-width:1101px)').addEventListener('change',e=>{if(e.matches)setMenu(false)});
  narrow.addEventListener('change',()=>setMenu(false));
  setMenu(false);

  let firstSync=true;
  function syncPage(id, {keyboard=false}={}) {
    const info=pages.find(x=>x.id===id);
    if(!info)return;
    if(pageTitle)pageTitle.textContent=info.title;
    // 0.1.445: the breadcrumb names the sidebar group (the h1 already names the page); the
    // catalogue panes add a way back to their Catalogue entry.
    if(breadcrumb){
      if(info.catalogPane&&id!=='discovery')breadcrumb.innerHTML=`<button type="button" class="breadcrumb-link" data-go-tab="discovery">${escHtml(info.group)}</button>`;
      else breadcrumb.textContent=info.group;
    }
    document.title=`${tr(info.title)} · GameSourceHub`;
    const catalogNav=nav.querySelector('button[data-catalog-nav]');
    for(const btn of nav.querySelectorAll('button[data-tab]')) {
      const current=btn.dataset.tab===id||(info.catalogPane&&btn===catalogNav);
      if(current)btn.setAttribute('aria-current','page');
      else btn.removeAttribute('aria-current');
    }
    // Keep route restorable without touching API requests or creating browser-history spam.
    // « #page:view » (a sub-view) counts as the same page.
    const [hashId]=hashPage().split(':');
    if(hashId!==id){
      const sub=typeof window.gshPageSub==='function'?window.gshPageSub(id):'';
      const url=`${location.pathname}${location.search}#${id}${sub?':'+sub:''}`;
      // The first sync of a page opened without a hash replaces it: Back then leaves the console.
      if(firstSync)history.replaceState(null,'',url);else history.pushState(null,'',url);
    }
    firstSync=false;
    if(previousPage!==id){window.scrollTo(0,0);previousPage=id;}
    const wasOpen=!!sidebar?.classList.contains('is-open');
    setMenu(false);
    // A page chosen with the keyboard, or in the drawer (0.1.445): focus its title (read
    // out), not the hidden menu entry.
    if(pageTitle&&(keyboard||(wasOpen&&narrow.matches))){if(!pageTitle.hasAttribute('tabindex'))pageTitle.setAttribute('tabindex','-1');try{pageTitle.focus({preventScroll:true})}catch{pageTitle.focus()}}
  }
  nav.querySelectorAll('button[data-tab]').forEach(b=>b.addEventListener('click',e=>syncPage(b.dataset.tab,{keyboard:e.isTrusted&&e.detail===0})));
  const hashRaw=()=>{try{return decodeURIComponent(location.hash.slice(1))}catch{return ''}};
  function hashPage(){return hashRaw()}
  // « #publisher:pub-media », « #gamedeck:journal »: a page and one of its views or sections.
  function parseHash(){
    let [id,...rest]=hashRaw().split(':');const sub=rest.join(':');
    // NAV-02: backups and maintenance left « Santé » for their own page; old links still land there.
    if(id==='health'&&sub){const t=document.getElementById(sub),m=document.getElementById('maintenance');if(t&&m&&m.contains(t))id='maintenance'}
    return {id,sub};
  }
  function jump(id){
    const target=document.getElementById(id);if(!target)return false;
    const disclosure=target.closest('details.settings-disclosure,details');if(disclosure)disclosure.open=true;
    target.scrollIntoView({block:'start',behavior:'smooth'});
    return true;
  }
  window.gshJump=jump;
  function openSub(page,sub){
    if(!sub)return false;
    if(page==='gamedeck'&&typeof window.showGameDeckPanel==='function'&&/^(overview|clients|media|journal|api)$/.test(sub)){window.showGameDeckPanel(sub);return false}
    const section=document.getElementById(page),target=document.getElementById(sub);
    if(!section||!target||!section.contains(target))return false;
    requestAnimationFrame(()=>jump(sub));
    return true;
  }
  const initial=parseHash();
  if(initial.id && pages.some(p=>p.id===initial.id) && initial.id!=='overview')pageButton(initial.id)?.click();
  else syncPage(currentPage());
  const initialJump=pages.some(p=>p.id===initial.id)&&openSub(initial.id,initial.sub);
  function restorePage(){
    const {id,sub}=parseHash();
    const page=id||'overview';
    if(!pages.some(p=>p.id===page))return;
    if(currentPage()!==page)pageButton(page)?.click();
    if(sub)openSub(page,sub);
    else if(page==='gamedeck'&&typeof window.showGameDeckPanel==='function')window.showGameDeckPanel('overview');
  }
  window.addEventListener('hashchange',restorePage);
  window.addEventListener('popstate',restorePage);
  // 0.1.305: a page id in the URL is also a section id, so the browser's native
  // fragment scroll moved the page under the sticky header on deep links.
  if('scrollRestoration' in history)history.scrollRestoration='manual';
  const pageTop=()=>{if(!initialJump&&pages.some(p=>p.id===parseHash().id))window.scrollTo(0,0)};
  if(document.readyState==='complete')requestAnimationFrame(pageTop);
  else window.addEventListener('load',()=>requestAnimationFrame(pageTop),{once:true});

  const close=()=>{if(dialog.open)dialog.close()};
  document.getElementById('command-close')?.addEventListener('click',close);
  dialog.addEventListener('click',e=>{if(e.target===dialog)close()});
  function open(){setMenu(false);if(!dialog.open)dialog.showModal();query.value='';renderResults();query.focus()}
  document.getElementById('command-trigger')?.addEventListener('click',open);
  document.addEventListener('click',e=>{const b=e.target.closest('[data-jump-target]');if(!b)return;const id=b.dataset.jumpTarget;const section=document.getElementById(id);if(section){const disclosure=section.closest('details.settings-disclosure');if(disclosure)disclosure.open=true;section.scrollIntoView({block:'start',behavior:'smooth'});}});
  // 0.1.445: one entry per installed source (names come from the server: escaped below).
  function sourceCommands(){
    const list=Array.isArray(window.gshPluginList?.())?window.gshPluginList():[];
    return list.slice(0,200).map(p=>({title:String(p.name||p.slug||''),group:'Source',keywords:String(p.slug||''),keywordsEn:'source',page:'sources',source:String(p.slug||''),data:true}));
  }
  function allCommands(){return [...pages.map(p=>({title:p.title,group:p.group,keywords:p.keywords,keywordsEn:p.keywordsEn,page:p.id})),...pathActions,...sourceCommands()]}
  function haystack(x){return norm([x.title,x.group,x.keywords,x.keywordsEn,x.data?'':tr(x.title),tr(x.group)].join(' '))}
  const commandCount=document.getElementById('command-count');
  function renderResults(){
    const needle=norm(query.value);
    matches=allCommands().filter(x=>haystack(x).includes(needle)).slice(0,12);
    selected=Math.min(selected,Math.max(0,matches.length-1));
    if(commandCount)commandCount.textContent=`${matches.length} résultat(s)`;
    if(!matches.length){query.removeAttribute('aria-activedescendant');results.innerHTML='<div class="command-no-results">Aucun résultat. Essaie « source », « journal » ou « publication ».</div>';return}
    // Commands are developer-authored constants, plus source names from the server (escaped).
    // A11Y-07: the options stay out of the Tab order; the arrows move the active one.
    results.innerHTML=matches.map((x,i)=>`<button class="command-result" type="button" tabindex="-1" id="command-option-${i}" role="option" aria-selected="${i===selected}" data-command-index="${i}">${svgIcon(x.page)}<span class="command-result-text"><strong${x.data?' translate="no"':''}>${escHtml(x.title)}</strong><small>${escHtml(x.group)}</small></span></button>`).join('');
    query.setAttribute('aria-activedescendant',`command-option-${selected}`);
  }
  function execute(i){
    const x=matches[i];if(!x)return;
    close();
    if(x.href){window.location.assign(x.href);return}
    if(x.source!==undefined){const input=document.getElementById('sources-filter');if(input)input.value=x.source}
    pageButton(x.page)?.click();
    if(x.source!==undefined){window.applySourcesFilters?.();return}
    if(x.sub){window.showGameDeckPanel?.(x.sub);return}
    if(x.anchor){requestAnimationFrame(()=>jump(x.anchor))}
    else document.getElementById('app-main')?.scrollIntoView({block:'start'});
  }
  results.addEventListener('click',e=>{const b=e.target.closest('[data-command-index]');if(b)execute(Number(b.dataset.commandIndex))});
  query.addEventListener('input',()=>{selected=0;renderResults()});
  query.addEventListener('keydown',e=>{
    if(e.key==='ArrowDown'||e.key==='ArrowUp'){
      if(!matches.length)return;
      e.preventDefault();selected=(selected+(e.key==='ArrowDown'?1:-1)+matches.length)%matches.length;
      renderResults();results.querySelector(`[data-command-index="${selected}"]`)?.scrollIntoView({block:'nearest'});
    }else if(e.key==='Enter'){e.preventDefault();execute(selected)}
  });
  document.addEventListener('keydown',e=>{
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){
      e.preventDefault();if(dialog.open)close();else open();return;
    }
    if(e.key==='Escape'&&sidebar?.classList.contains('is-open')){setMenu(false);menu?.focus()}
  });

  // Local-only source filtering; never triggers scraping/API calls or recreates forms.
  const sourceInput=document.getElementById('sources-filter');
  const enabledOnly=document.getElementById('sources-only-enabled');
  function applySourcesFilters(){
    const needle=norm(sourceInput?.value);
    const checked=!!enabledOnly?.checked;
    const cards=[...document.querySelectorAll('#plugin-grid-game [data-plugin],#plugin-grid-rom [data-plugin]')];
    let visible=0;
    cards.forEach(card=>{
      const title=card.querySelector('h4')?.textContent||'';
      const text=norm(`${title} ${card.dataset.plugin||''} ${card.querySelector('.desc')?.textContent||''}`);
      const show=(!needle||text.includes(needle))&&(!checked||!!card.querySelector('.enabled')?.checked);
      card.hidden=!show;
      if(show)visible++;
    });
    const count=document.getElementById('source-filter-count');
    if(count)count.textContent=cards.length?`${visible} / ${cards.length} sources affichées`:'Sources non chargées';
    const empty=document.getElementById('source-filter-empty');
    if(empty)empty.hidden=!cards.length||visible>0;
  }
  // Existing job cards are clickable divs; make Enter/Space work too.
  document.getElementById('jobs-list')?.addEventListener('keydown',e=>{
    if(e.key!=='Enter'&&e.key!==' ')return;
    const card=e.target.closest('[data-job-id]');
    if(!card||typeof window.openJob!=='function')return;
    e.preventDefault();window.openJob(Number(card.dataset.jobId),{keyboard:true});
  });
  sourceInput?.addEventListener('input',applySourcesFilters);
  enabledOnly?.addEventListener('change',applySourcesFilters);
  document.getElementById('sources')?.addEventListener('change',e=>{
    if(enabledOnly?.checked&&e.target?.matches('input.enabled'))applySourcesFilters();
  });
  window.applySourcesFilters=applySourcesFilters;
})();
