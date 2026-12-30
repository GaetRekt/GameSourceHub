const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
let pluginCache=[];
let scheduleCache=[];
let previewTimer=null;

// Jobs/logs use a single polling loop and an incremental log cursor. The previous
// implementation recursively rebuilt the entire job list every 2 seconds, which
// caused visible blinking and duplicated timers when several scans were running.
let selectedJobId=null;
let jobLogCursor=0;
let jobPollTimer=null;
let jobsPollTimer=null;
let jobsRenderSignature='';
let jobLastStatus=null;
let jobsListActive=false; // 0.1.445: a returned job is running or queued
let gameDeckActivityTimer=null;
let gameDeckActivitySequence=0;
let gameDeckActivityController=null;
let gameDeckActivityCursor=0;
let gameDeckActivityAction='';
let gameDeckActivityInitialized=false;
let gameDeckActivityRows=[];
let gameDeckVisibleLimit=60; // v0.1.212: rows drawn at once (the 250-row buffer is kept)
let gameDeckSummaryLastAt=0;
let overviewTimer=null;
let overviewRenderingKey="";

function overviewTabActive(){return !!$('#overview')?.classList.contains('active')}
function stopOverviewPolling(){if(overviewTimer){clearTimeout(overviewTimer);overviewTimer=null}}
function scheduleOverviewPoll(){stopOverviewPolling();if(!overviewTabActive()||document.hidden)return;overviewTimer=setTimeout(async()=>{try{await loadOverview()}finally{scheduleOverviewPoll()}},30000)}
function startOverviewPolling(){loadOverview({force:true});scheduleOverviewPoll()}
// 0.1.305: a structured 409 is a correct refusal and a 503/429 asks to retry;
// only 5xx and unexpected 4xx need attention. Older servers lack the split.
function attentionErrors(a){return a.attention_errors==null?Number(a.errors||0):Number(a.attention_errors||0)}
function errorBreakdown(a){
  if(a.attention_errors==null)return `${Number(a.errors||0).toLocaleString('fr-FR')} réponses HTTP ≥ 400 · ${Number(a.error_pct||0).toLocaleString('fr-FR')} %`;
  const n=v=>Number(v||0).toLocaleString('fr-FR');
  return `${n(a.server_errors)} serveur · ${n(a.client_errors)} requête invalide · ${n(a.retryable_unavailable)} temporaire(s) · ${n(a.business_refusals)} refus attendus (409)`;
}
function overviewStat(label,value,note,tone=''){return `<div class="ops-stat ${esc(tone)}"><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(note)}</small></div>`}
async function loadOverview({force=false}={}){
  if(!overviewTabActive())return;
  const update=$('#overview-updated');
  try{
    const d=await api('/api/ops/overview');
    if(typeof updateHeaderStatus==='function')updateHeaderStatus(d); // 0.1.445: even if the page changed meanwhile
    if(!overviewTabActive())return;
    const a=d.api24h||{},p=d.process||{},disk=d.storage||{},j=d.recent_jobs||{};
    const attention=attentionErrors(a);
    const secure=d.security?.authentication_enabled !== false;
    const securityNotice=$('#overview-security');
    if(securityNotice){
      securityNotice.hidden=secure;
      const notice='Administration sans authentification : définis GSH_AUTH_TOKEN avant d’exposer GameSourceHub sur le réseau. Les API de configuration et les sauvegardes peuvent contenir des secrets.';
      if(!secure&&securityNotice.dataset.text!==notice){securityNotice.dataset.text=notice;securityNotice.textContent=notice}
    }
    if(typeof renderOverviewNow==='function')renderOverviewNow(d);
    const sourcesKey=typeof overviewSourcesKey==='function'?overviewSourcesKey():'';
    const key=JSON.stringify([secure,a.total,a.errors,a.media_requests,a.media_hit_pct,a.media_game_not_found,a.resolves,disk.db_wal_bytes,Math.round((p.rss_bytes||0)/1048576),Math.round((p.cgroup_memory_bytes||0)/1048576),JSON.stringify(j.statuses),JSON.stringify(j.latest_scans||null),j.interrupted_since_start,sourcesKey]);
    if(force||key!==overviewRenderingKey){
      overviewRenderingKey=key;
      const free=disk.free_bytes==null?'—':fmtBytes(disk.free_bytes);
      const oom=p.cgroup_oom_events;
      $('#ops-stat-grid').innerHTML=[
        overviewStat('Santé API',`${Number(a.health_score??100).toLocaleString('fr-FR')} %`,'Indice indicatif · 24 h',attention?'attention':'good'),
        overviewStat('Requêtes',Number(a.total||0).toLocaleString('fr-FR'),'Journal GameDeck/API · 24 h'),
        overviewStat('Hit cache images',`${Number(a.media_hit_pct||0).toLocaleString('fr-FR')} %`,`${Number(a.media_requests||0).toLocaleString('fr-FR')} images observées`,'good'),
        typeof ramTile==='function'?ramTile(p):overviewStat('RAM serveur',fmtBytes(p.rss_bytes||0),`${p.threads||0} threads · ${Math.floor((p.uptime_seconds||0)/60)} min en ligne`),
        overviewStat('Stockage libre',free,`SQLite ${fmtBytes(disk.db_bytes||0)} · WAL ${fmtBytes(disk.db_wal_bytes||0)}`),
        overviewStat('Alertes à vérifier',attention.toLocaleString('fr-FR'),errorBreakdown(a),(attention||a.media_game_not_found)?'attention':'good'),
        typeof sourcesTile==='function'?sourcesTile():'',
      ].join('');
      $('#overview-activity').innerHTML=[
        ['Jaquettes servies',`${Number(a.media_requests||0).toLocaleString('fr-FR')}`],
        ['Fallbacks média',`${Number(a.media_fallbacks||0).toLocaleString('fr-FR')}`],
        ['Résolutions',`${Number(a.resolves||0).toLocaleString('fr-FR')}`],
        ['Requêtes lentes ≥ 2 s',`${Number(a.media_slow||0).toLocaleString('fr-FR')}`],
        ['Médias absents (HTTP 404)',`${Number(a.media_game_not_found||0).toLocaleString('fr-FR')}`],
        typeof lastStartRow==='function'?lastStartRow(d):['Arrêts pour manque de mémoire',oom==null?'Non disponible':`${oom}`],
      ].map(([label,value,title])=>`<div class="overview-detail-row"${title?` title="${esc(title)}"`:''}><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
      // 0.1.445: scans without the hourly link-health rechecks, failures first.
      const scans=Array.isArray(j.latest_scans)?[...j.latest_scans].sort((x,y)=>Number(['failed','interrupted','error'].includes(y.status))-Number(['failed','interrupted','error'].includes(x.status))):null;
      const jobs=scans||j.latest||[];
      if(scans&&$('#overview-jobs-caption'))$('#overview-jobs-caption').textContent='Derniers scans, échecs en premier. Contrôles des liens regroupés à part.';
      $('#overview-jobs').innerHTML=jobs.length?jobs.map(x=>`<div class="overview-detail-row"><span><b>#${Number(x.id)||0}</b> · ${jobDisplayName(x.source||'source')}<small>${esc(formatDate(x.started_at||''))}</small></span>${statusPill(x.status)}</div>`).join(''):'<p class="muted">Aucune tâche enregistrée.</p>';
    }
    if(typeof updateHeaderStatus!=='function'){const header=$('#header-live-health');if(header){const bad=attention>0;header.className='status-pill '+(bad?'warning':'ok');header.textContent=bad?`API · ${attention.toLocaleString('fr-FR')} erreur(s) / 24 h`:'API opérationnelle';header.title=errorBreakdown(a)}}
    if(update)update.textContent=`Dernière vérification : ${formatDate(d.generated_at)} · RSS ${fmtBytes(p.rss_bytes||0)} · ${p.cgroup_oom_events==null?'manque de mémoire : inconnu':`${p.cgroup_oom_events} arrêt(s) pour manque de mémoire depuis le démarrage`}`;
    // A11Y-03: only a change of the running work is announced, not every 30 s refresh.
    const live=$('#overview-running-live'),running=Number(d.active?.jobs?.length||0);
    if(live&&live.dataset.count!==String(running)){const first=live.dataset.count===undefined;live.dataset.count=String(running);if(!first)live.textContent=running?`${running} tâche(s) en cours`:'Aucune tâche en cours'}
  }catch(e){if(update)update.textContent='Supervision indisponible : '+e.message;const header=$('#header-live-health');if(header){header.className='status-pill error';header.textContent='Supervision indisponible'}}
}
function gameDeckTabActive(){return !!$('#gamedeck')?.classList.contains('active')}
function stopGameDeckActivityPolling(){if(gameDeckActivityTimer){clearTimeout(gameDeckActivityTimer);gameDeckActivityTimer=null}}
function scheduleGameDeckActivityPoll(){
  stopGameDeckActivityPolling();
  // 0.1.445: nothing while the browser tab is hidden; visibilitychange resumes with the cursor.
  if(!gameDeckTabActive()||document.hidden)return;
  gameDeckActivityTimer=setTimeout(async()=>{try{await loadGameDeckActivity()}finally{scheduleGameDeckActivityPoll()}},3000);
}
function startGameDeckActivityPolling(){loadGameDeckActivity({force:true});scheduleGameDeckActivityPoll()}

function jobsTabActive(){return !!$('#jobs')?.classList.contains('active')}
function stopJobPolling(){if(jobPollTimer){clearTimeout(jobPollTimer);jobPollTimer=null}}
function stopJobsListPolling(){if(jobsPollTimer){clearTimeout(jobsPollTimer);jobsPollTimer=null}}
function scheduleJobsListPoll(){
  stopJobsListPolling();
  if(!jobsTabActive()||document.hidden)return;
  const ms=jobsListActive?2200:15000;
  jobsPollTimer=setTimeout(async()=>{try{if(jobsListActive&&Date.now()-jobsFullAt<15000)await refreshActiveJobs();else await loadJobs()}catch{/* next tick retries */}finally{scheduleJobsListPoll()}},ms);
}
function startJobsPolling(){loadJobs({force:true});scheduleJobsListPoll();if(selectedJobId)pollOpenJob(selectedJobId,true)}
function stopJobsPolling(){stopJobsListPolling();stopJobPolling()}

$$('nav button[data-tab]').forEach(b=>b.onclick=()=>{
  const leavingJobs=jobsTabActive()&&b.dataset.tab!=='jobs';
  if(overviewTabActive()&&b.dataset.tab!=='overview')stopOverviewPolling();
  if(leavingJobs)stopJobsPolling();
  if(gameDeckTabActive()&&b.dataset.tab!=='gamedeck')stopGameDeckActivityPolling();
  $$('nav button[data-tab]').forEach(x=>x.classList.remove('active'));
  $$('.tab').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  // 0.1.356: Parcourir, Identités and Réglages are the three panes of one Catalogue entry.
  if(b.matches('[data-catalog-pane]'))$('nav [data-catalog-nav]')?.classList.add('active');
  $('#'+b.dataset.tab).classList.add('active');
  if(b.dataset.tab==='overview')startOverviewPolling();
  if(b.dataset.tab==='sources')loadPlugins({showStatus:true}).catch(()=>{});
  if(b.dataset.tab==='automation')loadSchedules();
  if(b.dataset.tab==='jobs')startJobsPolling();
  if(b.dataset.tab==='gamedeck')startGameDeckActivityPolling();
  if(b.dataset.tab==='health')loadHealth();
  if(b.dataset.tab==='maintenance')loadMaintenance();
  if(b.dataset.tab==='exports')loadExports();
  if(b.dataset.tab==='sources')loadCloudflareSolver();
  if(b.dataset.tab==='identities'){loadIdentityProviders();if(typeof window.gshCatalogAdminRefresh==='function')window.gshCatalogAdminRefresh();window.gshRomEnrichmentOpen?.();}
  if(b.dataset.tab==='catalog-settings'){loadIdentityProviders();if(typeof window.gshDiscoverLoadSettings==='function')window.gshDiscoverLoadSettings();}
  if(b.dataset.tab==='publisher'){loadPublisher();loadIdentityPolicy();}
});

document.addEventListener('visibilitychange',()=>{if(overviewTabActive()){if(document.hidden)stopOverviewPolling();else startOverviewPolling()}if(jobsTabActive()){scheduleJobsListPoll();if(!document.hidden&&selectedJobId&&['running','queued'].includes(String(jobLastStatus||'')))pollOpenJob(selectedJobId)}if(gameDeckTabActive())scheduleGameDeckActivityPoll()});
document.addEventListener('click',event=>{
  const b=event.target.closest('[data-go-tab]');if(!b)return;
  const tab=b.getAttribute('data-go-tab');const nav=$$('nav button[data-tab]').find(x=>x.dataset.tab===tab);
  if(!nav)return;
  nav.click();
  // A11Y-01: a page opened with the keyboard moves the focus to its title (or to the section asked).
  if(event.detail===0){
    const target=b.dataset.jumpTarget?document.getElementById(b.dataset.jumpTarget):null;
    const focusable=target||$('#workspace-page-title');
    if(focusable){if(!focusable.matches('a[href],button,input,select,textarea,[tabindex]'))focusable.setAttribute('tabindex','-1');requestAnimationFrame(()=>{try{focusable.focus({preventScroll:!target})}catch{focusable.focus()}})}
  }
});

async function api(url,opts={}){
  const r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});
  const raw=await r.text();
  let data;
  try{data=raw?JSON.parse(raw):{}}catch{data={detail:raw||`HTTP ${r.status}`}}
  if(!r.ok){
    const detail=typeof data.detail==='string'?data.detail:(data.detail&&typeof data.detail.message==='string'?data.detail.message:JSON.stringify(data.detail||data));
    const err=new Error(`${url} : HTTP ${r.status} — ${detail}`);
    err.code=data.detail?.code;err.status=r.status;err.detail=detail;
    throw err;
  }
  return data;
}

function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
// JS literal for an inline handler inside a double-quoted HTML attribute. The browser
// HTML-decodes the attribute before parsing the JS, so esc() alone is NOT enough inside
// a quoted JS string: titles such as "Baldur's Gate" broke the buttons (and allowed
// script injection from scraped titles). JSON.stringify + esc() is safe for both layers.
function jsArg(v){return esc(JSON.stringify(v??null))}
// v0.1.212: statuses, modes and origins in French with one colour code everywhere
// (the raw value stays in the tooltip for support).
const FR_STATUS={success:['Réussi','ok'],done:['Terminé','ok'],ok:['OK','ok'],published:['Publié','ok'],unchanged:['Inchangé','ok'],failed:['Échec','error'],error:['Erreur','error'],publish_failed:['Publication échouée','error'],running:['En cours','running'],queued:['En attente','running'],retry_running:['Nouvel essai','running'],retry_pending:['Nouvel essai prévu','running'],interrupted:['Interrompu','warning'],cancelled:['Annulé','warning'],warning:['À surveiller','warning'],deferred_busy:['Reporté (occupé)','warning'],busy_retry_running:['Reporté (occupé)','warning'],idle:['Jamais lancé','idle']};
function statusLabel(s){const k=String(s||'').toLowerCase();return (FR_STATUS[k]||[String(s||'—')])[0]}
function statusTone(s){const k=String(s||'').toLowerCase();return (FR_STATUS[k]||[0,k.replace(/[^a-z_-]/g,'')])[1]}
function statusPill(s,label=''){return `<span class="status-pill ${esc(statusTone(s))}" title="${esc(s||'')}">${esc(label||statusLabel(s))}</span>`}
const FR_MODE={full:'Complet',incremental:'Mise à jour',snapshot:'Liste de référence',refresh:'Mise à jour des exports',reindex:'Identités',recovery:'Reprise',identity:'Identités',identity_reindex:'Identités',publish:'Publication',recheck:'Contrôle des liens',reports:'Liens signalés'};
function modeLabel(m){return FR_MODE[String(m||'').toLowerCase()]||String(m||'')}
const FR_ORIGIN={manual:'Manuel',schedule:'Planifié',startup_recovery:'Reprise au démarrage',startup:'Démarrage','schedule-retry':'Nouvel essai planifié',api:'API',retry:'Nouvel essai',automation:'Automatisation'};
// COPY-03: job cards name what ran (source name, or the automatic work in words).
const JOB_NAMES={'link-health':'Contrôle automatique des liens','link-refresh':'Mise à jour des exports après un changement de lien','catalog-recovery':'Reprise du catalogue au démarrage','identity-igdb':'Passe d’identité Steam/IGDB'};
function jobDisplayName(slug){const s=String(slug||'');if(JOB_NAMES[s])return esc(JOB_NAMES[s]);const name=typeof opsSourceName==='function'?opsSourceName(s):s;return `<span translate="no">${esc(name)}</span>`}
function jobPlainName(slug){const s=String(slug||'');return JOB_NAMES[s]||(typeof opsSourceName==='function'?opsSourceName(s):s)}
function originLabel(o){const k=String(o||'manual').toLowerCase();return FR_ORIGIN[k]||String(o||'')}
function sqlUtc(v){const raw=String(v||'');return /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(raw)?raw.replace(' ','T')+'Z':raw}
function jobDuration(j){const a=Date.parse(sqlUtc(j.started_at)),b=Date.parse(sqlUtc(j.finished_at));return Number.isFinite(a)&&Number.isFinite(b)&&b>=a?fmtDuration((b-a)/1000):''}
// Non-blocking feedback (the toast stack of console_203.js), alert() only as a last resort.
function notify(message,tone='success'){const t=window.gshUX?.toast;if(typeof t==='function')t(String(message||''),tone);else alert(String(message||''))}
function formatDate(v){
  if(!v)return '—';
  // v0.1.212: SQLite CURRENT_TIMESTAMP values (« 2026-11-07 14:25:25 ») are UTC. Read as local
  // time they were shown 1–2 h early next to the real local times of the same page.
  const d=new Date(sqlUtc(v));
  if(Number.isNaN(d.getTime()))return v;
  return d.toLocaleString('fr-FR',{dateStyle:'short',timeStyle:'short'});
}
function fmtDuration(s){
  if(s===null||s===undefined)return '—';
  s=Math.round(Number(s));
  if(s<60)return `${s}s`;
  if(s<3600)return `${Math.floor(s/60)}m ${s%60}s`;
  return `${Math.floor(s/3600)}h ${Math.floor((s%3600)/60)}m`;
}
function fmtBytes(n){
  n=Number(n||0);
  if(!Number.isFinite(n)||n<=0)return '0 o';
  // 0.1.305: same French notation as the other dashboard figures (74,2 %, 2 691).
  const u=['o','Kio','Mio','Gio','Tio'];let i=0;
  while(n>=1024&&i<u.length-1){n/=1024;i++}
  return `${n.toLocaleString('fr-FR',{minimumFractionDigits:i?1:0,maximumFractionDigits:i?1:0})} ${u[i]}`;
}

function inputFor(f,v){
  return inputForRaw(f,v??f.default??'');
}
function inputForRaw(f,val){
  if(f.kind==='bool')return `<input type="checkbox" data-key="${f.key}" ${val?'checked':''}>`;
  if(f.kind==='textarea')return `<textarea data-key="${f.key}" ${f.secret?'data-secret="1"':''}>${f.secret&&val?'':esc(val)}</textarea>`;
  const bounds=f.kind==='number'?`${f.minimum!==null&&f.minimum!==undefined?` min="${f.minimum}"`:''}${f.maximum!==null&&f.maximum!==undefined?` max="${f.maximum}"`:''}${f.step!==null&&f.step!==undefined?` step="${f.step}"`:''}`:'';
  return `<input data-key="${esc(f.key)}" ${f.secret?'data-secret="1"':''} type="${f.secret?'password':f.kind==='number'?'number':'text'}" value="${f.secret&&val?'':esc(val)}" placeholder="${f.secret&&val?'•••••••• — laisser vide pour conserver':''}"${bounds}>`;
}

// S6/S7: bounds, default value and « Rétablir » under a field; advanced fields folded.
function isDefaultValue(f,v){
  if(v===undefined||v===null)return true;
  const d=f.default;
  if(f.kind==='bool')return !!v===!!d;
  if(f.kind==='number')return d!==undefined&&d!==null&&String(v)!==''&&Number(v)===Number(d);
  return String(v??'')===String(d??'');
}
function fieldHtml(f,value,slug){
  if(f.kind==='choices')return choicesBlock(f,value,slug);
  const parts=[`<span>${esc(f.label||f.key)}</span>`,inputFor(f,value)],after=[];
  if(f.help)parts.push(`<small class="muted">${esc(f.help)}</small>`);
  const hasMin=f.minimum!==null&&f.minimum!==undefined,hasMax=f.maximum!==null&&f.maximum!==undefined;
  if(f.kind==='number'&&hasMin&&hasMax)parts.push(`<small class="muted field-bounds">De ${esc(Number(f.minimum).toLocaleString('fr-FR'))} à ${esc(Number(f.maximum).toLocaleString('fr-FR'))}</small>`);
  if(!f.secret&&f.default!==undefined&&f.default!==null&&!isDefaultValue(f,value)){
    const shown=f.kind==='bool'?(f.default?'activé':'désactivé'):(String(f.default)===''?'vide':String(f.default));
    after.push(`<small class="muted field-default">Par défaut : <span translate="no">${esc(shown)}</span> · <button type="button" class="link-button" data-reset-field="${esc(f.key)}">Rétablir</button></small>`);
  }
  // S2: a saved secret can be cleared on purpose (sent as null); an empty box keeps it.
  const saved=value??f.default??'';
  if(f.secret&&saved&&f.kind!=='bool')after.push(`<label class="secret-clear"><input type="checkbox" data-clear-secret="${esc(f.key)}"> Effacer la valeur enregistrée</label>`);
  // No button or second label inside the field's <label>: they follow it.
  return `<label class="field" data-field="${esc(f.key)}">${parts.join('')}</label>${after.join('')}`;
}
function sourceFieldsHtml(fields,config,slug){
  if(!fields.length)return '<p class="muted small">Aucun réglage supplémentaire pour cette source.</p>';
  const basic=fields.filter(f=>!f.advanced),advanced=fields.filter(f=>f.advanced);
  let html=basic.map(f=>fieldHtml(f,config[f.key],slug)).join('');
  if(advanced.length){
    const open=advanced.some(f=>f.kind!=='choices'&&!f.secret&&!isDefaultValue(f,config[f.key]));
    html+=`<details class="source-advanced"${open?' open':''}><summary>Réglages avancés (${advanced.length})</summary>${advanced.map(f=>fieldHtml(f,config[f.key],slug)).join('')}</details>`;
  }
  return html;
}
function resetFieldToDefault(button){
  const card=button.closest('[data-plugin]'),key=button.dataset.resetField;
  const slug=card?.dataset.plugin,p=(pluginCache||[]).find(x=>x.slug===slug);
  const f=(p?.fields||[]).find(x=>x.key===key);const el=card?.querySelector(`[data-key="${CSS.escape(key)}"]`);
  if(!f||!el)return;
  if(el.type==='checkbox')el.checked=!!f.default;else el.value=f.default??'';
  el.dispatchEvent(new Event('input',{bubbles:true}));
  button.closest('.field-default')?.remove();
  el.focus();
}
document.addEventListener('click',e=>{const b=e.target.closest('[data-reset-field]');if(b){e.preventDefault();resetFieldToDefault(b)}});

// 0.1.421: a list the source fills itself (indexers of Prowlarr or Jackett…), ticked by the
// member. The ticked values live in a hidden field (JSON) so saving and the « modified »
// marker work as for the other settings.
function choicesBlock(f,value,slug){
  const list=Array.isArray(value)?value.filter(x=>typeof x==='string'):[];
  const boxes=list.map(v=>choiceBox(v,v,'',true)).join('');
  return `<div class="field field-choices" data-choices-for="${esc(f.key)}"><span>${esc(f.label||f.key)}</span><input type="hidden" data-key="${esc(f.key)}" data-choices="1" value="${esc(JSON.stringify(list))}"><div class="choices-toolbar"><button type="button" class="secondary" onclick="loadChoices(${jsArg(slug)},${jsArg(f.key)},this)">Charger la liste</button><input type="search" class="choices-filter" placeholder="Filtrer" aria-label="Filtrer la liste" hidden><span class="muted small choices-status" role="status" aria-live="polite">${list.length} sélectionné(s)</span></div><div class="choices-list" role="group" aria-label="${esc(f.label||f.key)}">${boxes||'<p class="muted small choices-empty">Rien de sélectionné. Saisis l’adresse et la clé, puis charge la liste.</p>'}</div>${f.help?`<small class="muted">${esc(f.help)}</small>`:''}</div>`;
}
function choiceBox(value,label,detail,checked){
  return `<label class="choice-row"><input type="checkbox" value="${esc(value)}" ${checked?'checked':''} onchange="syncChoices(this)"><span class="choice-label" translate="no">${esc(label)}</span>${detail?`<small class="muted choice-detail">${esc(detail)}</small>`:''}</label>`;
}
function syncChoices(el){
  const block=el.closest('.field-choices');if(!block)return;
  const hidden=block.querySelector('input[data-choices]');
  const values=[...block.querySelectorAll('.choices-list input[type=checkbox]:checked')].map(x=>x.value);
  hidden.value=JSON.stringify(values);
  block.querySelector('.choices-status').textContent=`${values.length} sélectionné(s)`;
  hidden.dispatchEvent(new Event('input',{bubbles:true}));
}
async function loadChoices(slug,key,button){
  const card=$(`[data-plugin="${slug}"]`),block=button.closest('.field-choices'),status=block.querySelector('.choices-status');
  const cfg={};
  card.querySelectorAll('[data-key]').forEach(el=>{
    if(el.dataset.choices)return;
    let v=el.type==='checkbox'?el.checked:el.value;
    if(el.type==='number'&&v!=='')v=Number(v);
    if(el.dataset.secret&&v==='')return;
    cfg[el.dataset.key]=v;
  });
  const chosen=new Set(JSON.parse(block.querySelector('input[data-choices]').value||'[]'));
  button.disabled=true;status.textContent='Lecture de la liste…';
  try{
    const r=await fetch(`/api/plugins/${encodeURIComponent(slug)}/choices/${encodeURIComponent(key)}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:cfg})});
    const data=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(data?.detail?.message||sourcePackageError(data,r.status));
    const known=new Set(data.items.map(i=>i.value));
    const rows=data.items.map(i=>choiceBox(i.value,i.label,i.detail||'',chosen.has(i.value)));
    for(const v of chosen)if(!known.has(v))rows.push(choiceBox(v,v,'Absent de la liste lue',true));
    block.querySelector('.choices-list').innerHTML=rows.join('')||'<p class="muted small choices-empty">La liste est vide.</p>';
    const filter=block.querySelector('.choices-filter');filter.hidden=data.items.length<12;
    filter.oninput=()=>{const q=filter.value.trim().toLowerCase();block.querySelectorAll('.choice-row').forEach(row=>{row.hidden=q&&!row.textContent.toLowerCase().includes(q)})};
    status.textContent=`${data.count} dans la liste · ${chosen.size} sélectionné(s)`;
  }catch(e){status.textContent='Liste illisible : '+e.message}
  finally{button.disabled=false}
}

// 0.1.408: a name chosen for the console; catalogues and clients keep the source's own.
function renameBlock(p,slug){
  return `<div class="source-rename"><label class="field"><span>Nom affiché</span><input type="text" class="rename-input" maxlength="80" value="${esc(p.customName?p.name:'')}" placeholder="${esc(p.originalName||p.name||slug)}"></label><button type="button" class="secondary" onclick="renamePlugin(${jsArg(slug)},this)">Renommer</button><small class="muted">Le nouveau nom est montré partout, GameDeck et ROMDeck compris ; l’identifiant <code>${esc(slug)}</code> ne change pas, les jeux installés gardent leur source. Vide : nom d’origine.</small></div>`;
}
async function renamePlugin(slug,button){
  const input=button.closest('.source-rename').querySelector('.rename-input');
  button.disabled=true;
  try{
    const x=await api(`/api/plugins/${encodeURIComponent(slug)}/name`,{method:'POST',body:JSON.stringify({name:input.value})});
    notify(x.customName?`Source renommée : ${x.name}`:`Nom d’origine rétabli : ${x.name}`,'success');
    await loadPlugins({force:true});
  }catch(e){notify('❌ '+e.message,'error')}
  finally{button.disabled=false}
}
// 0.1.408: sign a source in to its site once; only the session cookies are kept.
function accountLoginBlock(p,slug,config){
  if(!p.account_login)return '';
  const saved=config.account_session_saved_at?`Session enregistrée le ${esc(formatDate(config.account_session_saved_at))}. GameSourceHub la garde à jour à chaque scan.`:'Aucune session enregistrée par connexion.';
  return `<div class="source-account"><b>Compte du site</b><p class="muted small">${esc(p.account_login_help||'')}</p><p class="small source-account-saved">${saved}</p><div class="source-account-fields"><label class="field"><span>Identifiant</span><input type="text" class="account-user" autocomplete="off" spellcheck="false"></label><label class="field"><span>Mot de passe</span><input type="password" class="account-pass" autocomplete="new-password"></label></div><div class="actions"><button type="button" class="secondary" onclick="${p.account_login_mode==='captcha'?'signinPlugin':'loginPlugin'}(${jsArg(slug)},this)">Se connecter</button><span class="account-status muted small" role="status" aria-live="polite"></span></div>${p.account_login_mode==='captcha'?`<div class="account-captcha" hidden><p class="small">Le site demande une vérification. Réponds-y ici comme sur le site : clique dans l’image, ou fais glisser l’élément à déplacer en gardant le bouton appuyé. Rien n’est résolu à ta place.</p><div class="account-captcha-frame"><img class="account-captcha-image" alt="Vérification du site" tabindex="0" draggable="false"><svg class="account-captcha-trace" viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg></div><div class="actions"><button type="button" class="secondary" data-signin="frame">Nouvelle image</button><button type="button" class="secondary" data-signin="cancel">Annuler</button><span class="account-captcha-time muted small"></span></div></div>`:''}</div>`;
}
// 0.1.411: sign-in forms that ask a CAPTCHA. The server's browser fills the form; the member
// answers the CAPTCHA from its image; GameSourceHub sends the form and keeps the session.
const SIGNINS={};
async function signinCall(slug,action,body){
  const r=await fetch(`/api/plugins/${encodeURIComponent(slug)}/login/${action}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
  const data=await r.json().catch(()=>({}));
  if(!r.ok){const e=new Error(sourcePackageError(data,r.status));e.code=data?.detail?.code;throw e}
  return data;
}
// 0.1.445: tell the server to close its browser when the sign-in is abandoned (page left,
// reloaded or timed out) instead of keeping it until its own 3-minute limit.
function signinRelease(slug){
  const s=SIGNINS[slug];if(!s)return;
  try{fetch(`/api/plugins/${encodeURIComponent(slug)}/login/cancel`,{method:'POST',keepalive:true,headers:{'Content-Type':'application/json'},body:JSON.stringify({sessionId:s.id,lease:s.lease})}).catch(()=>{})}catch(e){}
}
window.addEventListener('pagehide',()=>{for(const slug of Object.keys(SIGNINS))signinRelease(slug)});
function signinStop(slug,message){
  const s=SIGNINS[slug];if(!s)return;
  clearInterval(s.clock);clearTimeout(s.refresh);delete SIGNINS[slug];
  s.panel.hidden=true;s.image.removeAttribute('src');s.button.disabled=false;
  if(message!==undefined)s.status.textContent=message;
}
// Position in the image, from 0 to 1 on each axis.
function signinPoint(image,ev){
  const r=image.getBoundingClientRect();if(!r.width||!r.height)return null;
  return [Math.min(1,Math.max(0,(ev.clientX-r.left)/r.width)),Math.min(1,Math.max(0,(ev.clientY-r.top)/r.height))];
}
// The server accepts 2 to 24 points per drag: keep the first, the last and evenly spaced ones.
function signinPath(points){
  if(points.length<=24)return points;
  const out=[];
  for(let i=0;i<24;i++)out.push(points[Math.round(i*(points.length-1)/23)]);
  return out;
}
async function signinStep(slug,action,body){
  const s=SIGNINS[slug];if(!s||s.busy)return;
  s.busy=true;clearTimeout(s.refresh);
  let stale=false;
  try{
    const frame=await signinCall(slug,action,{sessionId:s.id,lease:s.lease,...(body||{})});
    if(action==='cancel'){signinStop(slug,'Connexion annulée.');return}
    await signinShow(slug,frame);
  }catch(e){
    if(e.code==='human_frame_stale'&&action!=='frame')stale=true;
    else signinStop(slug,'❌ '+e.message);
  }finally{if(SIGNINS[slug])SIGNINS[slug].busy=false}
  if(stale)await signinStep(slug,'frame');
}
async function signinShow(slug,frame){
  const s=SIGNINS[slug];if(!s)return;
  if(frame.state==='ready_to_send'){
    s.panel.hidden=true;s.status.textContent='⏳ Vérification acceptée : envoi du formulaire…';
    try{
      const data=await signinCall(slug,'send',{sessionId:s.id,lease:s.lease});
      s.box.querySelector('.source-account-saved').textContent=`Session enregistrée le ${formatDate(data.savedAt)}. GameSourceHub la garde à jour à chaque scan.`;
      signinStop(slug,'✅ Connecté : session enregistrée.');
    }catch(e){signinStop(slug,'❌ '+e.message)}
    return;
  }
  if(frame.state!=='interaction_required'||!frame.imageBase64){signinStop(slug,'❌ Vérification impossible à afficher ici.');return}
  s.frameId=frame.frameId;
  s.image.src=`data:${frame.mediaType||'image/png'};base64,${frame.imageBase64}`;
  s.image.style.width=`${Number(frame.width)||300}px`;s.image.style.maxWidth='100%';
  s.panel.hidden=false;s.status.textContent='Vérification demandée par le site.';
  // A click often opens a picture challenge a moment later: fetch the box again once.
  if(s.clicked){s.clicked=false;const later=()=>{s.refresh=setTimeout(()=>{if(SIGNINS[slug]?.dragging)later();else signinStep(slug,'frame')},1500)};later()}
}
async function signinPlugin(slug,button){
  const box=button.closest('.source-account'),status=box.querySelector('.account-status');
  const user=box.querySelector('.account-user'),pass=box.querySelector('.account-pass');
  if(!user.value||!pass.value){status.textContent='Identifiant et mot de passe requis.';return}
  if(SIGNINS[slug])return;
  const panel=box.querySelector('.account-captcha'),image=box.querySelector('.account-captcha-image'),clock=box.querySelector('.account-captcha-time');
  button.disabled=true;status.textContent='⏳ Ouverture de la page de connexion du site…';
  let started;
  try{started=await signinCall(slug,'start',{username:user.value,password:pass.value})}
  catch(e){pass.value='';button.disabled=false;status.textContent='❌ '+e.message;return}
  pass.value='';
  const s=SIGNINS[slug]={id:started.sessionId,lease:started.lease,box,panel,image,status,button,busy:false,clicked:false,
    ends:Date.now()+1000*(Number(started.expiresInSeconds)||180)};
  const tick=()=>{const left=Math.max(0,Math.round((s.ends-Date.now())/1000));clock.textContent=`${left} s restantes`;if(!left){signinRelease(slug);signinStop(slug,'Temps écoulé : recommencer.')}};
  tick();s.clock=setInterval(tick,1000);
  // A click, or a drag (press, move, release) for the boxes that ask to move a piece. The image
  // does not follow the pointer: the line drawn on it shows the path that will be replayed.
  const trace=box.querySelector('.account-captcha-trace polyline');
  let drag=null;
  const traceTo=points=>trace.setAttribute('points',points.map(p=>p.join(',')).join(' '));
  image.onpointerdown=ev=>{
    if(ev.pointerType==='mouse'&&ev.button!==0)return;
    const p=signinPoint(image,ev);if(!p)return;
    ev.preventDefault();
    drag={points:[p],x:ev.clientX,y:ev.clientY,moved:false};s.dragging=true;
    try{image.setPointerCapture(ev.pointerId)}catch(e){}
    traceTo(drag.points);
  };
  image.onpointermove=ev=>{
    if(!drag)return;
    const p=signinPoint(image,ev);if(!p)return;
    if(Math.abs(ev.clientX-drag.x)+Math.abs(ev.clientY-drag.y)>4)drag.moved=true;
    const last=drag.points[drag.points.length-1];
    if(Math.abs(p[0]-last[0])+Math.abs(p[1]-last[1])>0.004){drag.points.push(p);traceTo(drag.points)}
  };
  image.onpointerup=ev=>{
    if(!drag)return;
    const d=drag;drag=null;s.dragging=false;
    const p=signinPoint(image,ev);if(p)d.points.push(p);
    traceTo([]);
    if(s.busy){status.textContent='Action en cours : recommencer dans un instant.';return}
    s.clicked=true;
    if(d.moved&&d.points.length>=2)signinStep(slug,'input',{frameId:s.frameId,action:'drag',points:signinPath(d.points)});
    else signinStep(slug,'input',{frameId:s.frameId,action:'click',x:d.points[0][0],y:d.points[0][1]});
  };
  image.onpointercancel=()=>{drag=null;s.dragging=false;traceTo([])};
  image.ondragstart=ev=>ev.preventDefault();
  panel.querySelector('[data-signin="frame"]').onclick=()=>signinStep(slug,'frame');
  panel.querySelector('[data-signin="cancel"]').onclick=()=>signinStep(slug,'cancel');
  await signinShow(slug,started.frame);
}
async function loginPlugin(slug,button){
  const box=button.closest('.source-account'),status=box.querySelector('.account-status');
  const user=box.querySelector('.account-user'),pass=box.querySelector('.account-pass');
  if(!user.value||!pass.value){status.textContent='Identifiant et mot de passe requis.';return}
  button.disabled=true;status.textContent='⏳ Connexion au forum…';
  try{
    const r=await fetch(`/api/plugins/${encodeURIComponent(slug)}/login`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:user.value,password:pass.value})});
    pass.value='';
    const data=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(sourcePackageError(data,r.status));
    status.textContent='✅ Connecté : session enregistrée.';
    box.querySelector('.source-account-saved').textContent=`Session enregistrée le ${formatDate(data.savedAt)}. GameSourceHub la garde à jour à chaque scan.`;
  }catch(e){pass.value='';status.textContent='❌ '+e.message}
  finally{button.disabled=false}
}
// 0.1.407: sources are extensions (data/sources): list, export, import, remove, reload.
async function loadSourcePackages(){
  const list=$('#source-packages-list'),count=$('#source-packages-count'),help=$('#source-package-token-help');
  if(!list)return;
  const x=await api('/api/source-packages');
  const pkgs=Array.isArray(x.packages)?x.packages:[];
  const broken=pkgs.filter(p=>p.status!=='loaded').length;
  if(count)count.textContent=`${pkgs.length} extension${pkgs.length>1?'s':''} · ${Number(x.sources)||0} source${Number(x.sources)>1?'s':''}${broken?` · ${broken} en erreur`:''}`;
  if(help)help.textContent=x.consoleImport==='token'?'Le jeton défini dans GSH_SOURCE_INSTALL_TOKEN sur le serveur.':x.consoleImport==='authenticated'?'Console protégée par GSH_AUTH_TOKEN : jeton inutile.':'Fermé : aucun GSH_SOURCE_INSTALL_TOKEN sur le serveur. En ligne de commande : python -m app.source_packages import FICHIER';
  const libs=pkgs.filter(p=>p.kind==='library').length;
  if(count)count.textContent+=libs?` · ${libs} bibliothèque${libs>1?'s':''} partagée${libs>1?'s':''}`:'';
  list.innerHTML=pkgs.length?`<div class="actions source-packages-selection"><button type="button" class="secondary" onclick="exportSelectedPackages()">Exporter la sélection</button><span class="muted small">Chaque export inclut les bibliothèques dont la source a besoin.</span></div><table class="source-packages-table"><thead><tr><th><input type="checkbox" aria-label="Tout sélectionner" onchange="document.querySelectorAll('.source-package-pick').forEach(x=>x.checked=this.checked)"></th><th>Extension</th><th>Version</th><th>Sources</th><th>État</th><th></th></tr></thead><tbody>${pkgs.map(p=>`<tr><td>${p.status==='loaded'?`<input type="checkbox" class="source-package-pick" value="${esc(p.id)}" aria-label="Choisir ${esc(p.name||p.id)}">`:''}</td><td><b>${esc(p.name||p.id)}</b><br><span class="muted small">${esc(p.id)}${p.kind==='library'?' · bibliothèque partagée':''}${p.origin==='dev'?' · développement':''}${(p.requires?.extensions||[]).length?` · utilise ${(p.requires.extensions).map(esc).join(', ')}`:''}</span></td><td>${esc(p.version||'—')}</td><td class="small">${(p.sources||[]).map(s=>`<code>${esc(s)}</code>`).join(' ')||(p.kind==='library'?'<span class="muted">code partagé</span>':'—')}</td><td>${p.status==='loaded'?statusPill('ok','Chargée'):`${statusPill('error','Erreur')}<div class="warn small">${esc(p.error||'')}</div>`}</td><td class="actions">${p.status==='loaded'?`<a class="button-link secondary" href="/api/source-packages/${encodeURIComponent(p.id)}/export" download>Exporter</a>`:''}${p.origin==='installed'?`<button class="secondary" type="button" onclick="removeSourcePackage(${jsArg(p.id)})">Retirer</button>`:''}</td></tr>`).join('')}</tbody></table>`:'<p class="muted">Aucune extension installée.</p>';
}
function exportSelectedPackages(){
  const ids=[...document.querySelectorAll('.source-package-pick:checked')].map(x=>x.value);
  const status=$('#source-packages-status');
  if(!ids.length){if(status)status.textContent='Cocher au moins une extension.';return}
  location.href='/api/source-packages/export?ids='+encodeURIComponent(ids.join(','));
}
function sourcePackageError(data,status){
  const d=data&&data.detail;
  return (d&&typeof d==='object'&&d.message)?d.message:(typeof d==='string'?d:`HTTP ${status}`);
}
async function importSourcePackage(ev){
  ev.preventDefault();
  const file=$('#source-package-file')?.files?.[0],status=$('#source-packages-status');
  if(!file)return;
  const q=new URLSearchParams({replace:$('#source-package-replace')?.checked?'true':'false',settings:$('#source-package-settings')?.value||'missing'});
  if(status)status.textContent='⏳ Installation…';
  try{
    const r=await fetch('/api/source-packages/import?'+q,{method:'POST',headers:{'Content-Type':'application/zip','X-GSH-Install-Token':$('#source-package-token')?.value||''},body:await file.arrayBuffer()});
    const data=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(sourcePackageError(data,r.status));
    const label={installed:'installée',replaced:'remplacée',unchanged:'déjà à jour',kept_installed:'version installée gardée'};
    const done=(data.installed||[]).map(x=>`${x.id} ${x.version} (${label[x.state]||x.state||'installée'})${x.settingsApplied?.length?` · réglages : ${x.settingsApplied.join(', ')}`:''}`);
    if(status)status.textContent='✅ '+done.join(' · ');
    $('#source-package-import')?.reset();
    await loadPlugins({force:true});
  }catch(e){if(status)status.textContent='❌ '+e.message}
}
async function removeSourcePackage(id){
  if(!confirm(`Retirer l’extension ${id} ?\n\nSon code est supprimé du serveur. Ses réglages et les jeux déjà collectés restent ; la réinstaller les retrouve.`))return;
  const status=$('#source-packages-status');
  try{
    const r=await fetch(`/api/source-packages/${encodeURIComponent(id)}`,{method:'DELETE',headers:{'X-GSH-Install-Token':$('#source-package-token')?.value||''}});
    const data=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(sourcePackageError(data,r.status));
    if(status)status.textContent=`✅ ${id} retirée`;
    await loadPlugins({force:true});
  }catch(e){if(status)status.textContent='❌ '+e.message}
}
async function reloadSourcePackages(){
  const status=$('#source-packages-status');
  try{
    const x=await api('/api/source-packages/reload',{method:'POST',body:'{}'});
    const parts=[];if(x.added?.length)parts.push('ajoutées : '+x.added.join(', '));if(x.reloaded?.length)parts.push('rechargées : '+x.reloaded.join(', '));if(x.skippedRunning?.length)parts.push('scan en cours, plus tard : '+x.skippedRunning.join(', '));
    if(status)status.textContent='✅ '+(parts.join(' · ')||'Aucun changement');
    await loadPlugins({force:true});
  }catch(e){if(status)status.textContent='❌ '+e.message}
}
function hydraPluginExtra(p){
  if(p.slug!=='hydra-sources')return '';
  return `<div class="info-box compact-info"><b>Sources Hydra JSON</b><br>Ajoute des URL JSON ou des miroirs configurés par toi. Si un CDN comme Cloudflare refuse les requêtes serveur, importe un snapshot JSON téléchargé depuis ton navigateur : GameSourceHub le fusionnera de la même façon, sans contourner le challenge. Les doublons sont fusionnés par BTIH/URL, jamais uniquement par titre.</div>
  <div class="hydra-snapshot-box"><div class="schedule-head"><div><h3>Snapshots Hydra locaux</h3><span class="muted">Fallback fiable pour les feeds qui bloquent les requêtes serveur.</span></div><button class="secondary" type="button" onclick="loadHydraSnapshots()">Actualiser</button></div>
  <label class="field"><span>Importer un ou plusieurs JSON Hydra</span><input id="hydra-snapshot-files" type="file" accept="application/json,.json" multiple></label>
  <div class="actions"><button type="button" onclick="uploadHydraSnapshots()">Importer les snapshots</button></div>
  <div id="hydra-snapshot-status" class="muted small"></div><div id="hydra-snapshot-list" class="snapshot-list"></div></div>`;
}

// v0.1.212: state of the last scan inside each source card (one /api/source-health call per load).
async function fillSourceStatus(){
  const boxes=$$('[data-source-status]');
  if(!boxes.length)return;
  const rows=await api('/api/source-health');
  if(typeof rememberSourceHealth==='function')rememberSourceHealth(rows);
  const bySlug=new Map((Array.isArray(rows)?rows:[]).map(h=>[h.slug,h]));
  for(const box of boxes){
    const h=bySlug.get(box.dataset.sourceStatus);
    if(!h){box.hidden=true;continue}
    const parts=[statusPill(h.status)];
    const items=Number(h.manifest?.items||0);
    if(h.last_attempt_at)parts.push(`<span>Dernier scan ${esc(formatDate(h.last_attempt_at))}${h.last_attempt_mode?' · '+esc(modeLabel(h.last_attempt_mode)):''}</span>`);
    if(items)parts.push(`<span>${esc(items.toLocaleString('fr-FR'))} entrée(s)</span>`);
    if(Number(h.consecutive_failures))parts.push(`<span class="warn">${Number(h.consecutive_failures)} échec(s) de suite</span>`);
    if(typeof sourceCauseHtml==='function'&&Number(h.consecutive_failures))parts.push(sourceCauseHtml(h));
    box.innerHTML=parts.join('');
    box.hidden=false;
  }
}
async function loadPlugins({showStatus=false,force=false}={}){
  if(window.gshUX?.beforeReloadSources?.({force})===false)return pluginCache;
  const status=$('#sources-status'), gameBox=$('#plugin-grid-game'), romBox=$('#plugin-grid-rom');
  if(status&&(showStatus||!pluginCache.length))status.textContent='⏳ Chargement des sources…';
  try{
    const ps=await api('/api/plugins');
    if(!Array.isArray(ps))throw new Error('Réponse /api/plugins invalide');
    pluginCache=ps;
    const renderPlugin=p=>{
      try{
        const slug=String(p?.slug||'').trim();
        if(!slug)throw new Error('slug manquant');
        const fields=Array.isArray(p?.fields)?p.fields:[];
        const config=(p?.config&&typeof p.config==='object')?p.config:{};
        // 0.1.380: every source offers « Scan complet », which reads the whole site
        // (no page budget, no partial cache). Snapshot sources keep their refresh button.
        // 0.1.445: the routine scan is the primary action; both ask an inline confirmation
        // (last duration, work running now) before posting the same body as before.
        const completeButton=`<button class="secondary" title="Lit le site jusqu’à sa dernière page. Peut durer plusieurs heures ; à lancer seul." onclick="askScan(${jsArg(slug)},'full',{exhaustive:true},this)">Scan complet</button>`;
        const scanButtons=p.authoritative_snapshot
          ? `<button class="good" onclick="askScan(${jsArg(slug)},'full',{},this)">${esc(p.incremental_label||'Mettre à jour')}</button>${completeButton}`
          : `<button class="good" onclick="askScan(${jsArg(slug)},'incremental',{},this)">${esc(p.incremental_label||'Mettre à jour')}</button>${completeButton}`;
        const domain=p.domain==='rom'?'<span class="badge mini">ROM</span>':'<span class="badge mini">PC</span>';
        return `<div class="card" data-plugin="${esc(slug)}"><div class="switch"><input class="enabled" type="checkbox" aria-label="Activer la source ${esc(p.name||slug)}" ${p.enabled!==false?'checked':''}><h4>${esc(p.name||slug)}</h4>${p.customName?`<span class="muted small source-original-name" title="Nom d’origine de la source">${esc(p.originalName||'')}</span>`:''}${domain}${p.schedules?`<span class="badge mini">${Number(p.schedules)||0} auto</span>`:''}</div><p class="desc" title="${esc(p.description||'')}">${esc(p.description||'')}</p><div class="source-status" data-source-status="${esc(slug)}" hidden></div>${p.config_error?`<p class="warn">⚠️ Ancienne configuration illisible : ${esc(p.config_error)}. Corrige les champs puis clique Enregistrer.</p>`:''}<details class="source-config-details" data-source-config><summary>Paramétrer la source <span class="source-field-count">${fields.length} réglage(s)</span></summary><div class="source-config-body"><p class="muted small">${esc(p.description||'')}</p>${renameBlock(p,slug)}${p.package?.id?`<p class="muted small source-package-line">Extension <b>${esc(p.package.name||p.package.id)}</b> ${esc(p.package.version||'')}${p.package.origin==='dev'?' · dossier de développement':''} · <a href="/api/source-packages/${encodeURIComponent(p.package.id)}/export" download>Exporter l’extension</a></p>`:''}${accountLoginBlock(p,slug,config)}${hydraPluginExtra(p)}${sourceFieldsHtml(fields,config,slug)}</div></details><div class="source-save-indicator" role="status" aria-live="polite"></div><div class="actions"><button data-source-save onclick="savePlugin(${jsArg(slug)})">Enregistrer</button><button class="secondary source-reset-button" type="button" onclick="window.gshUX?.resetSource(${jsArg(slug)})" hidden>Annuler</button>${scanButtons}<button class="secondary" onclick="planPlugin(${jsArg(slug)})">Planifier</button></div></div>`;
      }catch(e){
        return `<div class="card error-card"><b>${esc(p?.name||p?.slug||'Source invalide')}</b><p class="warn">Définition de source invalide : ${esc(e.message)}</p></div>`;
      }
    };
    const games=ps.filter(p=>p.domain!=='rom'), roms=ps.filter(p=>p.domain==='rom');
    const none='<div class="card warn-card">Aucune source installée. GameSourceHub est livré sans source : importe une extension (<code>.gshsource</code>) dans « Extensions de sources », ou écris la tienne avec le guide <code>docs/SOURCES.md</code>.</div>';
    if(gameBox)gameBox.innerHTML=games.length?games.map(renderPlugin).join(''):(ps.length?'<p class="muted">Aucune source PC installée.</p>':none);
    if(romBox)romBox.innerHTML=roms.length?roms.map(renderPlugin).join(''):'<p class="muted">Aucune source ROM installée.</p>';
    refreshScheduleSourceOptions();
    syncScheduleModeOptions();
    if(typeof window.applySourcesFilters==='function')window.applySourcesFilters();
    window.gshUX?.afterSourcesLoaded?.();
    fillSourceStatus().catch(()=>{});
    if(status)status.textContent=`✅ ${games.length} source(s) PC · ${roms.length} source(s) ROM`;
    if(ps.some(p=>p.slug==='hydra-sources'))loadHydraSnapshots().catch(()=>{});
    loadSourcePackages().catch(()=>{});
    return ps;
  }catch(e){
    pluginCache=[];
    const message=`❌ Impossible de charger les sources : ${e.message}`;
    if(status)status.textContent=message;
    if(gameBox)gameBox.innerHTML=`<div class="card error-card"><b>Sources indisponibles</b><p class="warn">${esc(e.message)}</p><div class="actions"><button type="button" onclick="loadPlugins({showStatus:true})">Réessayer</button></div></div>`;
    if(romBox)romBox.innerHTML='<p class="muted">Les sources ROM seront chargées avec les sources PC.</p>';
    refreshScheduleSourceOptions();
    throw e;
  }
}

function gameDeckStatusClass(row){
  const code=Number(row?.status_code||0),ready=String(row?.readiness||'').toLowerCase();
  if(code===429)return 'warning';
  if(code>=400||ready==='broken')return 'error';
  if(ready==='interactive')return 'warning';
  if(ready==='ready'||(code>=200&&code<400))return 'ok';
  return '';
}
function cacheStatusClass(v){v=String(v||'').toLowerCase();if(v==='hit'||v==='coalesced')return 'ok';if(v==='stale'||v==='refresh')return 'warning';if(v==='miss')return '';return ''}
function gameDeckSeverity(row){const code=Number(row?.status_code||0),ms=Number(row?.duration_ms||0),out=String(row?.outcome||'').toLowerCase();if(code>=400||out==='response_interrupted'||out.includes('error')||out.includes('broken'))return 'error';if(out==='client_disconnected'||code===0)return 'warning';if(ms>=2000||out.includes('fallback')||String(row?.cache_status||'')==='stale')return 'warning';return 'ok'}
function renderGameDeckActivityRow(row){
  const diagnostic=row.diagnostic||(()=>{try{const d=JSON.parse(row.detail||'');return d.v===1?d:null}catch{return null}})();
  const traceCopy=diagnostic&&/^[a-f0-9]{32}$/.test(diagnostic.traceId||'')?` <button type="button" class="secondary small" data-trace-id="${esc(diagnostic.traceId)}" onclick="copyGameDeckTrace(this)">Copier la trace</button>`:'';
  const diagnosticHtml=diagnostic?`<div class="gamedeck-event-meta"><span><b>Trace :</b> <code>${esc(diagnostic.traceId||'')}</code>${traceCopy}</span>${diagnostic.errorCode?`<span><b>Code :</b> ${esc(diagnostic.errorCode)}</span>`:''}${diagnostic.validationField?`<span><b>Champ refusé :</b> ${esc(diagnostic.validationField)} ${esc(diagnostic.validationType||'')}</span>`:''}${diagnostic.operationId?`<span><b>Opération :</b> <code>${esc(diagnostic.operationId)}</code></span>`:''}${diagnostic.selectionHash?`<span><b>Contexte :</b> <code>${esc(diagnostic.selectionHash)}</code></span>`:''}<span><b>Serveur :</b> ${esc(diagnostic.serverVersion||'')}</span>${diagnostic.catalogRevision?`<span><b>Révision :</b> <code>${esc(diagnostic.catalogRevision)}</code></span>`:''}</div>`:'';
  const target=row.target_host?`<span><b>Cible :</b> ${esc(row.target_host)}</span>`:'';
  const finalHost=row.final_host?`<span><b>Final :</b> ${esc(row.final_host)}</span>`:'';
  const resolver=row.resolver?`<span><b>Resolver :</b> ${esc(row.resolver)}</span>`:'';
  const source=row.source?`<span><b>Source :</b> ${esc(row.source)}</span>`:'';
  const readiness=row.readiness?`<span class="status-pill ${gameDeckStatusClass(row)}">${esc(row.readiness)}</span>`:'';
  const cache=row.cache_status?`<span class="status-pill ${cacheStatusClass(row.cache_status)}">cache ${esc(row.cache_status)}</span>`:'';
  const inferred=row.identity_source==='recent_ip'?'<span class="status-pill warning">client inféré</span>':(row.identity_source==='recent_ip_ambiguous'?'<span class="status-pill warning">IP ambiguë</span>':'');
  const client=`${esc(row.client||'api')}${row.client_version?` ${esc(row.client_version)}`:''}`;
  const resource=row.resource_id?`<span><b>Ressource :</b> <code>${esc(row.resource_id)}</code></span>`:'';
  const kind=row.media_kind?`<span><b>Média :</b> ${esc(row.media_kind)}</span>`:'';
  const game=(row.game_title||row.game_id)?`<span><b>Jeu :</b> ${esc(row.game_title||row.game_id)}${row.game_title&&row.game_id?` <span class="muted">(${esc(row.game_id)})</span>`:''}</span>`:'';
  const bytes=Number(row.bytes_sent||0)>0?`<span><b>Servi :</b> ${fmtBytes(row.bytes_sent)}</span>`:'';
  const saved=Number(row.resource_bytes||0)>Number(row.bytes_sent||0)?`<span><b>Économisé :</b> ${fmtBytes(Number(row.resource_bytes||0)-Number(row.bytes_sent||0))}</span>`:'';
  const path=row.path?`<span class="gamedeck-route"><b>Route :</b> <code>${esc(row.method||'GET')} ${esc(row.path)}</code></span>`:'';
  const severity=gameDeckSeverity(row);
  // v0.1.212: one compact line per request (time, action, client, game, duration, badges);
  // every detail stays one click away instead of a 10-field card per request.
  const when=formatDate(row.created_at);
  const short=String(when).split(' ').pop();
  const label=GAMEDECK_ACTIONS[String(row.action||'')]||row.action||'request';
  const code=Number(row.status_code)||0,outcome=String(row.outcome||'');
  const http=`<span class="status-pill ${code>=400||outcome==='response_interrupted'?'error':!code||outcome==='client_disconnected'?'warning':'ok'}">${code?'HTTP '+code:'Sans réponse HTTP'}${outcome==='response_interrupted'?' · interrompu':''}</span>`;
  return `<details class="gamedeck-event compact" data-severity="${severity}" data-row-id="${esc(row.id??'')}"><summary class="gamedeck-event-line"><span class="ev-time" title="${esc(when)}">${esc(short)}</span><b class="ev-action" title="${esc(row.action||'')}">${esc(label)}</b><span class="ev-client">${client}</span><span class="ev-game">${esc(row.game_title||row.target_host||row.source||'')}</span><span class="ev-ms">${Number(row.duration_ms||0).toLocaleString('fr-FR')} ms</span><span class="ev-pills">${inferred}${cache}${readiness}${http}</span></summary><div class="gamedeck-event-meta"><span><b>Date :</b> ${esc(when)}</span><span><b>Durée :</b> ${Number(row.duration_ms||0).toLocaleString('fr-FR')} ms</span>${source}${resolver}${target}${finalHost}${game}${kind}${bytes}${saved}${resource}${row.remote_addr?`<span><b>IP :</b> ${esc(row.remote_addr)}</span>`:''}${row.outcome?`<span><b>Résultat :</b> ${esc(row.outcome)}</span>`:''}${path}</div>${diagnosticHtml}${row.detail&&!diagnostic?`<div class="muted small gamedeck-detail">${esc(row.detail)}</div>`:''}</details>`;
}
async function copyGameDeckTrace(button){
  const trace=String(button?.dataset?.traceId||'');
  if(!/^[a-f0-9]{32}$/.test(trace))return;
  try{
    await navigator.clipboard.writeText(trace);
    button.textContent='Trace copiée';
  }catch{
    button.textContent='Copie indisponible : sélectionne la trace';
  }
}
const GAMEDECK_ACTIONS={api_call:'Appel API',resolve:'Résolution',catalog:'Catalogue',media_asset:'Image',media_game:'Médias du jeu',catalog_download:'Catalogue',capabilities:'Capacités',media_capabilities:'Capacités média',discovery:'Magasin',store_download:'Options de téléchargement'};
function renderGameDeckBufferedRows(){
  const list=$('#gamedeck-activity-list'),status=$('#gamedeck-activity-status');if(!list)return;
  const q=String($('#gamedeck-search')?.value||'').trim().toLocaleLowerCase('fr-FR');
  const anomalies=Boolean($('#gamedeck-anomalies')?.checked);
  const rows=gameDeckActivityRows.filter(row=>{
    if(anomalies&&gameDeckSeverity(row)==='ok')return false;
    if(!q)return true;
    return [row.game_title,row.game_id,row.target_host,row.final_host,row.outcome,row.action,row.source,row.resolver,row.remote_addr,row.detail,row.resource_id,row.client,row.client_version,row.path,GAMEDECK_ACTIONS[row.action]].some(v=>String(v||'').toLocaleLowerCase('fr-FR').includes(q));
  });
  // Keep the rows the user opened open across the 3 s refreshes.
  const opened=new Set([...list.querySelectorAll('details[open][data-row-id]')].map(x=>x.dataset.rowId));
  const shown=rows.slice(0,gameDeckVisibleLimit);
  const more=rows.length>shown.length?`<button type="button" class="secondary gamedeck-more" onclick="gameDeckVisibleLimit+=100;renderGameDeckBufferedRows()">Afficher ${Math.min(100,rows.length-shown.length)} de plus · ${rows.length-shown.length} masquée(s)</button>`:'';
  list.innerHTML=rows.length?shown.map(renderGameDeckActivityRow).join('')+more:'<p class="muted">Aucune requête pour ce filtre.</p>';
  if(opened.size)list.querySelectorAll('details[data-row-id]').forEach(x=>{if(opened.has(x.dataset.rowId))x.open=true});
  if(status)status.dataset.visible=String(rows.length);
}
function renderGameDeckMediaHosts(rows){
  const box=$('#gamedeck-media-hosts');if(!box)return;
  if(!Array.isArray(rows)||!rows.length){box.innerHTML='<p class="muted">Aucune origine média observée sur les dernières 24 h.</p>';return}
  box.innerHTML=rows.map(x=>{
    const score=Number(x.health_score??100),runtime=x.runtime_health||{},degraded=Boolean(runtime.degraded),healthClass=degraded?'error':(score>=95?'ok':(score>=80?'warning':'error'));
    const runtimeBadge=degraded?`<span class="status-pill error">circuit dégradé · retry ${Number(runtime.retry_in_seconds||0)} s</span>`:'';
    return `<div class="gamedeck-event" data-severity="${healthClass}"><div class="gamedeck-event-head"><div><b>${esc(x.host||'origine inconnue')}</b></div><div><span class="status-pill ${healthClass}">santé ${score.toLocaleString('fr-FR')} %</span>${runtimeBadge}${Number(x.errors||0)?`<span class="status-pill error">${Number(x.errors)} erreur(s)</span>`:''}${Number(x.slow||0)?`<span class="status-pill warning">${Number(x.slow)} lente(s)</span>`:''}${Number(x.fallbacks||0)?`<span class="status-pill warning">${Number(x.fallbacks)} fallback(s)</span>`:''}</div></div><div class="gamedeck-event-meta"><span><b>Requêtes :</b> ${Number(x.requests||0).toLocaleString('fr-FR')}</span><span><b>Moyenne :</b> ${Number(x.avg_ms||0).toLocaleString('fr-FR')} ms</span><span><b>Max :</b> ${Number(x.max_ms||0).toLocaleString('fr-FR')} ms</span><span><b>Hits :</b> ${Number(x.hits||0).toLocaleString('fr-FR')}</span><span><b>Miss :</b> ${Number(x.misses||0).toLocaleString('fr-FR')}</span><span><b>Volume :</b> ${fmtBytes(x.bytes||0)}</span>${Number(runtime.ewma_ms||0)?`<span><b>EWMA runtime :</b> ${Number(runtime.ewma_ms).toLocaleString('fr-FR')} ms</span>`:''}</div><div class="gamedeck-healthbar gamedeck-health-${healthClass}"><i style="width:${Math.max(0,Math.min(100,score))}%"></i></div></div>`;
  }).join('');
}

function renderGameDeckClients(rows){
  const box=$('#gamedeck-clients-list');if(!box)return;
  if(!Array.isArray(rows)||!rows.length){box.innerHTML='<p class="muted">Aucun client observé sur les dernières 24 h.</p>';return}
  box.innerHTML=rows.map(x=>{
    const versions=String(x.versions_seen||'').split(',').filter(Boolean);
    const versionNote=versions.length>1?`<span><b>Versions vues :</b> ${versions.map(esc).join(', ')}</span>`:'';
    const saved=Number(x.media_saved_bytes||0)+Number(x.catalog_saved_bytes||0);
    return `<div class="gamedeck-event"><div class="gamedeck-event-head"><div><b>${esc(x.client||'api')}${x.client_version?' '+esc(x.client_version):''}</b> · ${esc(x.remote_addr||'IP inconnue')}</div><div><span class="status-pill ok">${Number(x.requests||0).toLocaleString('fr-FR')} req.</span>${Number(x.errors||0)?`<span class="status-pill error">${Number(x.errors)} erreur(s)</span>`:''}${Number(x.ambiguous_requests||0)?`<span class="status-pill warning">${Number(x.ambiguous_requests)} ambiguë(s)</span>`:''}</div></div><div class="gamedeck-event-meta"><span><b>Dernier appel :</b> ${esc(formatDate(x.last_seen))}</span>${versionNote}<span><b>Images :</b> ${Number(x.media_requests||0).toLocaleString('fr-FR')} · ${fmtBytes(x.media_bytes)}</span><span><b>Catalogues :</b> ${Number(x.catalog_downloads||0).toLocaleString('fr-FR')} · ${fmtBytes(x.catalog_bytes||0)}</span><span><b>Résolutions :</b> ${Number(x.resolves||0).toLocaleString('fr-FR')}</span>${saved?`<span><b>Économisé par 304 :</b> ${fmtBytes(saved)}</span>`:''}${Number(x.inferred_requests||0)?`<span><b>Appels rattachés par IP :</b> ${Number(x.inferred_requests).toLocaleString('fr-FR')}</span>`:''}</div></div>`;
  }).join('');
}
function showGameDeckPanel(name){
  const allowed=['overview','clients','media','journal','api'];if(!allowed.includes(name))return;
  for(const key of allowed){const panel=$('#gd-panel-'+key),button=$('#gd-nav-'+key);if(panel)panel.hidden=key!==name;if(button)button.setAttribute('aria-pressed',String(key===name))}
  // 0.1.445: #gamedeck:journal survives a reload or a language switch (replaceState: no history entry).
  if(gameDeckTabActive()){const hash=name==='overview'?'#gamedeck':`#gamedeck:${name}`;if(location.hash!==hash)history.replaceState(null,'',`${location.pathname}${location.search}${hash}`)}
  if(name==='api')loadGameDeckApiStatus();
}
function renderGameDeckHighlights(s){
  const box=$('#gd-highlights');if(!box)return;
  const total=Number(s.total||0),score=Number(s.health_score??100);
  box.innerHTML=[['Santé API',total?score.toLocaleString('fr-FR')+' %':'—',total?'Succès des requêtes HTTP':'Aucune requête observée'],['Clients GameDeck',Number(s.active_gamedeck_ips||0).toLocaleString('fr-FR'),'Adresses actives sur 24 h'],['Erreurs à examiner',attentionErrors(s).toLocaleString('fr-FR'),errorBreakdown(s)],['Cache média',Number(s.media_requests||0)?Number(s.media_hit_pct||0).toLocaleString('fr-FR')+' %':'—',fmtBytes(Number(s.media_saved_bytes||0)+Number(s.catalog_saved_bytes||0))+' économisés par revalidation']].map(([label,value,note])=>`<article class="gd-highlight"><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(note)}</small></article>`).join('');
}
async function loadGameDeckApiStatus(){
  const box=$('#gd-api-status');if(!box)return;box.textContent='Vérification des services…';
  try{const h=await api('/api/gamedeck/compatibility');const d=h.discoveryIntegration||{},m=h.mediaService||{},r=h.runtimeResolver||{},access=h.effectiveAccess||{};
    box.innerHTML=[['Index compact',h.compactIndex?.available?'Disponible':'Absent'],['Discover',h.storefrontDiscovery?.available?(d.publicReadEnabled?'Public':'Authentifié'):'À initialiser'],['Médias',m.enabled?(m.public?'Publics':'Authentifiés'):'Désactivés'],['Téléchargements',access.downloads?.accessMode==='authenticated'?'Authentifiés':access.downloads?.accessMode==='public'?'Publics':'Non vérifiés'],['Résolution',r.enabled?(access.resolver?.authenticationRequired?'Authentifiée':'Active'):'Désactivée']].map(([label,value])=>`<div><span>${esc(label)}</span><b>${esc(value)}</b></div>`).join('')+(h.warnings?.length?`<p class="warn">${h.warnings.map(esc).join('<br>')}</p>`:'');
  }catch(e){box.textContent='Services indisponibles : '+e.message}
}

async function loadGameDeckActivity({force=false}={}){
  const list=$('#gamedeck-activity-list'),summary=$('#gamedeck-summary'),status=$('#gamedeck-activity-status');
  if(!list)return;
  if(!force&&gameDeckActivityController&&($('#gamedeck-action-filter')?.value||'')===gameDeckActivityAction)return;
  const sequence=++gameDeckActivitySequence;
  gameDeckActivityController?.abort();
  const controller=new AbortController();gameDeckActivityController=controller;
  try{
    if(force&&status)status.textContent='⏳ Actualisation…';
    const action=$('#gamedeck-action-filter')?.value||'';
    const reset=force||action!==gameDeckActivityAction||!gameDeckActivityInitialized;
    if(action!==gameDeckActivityAction){gameDeckActivityCursor=0;gameDeckActivityRows=[];gameDeckActivityAction=action;gameDeckActivityInitialized=false}
    const cursor=reset?0:gameDeckActivityCursor;
    const wantSummary=force||!gameDeckSummaryLastAt||(Date.now()-gameDeckSummaryLastAt)>=30000; // 0.1.445: the server shares these figures for 30 s
    const data=await api(`/api/client-activity?limit=250&include_summary=${wantSummary?'true':'false'}${action?`&action=${encodeURIComponent(action)}`:''}${cursor?`&after_id=${cursor}`:''}`,{signal:controller.signal});
    if(sequence!==gameDeckActivitySequence)return;
    const s=data.summary24h||null;
    if(s&&summary){gameDeckSummaryLastAt=Date.now();renderGameDeckHighlights(s);
      // v0.1.212: the counters are grouped by subject; a counter at zero is drawn dimmed.
      const isZero=v=>/^(0|0 B|0 ms|0 %|0 · 0 %)$/.test(String(v).replace(/\u202f|\u00a0/g,' ').trim());
      summary.innerHTML=[
      ['Vue générale',[['Santé API / 24 h',`${Number(s.health_score??100).toLocaleString('fr-FR')} %`],['Requêtes journalisées / 24 h',Number(s.total||0).toLocaleString('fr-FR')],['GameDeck',Number(s.gamedeck_requests||0).toLocaleString('fr-FR')],['Clients GameDeck actifs',Number(s.active_gamedeck_ips||0).toLocaleString('fr-FR')],['Erreurs HTTP',`${Number(s.errors||0).toLocaleString('fr-FR')} · ${Number(s.error_pct||0).toLocaleString('fr-FR')} %`]]],
      ['Images',[['Images servies',Number(s.media_requests||0).toLocaleString('fr-FR')],['Hit cache média',`${Number(s.media_hit_pct||0).toLocaleString('fr-FR')} %`],['Volume média',fmtBytes(s.media_bytes||0)],['304 média',Number(s.media_not_modified||0).toLocaleString('fr-FR')],['Économisé média',fmtBytes(s.media_saved_bytes||0)],['Requêtes coalescées',Number(s.media_coalesced||0).toLocaleString('fr-FR')],['Fallbacks média',Number(s.media_fallbacks||0).toLocaleString('fr-FR')],['Médias lents ≥2 s',Number(s.media_slow||0).toLocaleString('fr-FR')],['Jeux média introuvables',Number(s.media_game_not_found||0).toLocaleString('fr-FR')],['Média moyen',`${Number(s.avg_media_ms||0).toLocaleString('fr-FR')} ms`]]],
      ['Fiches média',[['Fiches média',Number(s.media_metadata_requests||0).toLocaleString('fr-FR')],['304 fiches média',Number(s.media_metadata_not_modified||0).toLocaleString('fr-FR')],['Économisé fiches média',fmtBytes(s.media_metadata_saved_bytes||0)]]],
      ['Catalogues',[['Catalogues',Number(s.catalog_downloads||0).toLocaleString('fr-FR')],['Volume catalogues',fmtBytes(s.catalog_bytes||0)],['304 catalogues',Number(s.catalog_not_modified||0).toLocaleString('fr-FR')],['Économisé catalogues',fmtBytes(s.catalog_saved_bytes||0)],['Catalogue moyen',`${Number(s.avg_catalog_ms||0).toLocaleString('fr-FR')} ms`]]],
      ['Résolutions',[['Résolutions',Number(s.resolves||0).toLocaleString('fr-FR')],['Résolution moyenne',`${Number(s.avg_resolve_ms||0).toLocaleString('fr-FR')} ms`]]]
    ].map(([title,rows])=>`<div class="kpi-group"><h3>${title}</h3><div class="kpi-row">${rows.map(([label,value])=>`<div class="identity-stat${isZero(value)?' zero':''}"><span class="muted">${label}</span><b>${value}</b></div>`).join('')}</div></div>`).join('');}
    if(Array.isArray(data.clients24h))renderGameDeckClients(data.clients24h);
    if(Array.isArray(data.mediaHosts24h))renderGameDeckMediaHosts(data.mediaHosts24h);
    const rows=Array.isArray(data.items)?data.items:[];
    if(reset){
      gameDeckActivityRows=rows.slice(0,250);
    }else if(rows.length){
      // Cursor responses are ascending. Put newest first and retain a bounded DOM.
      gameDeckActivityRows=[...rows].reverse().concat(gameDeckActivityRows).slice(0,250);
    }
    gameDeckActivityCursor=Math.max(gameDeckActivityCursor,Number(data.last_id||0));
    gameDeckActivityInitialized=true;
    if(reset||rows.length)renderGameDeckBufferedRows();
    const visible=Number(status?.dataset?.visible||gameDeckActivityRows.length);
    if(status)status.textContent=`✅ ${visible}/${gameDeckActivityRows.length} requête(s) affichée(s)${rows.length&&!reset?` · +${rows.length}`:''} · à jour`;
  }catch(e){if(sequence===gameDeckActivitySequence&&e.name!=='AbortError'&&status)status.textContent='❌ '+e.message}
  finally{if(gameDeckActivityController===controller)gameDeckActivityController=null}
}

function downloadGameDeckActivity(){window.location.assign('/api/client-activity/logs.txt')}

async function loadHydraSnapshots(){
  const box=$('#hydra-snapshot-list');
  const status=$('#hydra-snapshot-status');
  if(!box)return;
  try{
    const xs=await api('/api/hydra-sources/snapshots');
    box.innerHTML=xs.length?xs.map(x=>`<div class="snapshot-item"><div><b>${esc(x.source_name||x.filename||x.id)}</b><br><span class="muted">${esc(x.filename||'snapshot.json')} · ${Number(x.downloads||0).toLocaleString('fr-FR')} entrées · ${fmtBytes(x.size_bytes)}${x.uploaded_at?' · '+esc(formatDate(x.uploaded_at)):''}</span>${x.error?`<br><span class="warn">${esc(x.error)}</span>`:''}</div><button class="danger" type="button" onclick="deleteHydraSnapshot(${jsArg(x.id)})">Supprimer</button></div>`).join(''):'<p class="muted">Aucun snapshot local importé.</p>';
    if(status)status.textContent=xs.length?`${xs.length} snapshot(s) local(aux). Ils sont inclus lorsque l'option correspondante est activée.`:'';
  }catch(e){if(status)status.textContent='❌ '+e.message}
}

async function uploadHydraSnapshots(){
  const input=$('#hydra-snapshot-files'),status=$('#hydra-snapshot-status');
  const files=[...(input?.files||[])];
  if(!files.length){if(status)status.textContent='⚠️ Choisis au moins un fichier JSON.';return}
  let ok=0;const errors=[];
  if(status)status.textContent=`⏳ Import de ${files.length} fichier(s)…`;
  for(const file of files){
    try{
      const content=await file.text();
      await api('/api/hydra-sources/snapshots',{method:'POST',body:JSON.stringify({filename:file.name,content})});
      ok++;
    }catch(e){errors.push(`${file.name}: ${e.message}`)}
  }
  if(input)input.value='';
  await loadHydraSnapshots();
  if(status)status.textContent=`${ok?`✅ ${ok} importé(s)`:'❌ Aucun import'}${errors.length?' · '+errors.join(' | '):''}`;
}

async function deleteHydraSnapshot(id){
  if(!confirm('Supprimer ce snapshot Hydra local ?'))return;
  const status=$('#hydra-snapshot-status');
  try{await api(`/api/hydra-sources/snapshots/${encodeURIComponent(id)}`,{method:'DELETE'});await loadHydraSnapshots()}catch(e){if(status)status.textContent='❌ '+e.message}
}

async function savePlugin(slug,{silent=false}={}){
  try{
    const c=$(`[data-plugin="${slug}"]`),cfg={};
    c.querySelectorAll('.field-invalid').forEach(x=>x.classList.remove('field-invalid'));
    const invalid=[...c.querySelectorAll('[data-key]')].find(el=>typeof el.checkValidity==='function'&&!el.checkValidity());
    if(invalid){
      const field=invalid.closest('.field');field?.classList.add('field-invalid');
      for(let d=invalid.closest('details');d;d=d.parentElement?.closest('details'))d.open=true;
      const label=field?.querySelector(':scope > span')?.textContent?.trim()||invalid.dataset.key||'un champ';
      invalid.reportValidity?.();invalid.focus();
      const err=new Error(`Valeur invalide pour « ${label} » : ${invalid.validationMessage}`);err.local=true;throw err;
    }
    const cleared=new Set([...c.querySelectorAll('[data-clear-secret]:checked')].map(x=>x.dataset.clearSecret));
    c.querySelectorAll('[data-key]').forEach(el=>{
      let v=el.type==='checkbox'?el.checked:el.value;
      if(el.dataset.choices){try{v=JSON.parse(v||'[]')}catch{v=[]}}
      if(el.type==='number'&&v!=='')v=Number(v);
      if(el.dataset.secret&&cleared.has(el.dataset.key)&&v===''){cfg[el.dataset.key]=null;return}
      if(el.dataset.secret&&v==='')return;
      cfg[el.dataset.key]=v;
    });
    const submitted=window.gshUX?.snapshotSource?.(slug);
    await api(`/api/plugins/${slug}/config`,{method:'POST',body:JSON.stringify({enabled:c.querySelector('.enabled').checked,config:cfg})});
    window.gshUX?.afterSourceSaved?.(slug,submitted);
    if(!silent)window.gshUX?.toast?.('Configuration de source enregistrée.','success');
    return true;
  }catch(e){
    // A refusal of the server (422) names a field: open the settings so it can be fixed.
    if(!e.local&&e.status===422){const d=$(`[data-plugin="${slug}"] details[data-source-config]`);if(d)d.open=true}
    if(silent)throw e;
    window.gshUX?.toast?.('Enregistrement impossible : '+(e.local?e.message:(e.detail||e.message)),'error');
    return false;
  }
}

function syncScheduleModeOptions(preferred=null){
  const source=$('#schedule-source')?.value;
  const p=pluginCache.find(x=>x.slug===source);
  const select=$('#schedule-mode');
  if(!select)return;
  if(p?.authoritative_snapshot){
    select.innerHTML=`<option value="full">${esc(p.incremental_label||'Mise à jour')}</option>`;
    select.value='full';
  }else{
    select.innerHTML='<option value="incremental">Mise à jour</option><option value="full">Relecture étendue (plafond de pages)</option>';
    select.value=preferred&&['incremental','full'].includes(preferred)?preferred:'incremental';
  }
}

function planPlugin(slug){
  const tab=$$('nav button[data-tab]').find(b=>b.dataset.tab==='automation');
  if(tab)tab.click();
  resetScheduleForm();
  $('#schedule-source').value=slug;
  syncScheduleModeOptions();
  const p=pluginCache.find(x=>x.slug===slug);
  $('#schedule-name').value=`${p?.name||slug} automatique`;
  queueSchedulePreview();
}

async function runPlugin(slug,mode,options={},{save=true}={}){
  try{
    if(save)await savePlugin(slug,{silent:true});
    const x=await api(`/api/plugins/${slug}/run`,{method:'POST',body:JSON.stringify({mode,...options})});
    // 0.1.445: the Jobs filter left on « Échecs » or another source would hide the new scan.
    if(typeof jobsFilterAdmit==='function')jobsFilterAdmit(slug,'running');
    $$('nav button[data-tab]').find(b=>b.dataset.tab==='jobs').click();
    setTimeout(()=>openJob(x.job_id),180);
  }catch(e){notify('❌ Impossible de lancer le scan : '+e.message,'error')}
}

function jobSignature(js){
  return JSON.stringify(js.map(j=>[j.id,j.status,j.finished_at,j.attempt,j.progress,j.stage,j.stage_progress,j.detail,j.summary?.items,j.summary?.new_items,j.summary?.updated_items,j.summary?.removed_items]));
}
function jobCardHtml(j){
  const selected=Number(j.id)===Number(selectedJobId)?' selected':'';
  const pct=Math.round(Math.max(0,Math.min(1,Number(j.progress||0)))*100);
  const stagePct=Math.round(Math.max(0,Math.min(1,Number(j.stage_progress||0)))*100);
  const progress=j.status==='running'?`<div class="job-progress"><i style="width:${pct}%"></i></div><span class="muted small">Étape <span translate="no">${esc(j.stage||'START')}</span> : ${stagePct} % · total ${pct} %${j.detail?' — '+esc(j.detail):''}</span>`:'';
  return `<div class="job ${esc(j.status)}${selected}" role="button" tabindex="0" aria-label="Ouvrir la tâche ${Number(j.id)||0} (${esc(jobPlainName(j.source_slug))})" data-job-id="${Number(j.id)||0}" onclick="openJob(${Number(j.id)||0})"><div class="job-head"><b>#${j.id} ${jobDisplayName(j.source_slug)}</b><span class="muted">${esc(modeLabel(j.mode))}</span>${statusPill(j.status)}</div><span class="muted small">${esc(originLabel(j.origin))}${j.attempt>1?' · tentative '+j.attempt:''} · ${esc(formatDate(j.started_at))}${jobDuration(j)?' · '+esc(jobDuration(j)):''}</span>${progress}</div>`;
}
// UIPERF-03: while jobs run, only the running and queued ones are read every 2.2 s and their
// cards replaced in place; the whole list is read every 15 s and when the active set changes.
let jobsFullAt=0,jobsActiveIds='';
async function refreshActiveJobs(){
  const filter=typeof jobsFilterQuery==='function'?jobsFilterQuery():{url:'/api/jobs?fields=list',keep:()=>true,key:''};
  const url=new URL(filter.url,location.origin);url.searchParams.set('status','running,queued');url.searchParams.set('limit','20');url.searchParams.set('fields','list');
  const js=(await api(url.pathname+url.search)).filter(filter.keep).filter(j=>['running','queued'].includes(String(j.status||'')));
  const ids=js.map(j=>Number(j.id)).sort((a,b)=>a-b).join(',');
  if(ids!==jobsActiveIds)return loadJobs({force:true});
  const box=$('#jobs-list');if(!box)return js;
  for(const j of js){const card=box.querySelector(`[data-job-id="${Number(j.id)||0}"]`);if(card){const html=jobCardHtml(j);if(card.outerHTML!==html)card.outerHTML=html}}
  return js;
}
async function loadJobs({force=false}={}){
  try{
    const filter=typeof jobsFilterQuery==='function'?jobsFilterQuery():{url:'/api/jobs?fields=list',keep:()=>true,key:''};
    const js=(await api(filter.url)).filter(filter.keep);
    jobsFullAt=Date.now();
    jobsActiveIds=js.filter(j=>['running','queued'].includes(String(j.status||''))).map(j=>Number(j.id)).sort((a,b)=>a-b).join(',');
    // The open job counts too: it may run while the current filter hides it.
    jobsListActive=js.some(j=>['running','queued'].includes(String(j.status||'')))||(!!selectedJobId&&['running','queued'].includes(String(jobLastStatus||'')));
    if(typeof jobsLoaded==='function')jobsLoaded(js);
    if($('#job-logs-download'))$('#job-logs-download').disabled=false;
    if($('#job-diag-download'))$('#job-diag-download').disabled=false;
    if(!selectedJobId&&$('#job-export-status'))$('#job-export-status').textContent='Aucune tâche choisie : l’export porte sur tout.';
    const sig=jobSignature(js)+`|selected:${selectedJobId??''}|filter:${filter.key}`;
    if(force||sig!==jobsRenderSignature){
      jobsRenderSignature=sig;
      const box=$('#jobs-list');
      const oldTop=box.scrollTop;
      box.innerHTML=(typeof jobsListHtml==='function'?jobsListHtml(js):js.map(jobCardHtml).join(''))||'<p class="muted">Aucune tâche.</p>';
      box.scrollTop=oldTop;
    }
    return js;
  }catch(e){
    if($('#jobs-list'))$('#jobs-list').innerHTML=`<p class="warn">❌ Impossible de charger les tâches : ${esc(e.message)}</p>`;
    return [];
  }
}
async function purgeJobs(){
  const keep=Math.max(0,Math.min(10000,Number($('#jobs-purge-keep')?.value||0)));
  const msg=keep>0?`Supprimer toutes les tâches terminées sauf les ${keep} plus récentes ?\n\nLes tâches en cours ne sont jamais supprimées. Les journaux et diagnostics des tâches supprimées le sont aussi.`:`Supprimer TOUTES les tâches terminées ?\n\nLes tâches en cours ne sont jamais supprimées. Leurs journaux et diagnostics le sont aussi.`;
  if(!confirm(msg))return;
  try{
    stopJobPolling();
    const r=await api('/api/jobs/purge',{method:'POST',body:JSON.stringify({keep_last:keep})});
    selectedJobId=null;jobLogCursor=0;jobLastStatus=null;jobsRenderSignature='';
    $('#job-log').textContent='Choisis une tâche pour voir son journal.';
    if($('#job-diag-download'))$('#job-diag-download').textContent='Diagnostic global (ZIP)';
    if($('#job-export-status')){
      const diagWarn=r.diagnostic_cleanup_ok===false?` · ⚠️ nettoyage des diagnostics reporté (${r.diagnostic_cleanup_error||'erreur'})`:'';
      $('#job-export-status').textContent=`✅ Suppression : ${r.jobs||0} tâche(s), ${r.logs||0} ligne(s) de journal, ${r.diagnostic_dirs||0} diagnostic(s) supprimé(s) · ${r.keep_last||0} tâches récemment terminées gardées${diagWarn}.`;
    }
    await loadJobs({force:true});
  }catch(e){
    if($('#job-export-status'))$('#job-export-status').textContent='❌ Suppression impossible : '+e.message;
  }
}

async function cancelSelectedJob(){
  const id=Number(selectedJobId||0);
  if(!id)return;
  if(!confirm(`Arrêter la tâche #${id} ?\n\nGameSourceHub termine la requête ou l’écriture en cours puis s’arrête au prochain point sûr. Aucun nouvel export n’est lancé ensuite.`))return;
  const btn=$('#job-cancel');
  if(btn){btn.disabled=true;btn.textContent='Arrêt en cours…'}
  try{
    const r=await api(`/api/jobs/${id}/cancel`,{method:'POST'});
    if($('#job-export-status')){
      $('#job-export-status').textContent=r.status==='cancelled'
        ?`Tâche #${id} annulée avant son démarrage.`
        :`Arrêt de la tâche #${id} demandé : elle s’arrêtera au prochain point sûr.`;
    }
    jobsRenderSignature='';
    await loadJobs({force:true});
    await pollOpenJob(id,true);
  }catch(e){
    if(btn){btn.disabled=false;btn.textContent='Arrêter la tâche'}
    if($('#job-export-status'))$('#job-export-status').textContent='❌ Annulation impossible : '+e.message;
  }
}

function resetOpenJob(id){
  selectedJobId=Number(id);
  if($('#job-cancel')){$('#job-cancel').disabled=true;$('#job-cancel').textContent='Arrêter la tâche'}
  if($('#job-logs-download'))$('#job-logs-download').disabled=false;
  if($('#job-diag-download')){$('#job-diag-download').disabled=false;$('#job-diag-download').textContent=`Diagnostic de la tâche #${selectedJobId} (ZIP)`}
  if($('#job-export-status'))$('#job-export-status').textContent=`Tâche #${selectedJobId} choisie : journal et diagnostic prêts.`;
  jobLogCursor=0;
  jobLastStatus=null;
  stopJobPolling();
  $('#job-log').textContent='Chargement…';
  jobsRenderSignature='';
}
async function openJob(id,{keyboard=false}={}){
  if(Number(id)!==Number(selectedJobId))resetOpenJob(id);
  // A11Y-08: on a narrow screen the log is below the list; bring it into view.
  const log=$('#job-log');
  if(log&&window.matchMedia('(max-width:900px)').matches)log.scrollIntoView({block:'start',behavior:'smooth'});
  if(log&&keyboard){try{log.focus({preventScroll:true})}catch{log.focus()}}
  await pollOpenJob(Number(id),true);
}
// UIPERF-01: each poll appends one text node; the log keeps the last 8 of them, so a long
// scan never makes the browser rebuild a huge text on every second.
const JOB_LOG_CHUNKS=8;
function appendJobLogs(j){
  const pre=$('#job-log');
  const nearBottom=(pre.scrollHeight-pre.scrollTop-pre.clientHeight)<80;
  const lines=[];
  if(jobLogCursor===0){
    const head=[];
    if(j.summary?.new_items!==undefined)head.push(`Résumé : ${j.summary.items??'?'} versions · +${j.summary.new_items||0} nouvelles · ${j.summary.updated_items||0} modifiées · -${j.summary.removed_items||0} retirées`);
    if(j.logs_truncated)head.push(`… affichage des ${j.logs.length} dernières lignes sur ${j.log_total} (les anciennes restent en base)`);
    lines.push(...head);
    pre.textContent='';
    delete pre.dataset.trimmed;
  }
  for(const x of (j.logs||[]))lines.push(`[${x.created_at}] ${x.message}`);
  if(lines.length){
    pre.append(document.createTextNode(lines.join('\n')+'\n'));
    const chunks=[...pre.childNodes].filter(n=>!(n.nodeType===1&&n.classList?.contains('job-log-trimmed')));
    let extra=chunks.length-JOB_LOG_CHUNKS;
    for(let i=0;i<extra;i++)chunks[i].remove();
    if(extra>0&&!pre.dataset.trimmed){
      pre.dataset.trimmed='1';
      const note=document.createElement('span');note.className='job-log-trimmed';
      note.textContent=(window.gshT||(x=>x))('… lignes plus anciennes masquées · journal complet : bouton Exporter le journal')+'\n';
      pre.prepend(note);
    }
  }
  jobLogCursor=Number(j.last_log_id||jobLogCursor||0);
  if(nearBottom||jobLogCursor===0)pre.scrollTop=pre.scrollHeight;
}
function filenameFromDisposition(value,fallback){
  const raw=String(value||'');
  const utf=raw.match(/filename\*=UTF-8''([^;]+)/i);
  if(utf){try{return decodeURIComponent(utf[1].trim().replace(/^"|"$/g,''))}catch{}}
  const plain=raw.match(/filename="?([^";]+)"?/i);
  return plain?.[1]?.trim()||fallback;
}
async function downloadEndpoint(url,fallbackName,statusEl){
  const out=statusEl?$(statusEl):null;
  if(out)out.textContent='⏳ Préparation du téléchargement…';
  try{
    const r=await fetch(url,{headers:{'Accept':'*/*'},cache:'no-store'});
    if(!r.ok){
      const raw=await r.text();let detail=raw;
      try{const j=JSON.parse(raw);detail=j.detail||raw}catch{}
      throw new Error(`HTTP ${r.status} — ${detail||r.statusText}`);
    }
    const blob=await r.blob();
    if(!blob.size)throw new Error('réponse vide');
    const name=filenameFromDisposition(r.headers.get('Content-Disposition'),fallbackName);
    const href=URL.createObjectURL(blob);
    const a=document.createElement('a');a.href=href;a.download=name;document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(href),1500);
    if(out)out.textContent=`✅ ${name} · ${fmtBytes(blob.size)}`;
    return true;
  }catch(e){
    if(out)out.textContent='❌ '+e.message;
    return false;
  }
}
function directJobDownload(url,fallbackName){
  const out=$('#job-export-status');
  if(out)out.textContent=`⬇️ Téléchargement lancé : ${fallbackName}`;
  // iOS/Safari can ignore a synthetic hidden <a download> even on same-origin HTTP.
  // A real navigation to a Content-Disposition: attachment response is much more
  // reliable and still preserves the user's click activation.
  window.location.assign(url);
  return true;
}
function downloadJobLogs(){
  if(selectedJobId){
    directJobDownload(`/api/jobs/${selectedJobId}/logs.txt`,`gamesourcehub-job-${String(selectedJobId).padStart(6,'0')}-logs.txt`);
  }else{
    directJobDownload('/api/job-exports/logs.txt','gamesourcehub-jobs-logs.txt');
  }
}
function downloadJobDiagnostics(){
  if(selectedJobId){
    directJobDownload(`/api/jobs/${selectedJobId}/diagnostics`,`gamesourcehub-job-${String(selectedJobId).padStart(6,'0')}-diagnostics.zip`);
  }else{
    directJobDownload('/api/job-exports/diagnostics.zip','gamesourcehub-diagnostics-global.zip');
  }
}

async function pollOpenJob(id,force=false){
  stopJobPolling();
  if(Number(id)!==Number(selectedJobId))return;
  try{
    const j=await api(`/api/jobs/${id}?after_log_id=${jobLogCursor}&log_limit=600`);
    if(Number(id)!==Number(selectedJobId))return;
    appendJobLogs(j);
    const cancelBtn=$('#job-cancel');
    if(cancelBtn){
      const cancelling=j.status==='running'&&String(j.stage||'').toUpperCase()==='CANCELLING';
      cancelBtn.disabled=j.status!=='running'||cancelling;
      cancelBtn.textContent=cancelling?'Arrêt en cours…':'Arrêter la tâche';
    }
    const statusChanged=jobLastStatus!==j.status;
    jobLastStatus=j.status;
    if(statusChanged){jobsRenderSignature='';await loadJobs({force:true})}
    if(j.logs_has_more&&jobsTabActive()){
      jobPollTimer=setTimeout(()=>pollOpenJob(id),60);
    }else if(j.status==='running'&&jobsTabActive()&&!document.hidden){
      jobPollTimer=setTimeout(()=>pollOpenJob(id),1200);
    }
  }catch(e){
    if(Number(id)===Number(selectedJobId))$('#job-log').append(`\n⚠️ Mise à jour du journal impossible : ${e.message}\n`);
    if(jobsTabActive()&&!document.hidden)jobPollTimer=setTimeout(()=>pollOpenJob(id),3500);
  }
}

// ---- Automation -----------------------------------------------------------
function refreshScheduleSourceOptions(){
  const el=$('#schedule-source'); if(!el)return;
  const current=el.value;
  el.innerHTML=pluginCache.map(p=>`<option value="${esc(p.slug)}">${esc(p.name)}</option>`).join('');
  if(pluginCache.some(p=>p.slug===current))el.value=current;
}

function renderTriggerFields(){
  const kind=$('#schedule-trigger-type').value;
  let html='';
  if(kind==='interval'){
    html=`<div class="row"><label>Toutes les<input id="schedule-every" type="number" min="1" value="6" aria-describedby="schedule-every-help"></label><label>Unité<select id="schedule-unit"><option value="minutes">minutes</option><option value="hours" selected>heures</option><option value="days">jours</option></select></label></div><small class="muted" id="schedule-every-help">Minimum 15 min ; 6 h pour une relecture étendue.</small>`;
  }else if(kind==='daily'){
    html=`<label>Heure locale<input id="schedule-time" type="time" value="04:00"></label>`;
  }else if(kind==='weekly'){
    html=`<label>Heure locale<input id="schedule-time" type="time" value="04:00"></label><div class="weekday-grid">${['Lun','Mar','Mer','Jeu','Ven','Sam','Dim'].map((d,i)=>`<label class="day-chip"><input class="schedule-weekday" type="checkbox" value="${i}" ${i===6?'checked':''}><span>${d}</span></label>`).join('')}</div>`;
  }else if(kind==='monthly'){
    html=`<div class="row"><label>Jour du mois<input id="schedule-day" type="number" min="1" max="31" value="1"></label><label>Heure locale<input id="schedule-time" type="time" value="04:00"></label></div>`;
  }
  $('#schedule-trigger-fields').innerHTML=html;
  $('#schedule-trigger-fields').querySelectorAll('input,select').forEach(x=>x.addEventListener('input',queueSchedulePreview));
  // COPY-11: the minimum interval follows the unit (15 min).
  const unit=$('#schedule-unit'),every=$('#schedule-every');
  if(unit&&every){const sync=()=>{every.min=unit.value==='minutes'?'15':'1'};unit.addEventListener('change',sync);sync()}
}
// Time zones offered by the browser, when it lists them.
(function fillTimeZones(){const list=document.getElementById('tz-list');if(!list||typeof Intl.supportedValuesOf!=='function')return;try{list.innerHTML=Intl.supportedValuesOf('timeZone').map(z=>`<option value="${esc(z)}"></option>`).join('')}catch{}})();

function scheduleTriggerPayload(){
  const kind=$('#schedule-trigger-type').value;
  const base={catch_up:$('#schedule-catchup').checked};
  if(kind==='interval')return {...base,every:Number($('#schedule-every')?.value||6),unit:$('#schedule-unit')?.value||'hours'};
  if(kind==='daily')return {...base,time:$('#schedule-time')?.value||'04:00'};
  if(kind==='weekly')return {...base,time:$('#schedule-time')?.value||'04:00',weekdays:$$('.schedule-weekday:checked').map(x=>Number(x.value))};
  if(kind==='monthly')return {...base,time:$('#schedule-time')?.value||'04:00',day:Number($('#schedule-day')?.value||1)};
  return base;
}

function schedulePayload(){
  return {
    name:$('#schedule-name').value.trim(),
    source_slug:$('#schedule-source').value,
    enabled:$('#schedule-enabled').checked,
    mode:$('#schedule-mode').value,
    trigger_type:$('#schedule-trigger-type').value,
    trigger:scheduleTriggerPayload(),
    timezone:$('#schedule-timezone').value.trim()||'Europe/Paris',
    jitter_minutes:Number($('#schedule-jitter').value||0),
    busy_retry_minutes:Number($('#schedule-busy-retry').value||5),
    auto_publish:$('#schedule-publish').checked,
    publish_files:$$('.schedule-pub-file:checked').map(x=>x.value),
    retry_count:Number($('#schedule-retries').value||0),
    retry_delay_minutes:Number($('#schedule-retry-delay').value||15),
    respect_source_enabled:$('#schedule-respect-source').checked
  };
}

function queueSchedulePreview(){clearTimeout(previewTimer);previewTimer=setTimeout(updateSchedulePreview,250)}

async function updateSchedulePreview(){
  if(!$('#schedule-source').value)return;
  try{
    const r=await api('/api/schedules/preview',{method:'POST',body:JSON.stringify(schedulePayload())});
    $('#schedule-preview').textContent=`Prochaine exécution estimée : ${formatDate(r.next_run_at)}`;
  }catch(e){$('#schedule-preview').textContent='⚠️ '+e.message}
}

function resetScheduleForm({force=false}={}){
  if(!force&&window.gshUX?.beforeScheduleSwitch?.()===false)return;
  $('#schedule-id').value='';
  $('#schedule-editor-title').textContent='Nouvelle planification';
  $('#schedule-name').value='';
  if(pluginCache.length)$('#schedule-source').value=pluginCache[0].slug;
  syncScheduleModeOptions('incremental');
  $('#schedule-trigger-type').value='interval';
  $('#schedule-timezone').value='Europe/Paris';
  $('#schedule-jitter').value='0';
  $('#schedule-busy-retry').value='5';
  $('#schedule-enabled').checked=true;
  $('#schedule-respect-source').checked=true;
  $('#schedule-catchup').checked=false;
  $('#schedule-retries').value='1';
  $('#schedule-retry-delay').value='15';
  $('#schedule-publish').checked=false;
  $$('.schedule-pub-file').forEach(x=>x.checked=x.value!=='exports/unified/hydra-enriched.json');
  renderTriggerFields();
  toggleSchedulePublishOptions();
  queueSchedulePreview();
  window.gshUX?.afterScheduleLoaded?.();
}

function applyTriggerToForm(s){
  renderTriggerFields();
  const t=s.trigger||{};
  if(s.trigger_type==='interval'){
    $('#schedule-every').value=t.every||6;
    $('#schedule-unit').value=t.unit||'hours';
    $('#schedule-unit').dispatchEvent(new Event('change'));
  }else if(s.trigger_type==='daily'){
    $('#schedule-time').value=t.time||'04:00';
  }else if(s.trigger_type==='weekly'){
    $('#schedule-time').value=t.time||'04:00';
    const selected=new Set((t.weekdays||[]).map(Number));
    $$('.schedule-weekday').forEach(x=>x.checked=selected.has(Number(x.value)));
  }else if(s.trigger_type==='monthly'){
    $('#schedule-day').value=t.day||1;
    $('#schedule-time').value=t.time||'04:00';
  }
}

function editSchedule(id){
  const s=scheduleCache.find(x=>x.id===id); if(!s)return;
  if(window.gshUX?.beforeScheduleSwitch?.()===false)return;
  $('#schedule-id').value=String(s.id);
  $('#schedule-editor-title').textContent=`Modifier #${s.id}`;
  $('#schedule-name').value=s.name||'';
  $('#schedule-source').value=s.source_slug;
  syncScheduleModeOptions(s.mode);
  $('#schedule-mode').value=pluginCache.find(p=>p.slug===s.source_slug)?.authoritative_snapshot?'full':s.mode;
  $('#schedule-trigger-type').value=s.trigger_type;
  $('#schedule-timezone').value=s.timezone||'Europe/Paris';
  $('#schedule-jitter').value=String(s.jitter_minutes??0);
  $('#schedule-busy-retry').value=String(s.busy_retry_minutes??5);
  $('#schedule-enabled').checked=!!s.enabled;
  $('#schedule-respect-source').checked=s.respect_source_enabled!==false;
  $('#schedule-catchup').checked=!!s.trigger?.catch_up;
  $('#schedule-retries').value=String(s.retry_count??1);
  $('#schedule-retry-delay').value=String(s.retry_delay_minutes??15);
  $('#schedule-publish').checked=!!s.auto_publish;
  const selected=new Set(s.publish_files||[]);
  $$('.schedule-pub-file').forEach(x=>x.checked=selected.has(x.value));
  applyTriggerToForm(s);
  toggleSchedulePublishOptions();
  $('#schedule-preview').textContent=`Prochaine exécution : ${formatDate(s.next_run_at)}${s.retry_at?' · nouvel essai '+formatDate(s.retry_at):''}${s.busy_retry_at?' · attente de la source '+formatDate(s.busy_retry_at):''}`;
  window.gshUX?.afterScheduleLoaded?.();
  window.scrollTo({top:0,behavior:'smooth'});
}

async function saveSchedule(){
  try{
    const id=$('#schedule-id').value;
    const payload=schedulePayload();
    const url=id?`/api/schedules/${id}`:'/api/schedules';
    const method=id?'PUT':'POST';
    await api(url,{method,body:JSON.stringify(payload)});
    resetScheduleForm({force:true});
    await loadSchedules();
    await loadPlugins();
  }catch(e){notify('❌ Planification invalide : '+e.message,'error')}
}
async function toggleSchedule(id,enabled){try{await api(`/api/schedules/${id}/toggle`,{method:'POST',body:JSON.stringify({enabled})});await loadSchedules();await loadPlugins()}catch(e){notify('❌ '+e.message,'error')}}
async function deleteSchedule(id){if(!confirm('Supprimer cette planification ?'))return;try{await api(`/api/schedules/${id}`,{method:'DELETE'});await loadSchedules();await loadPlugins();resetScheduleForm()}catch(e){notify('❌ '+e.message,'error')}}
async function runScheduleNow(id){try{const r=await api(`/api/schedules/${id}/run`,{method:'POST'});$$('nav button[data-tab]').find(b=>b.dataset.tab==='jobs').click();setTimeout(()=>openJob(r.job_id),300)}catch(e){notify('❌ Impossible de lancer : '+e.message,'error')}}

function triggerLabel(s){
  const t=s.trigger||{};
  if(s.trigger_type==='interval')return `toutes les ${t.every} ${t.unit==='minutes'?'min':t.unit==='hours'?'h':'jour(s)'}`;
  if(s.trigger_type==='daily')return `tous les jours à ${t.time}`;
  if(s.trigger_type==='weekly'){const names=['lun','mar','mer','jeu','ven','sam','dim'];return `${(t.weekdays||[]).map(x=>names[x]).join(', ')} à ${t.time}`}
  if(s.trigger_type==='monthly')return `le ${t.day} à ${t.time}`;
  return s.trigger_type;
}

async function loadSchedules(){
  try{
    if(!pluginCache.length)await loadPlugins();
    if(typeof loadLinkHealthCard==='function')loadLinkHealthCard();
    const [rows,status]=await Promise.all([api('/api/schedules'),api('/api/scheduler/status')]);
    scheduleCache=rows;
    if($('#scheduler-status'))$('#scheduler-status').textContent=`Planificateur ${status.running?'actif':'arrêté'} · vérification toutes les ${status.poll_seconds} s · fuseau du conteneur ${status.container_timezone}`;
    const scheduleList=$('#schedule-list');
    if(scheduleList)scheduleList.innerHTML=rows.map(s=>{
      const plugin=pluginCache.find(p=>p.slug===s.source_slug);
      const modeLabel=plugin?.authoritative_snapshot||s.mode!=='full'?'mise à jour':'relecture étendue';
      return `<div class="card schedule-card ${s.enabled?'':'disabled'}">
      <div class="schedule-head"><div><h2>${esc(s.name)}</h2><span class="muted"><span translate="no">${esc(plugin?.name||s.source_slug)}</span> · ${esc(modeLabel)} · ${esc(triggerLabel(s))}${s.jitter_minutes?` · décalage ±${s.jitter_minutes} min`:''}</span></div><span class="status-pill ${esc(String(s.last_status||'idle').split(':')[0])}">${esc(s.last_status||'jamais lancé')}</span></div>
      <div class="schedule-meta"><span><b>Prochain :</b> ${formatDate(s.next_run_at)}</span><span><b>Dernier :</b> ${formatDate(s.last_run_at)}</span>${s.retry_at?`<span><b>Retry erreur :</b> ${formatDate(s.retry_at)}</span>`:''}${s.busy_retry_at?`<span><b>Source occupée, retry :</b> ${formatDate(s.busy_retry_at)}</span>`:''}<span><b>Publication :</b> ${s.auto_publish?'auto':'non'}</span></div>
      <div class="actions compact"><button onclick="runScheduleNow(${s.id})">Lancer maintenant</button><button class="secondary" onclick="editSchedule(${s.id})">Modifier</button><button class="secondary" onclick="toggleSchedule(${s.id},${!s.enabled})">${s.enabled?'Désactiver':'Activer'}</button><button class="danger" onclick="deleteSchedule(${s.id})">Supprimer</button></div>
    </div>`}).join('')||'<p class="muted">Aucune planification de scan. Tu peux en créer plusieurs par source.</p>';
    return rows;
  }catch(e){
    if($('#scheduler-status'))$('#scheduler-status').textContent='❌ '+e.message;
    if($('#schedule-list'))$('#schedule-list').innerHTML='<p class="warn">Impossible de charger les planifications.</p>';
    return [];
  }
}
function toggleSchedulePublishOptions(){const disabled=!$('#schedule-publish').checked;$('#schedule-publish-options').classList.toggle('dimmed',disabled);$$('.schedule-pub-file').forEach(x=>x.disabled=disabled)}

// ---- Health / Maintenance -------------------------------------------------
function qbar(label,value){const v=Number(value||0);return `<div class="qrow"><span>${esc(label)}</span><div class="qtrack"><i style="width:${Math.max(0,Math.min(100,v))}%"></i></div><b>${v.toFixed(1)}%</b></div>`}
async function loadHealth({force=false}={}){
  try{
    const rows=await api('/api/source-health');
    if(typeof rememberSourceHealth==='function')rememberSourceHealth(rows);
    // 0.1.445: errors first, then warnings, so the cards needing attention lead the page.
    const rank={error:0,warning:1,running:2,idle:3,ok:4};
    rows.sort((x,y)=>(rank[x.status]??5)-(rank[y.status]??5));
    const healthGrid=$('#health-grid');
    // v0.1.212: sources never scanned (no entries, no attempt) share one compact card instead
    // of a full card of empty bars each.
    const neverRun=rows.filter(h=>h.status==='idle'&&!Number(h.manifest?.items||0)&&!h.last_attempt_at);
    const shown=rows.filter(h=>!neverRun.includes(h));
    const neverCard=neverRun.length?`<div class="card health-card idle health-never"><div class="schedule-head"><div><h2>Sources jamais lancées · ${neverRun.length}</h2><span class="muted">Jamais lancées. Active-les puis mets-les à jour depuis Sources.</span></div>${statusPill('idle')}</div><div class="health-never-list">${neverRun.map(h=>`<span class="chip">${esc(h.name)}${h.enabled===false?' · désactivée':''}</span>`).join('')}</div><div class="actions"><button type="button" class="secondary" data-go-tab="sources">Ouvrir les sources</button></div></div>`:'';
    if(healthGrid)healthGrid.innerHTML=shown.map(h=>{
      const q=h.manifest?.quality||{};
      const d=h.manifest?.dedupe||{};
      const last=h.last_job;
      const baseline=h.manifest?.baseline_complete?'liste de référence complète':(h.manifest?.complete_snapshot_items?`liste de référence : ${Number(h.manifest.complete_snapshot_items).toLocaleString('fr-FR')} versions`:'liste de référence incomplète');
      const lastMode=h.manifest?.scan_mode?`dernière lecture : ${modeLabel(h.manifest.scan_mode).toLocaleLowerCase('fr-FR')}`:'mode inconnu';
      const quarantine=Number(h.quarantine_items||0);
      const checkpoint=Number(h.checkpoint?.items||0);
      return `<div class="card health-card ${esc(h.status)}"><div class="schedule-head"><div><h2 translate="no">${esc(h.name)}</h2><span class="muted">${Number(h.manifest?.items||0).toLocaleString('fr-FR')} versions${h.manifest?.uris==null?'':' · '+Number(h.manifest.uris).toLocaleString('fr-FR')+' liens'} · ${esc(baseline)} · ${esc(lastMode)} · ${quarantine} mises de côté${checkpoint?` · scan complet interrompu à ${checkpoint}, reprise possible`:''} · ${h.active_schedules} planification(s)</span></div>${statusPill(h.status)}</div>
      <div class="health-meta"><span><b>Dernier essai :</b> ${h.last_attempt_status?esc(statusLabel(h.last_attempt_status)):'jamais'}${h.last_attempt_mode?' ('+esc(modeLabel(h.last_attempt_mode))+')':''} · ${formatDate(h.last_attempt_at)}</span><span><b>Dernier succès :</b> ${formatDate(h.last_success_at)}</span><span><b>Dernier échec :</b> ${formatDate(h.last_failure_at)}</span><span><b>Durée :</b> ${fmtDuration(h.last_duration_seconds)}</span><span><b>Échecs consécutifs :</b> ${h.consecutive_failures}</span>${typeof healthCauseHtml==='function'?healthCauseHtml(h):(h.last_failure_reason?`<span class="health-failure-reason"><b>Cause :</b> ${esc(h.last_failure_reason)}</span>`:'')}</div>
      ${h.last_attempt_error&&!(typeof causeRepeats==='function'&&causeRepeats(h))?`<p class="warn">⚠️ Dernier essai : ${esc(String(h.last_attempt_error).slice(0,500))}</p>`:''}
      ${qbar('Version',q.version_pct)}${qbar('Taille',q.size_pct)}${qbar('Date',q.date_pct)}${qbar('Type de fichier (jeu, mise à jour)',q.package_uri_pct)}${qbar('Langues',q.language_pct)}${qbar('Coop ou multijoueur connu',q.mode_pct)}
      ${q.package_type_counts?`<p class="muted">Liens : jeu complet ${q.package_type_counts.full_game||0} · mise à jour ${q.package_type_counts.update||0} · correctif ${q.package_type_counts.hotfix||0} · DLC ${q.package_type_counts.dlc||0} · inconnus ${q.package_type_counts.unknown||0}</p>`:''}
      ${(d.duplicate_items_merged||d.duplicate_uris_removed)?`<p class="muted">Dernier scan : ${d.duplicate_items_merged||0} doublons réunis, ${d.duplicate_uris_removed||0} liens en double retirés.</p>`:''}
      ${last?.summary?.guard?.triggered?'<p class="warn">⚠️ Dernier export refusé : le catalogue avait trop baissé (garde-fou).</p>':''}</div>`;
    }).join('')+neverCard;
  }catch(e){const g=$('#health-grid');if(g)g.innerHTML=`<p class="warn">❌ ${esc(e.message)}</p>`}
}
// NAV-02: backups and maintenance have their own page.
let maintenanceSavedRetention=null;
async function loadMaintenance({force=false}={}){
  if(window.gshUX?.beforeReloadMaintenance?.({force})===false)return;
  try{
    const maint=await api('/api/maintenance');
    const s=maint.settings||{};
    maintenanceSavedRetention=s.retention_days??90;
    $('#maint-retention').value=s.retention_days??90;
    $('#maint-cleanup-hours').value=s.cleanup_interval_hours??6;
    $('#maint-guard-enabled').checked=s.export_guard_enabled!==false;
    $('#maint-drop').value=s.max_drop_percent??60;
    $('#maint-min-items').value=s.guard_min_items??20;
    window.gshUX?.afterMaintenanceLoaded?.();
    $('#maintenance-result').textContent=maint.last_cleanup?`Dernier nettoyage : ${formatDate(maint.last_cleanup.ran_at)} · ${maint.last_cleanup.jobs||0} tâche(s), ${maint.last_cleanup.logs||0} ligne(s) de journal, ${maint.last_cleanup.client_requests||0} requête(s) GameDeck/API supprimée(s).`:'Aucun nettoyage enregistré.';
    loadStateSummary().catch(()=>{});
  }catch(e){if($('#maintenance-result'))$('#maintenance-result').textContent='❌ '+e.message}
}
async function saveMaintenance(){
  try{
    const payload={retention_days:Number($('#maint-retention').value||90),cleanup_interval_hours:Number($('#maint-cleanup-hours').value||6),export_guard_enabled:$('#maint-guard-enabled').checked,max_drop_percent:Number($('#maint-drop').value||60),guard_min_items:Number($('#maint-min-items').value||20)};
    const r=await api('/api/maintenance',{method:'POST',body:JSON.stringify(payload)});
    maintenanceSavedRetention=r.settings?.retention_days??payload.retention_days;
    window.gshUX?.afterMaintenanceSaved?.();
    $('#maintenance-result').textContent='✅ Réglages enregistrés : '+JSON.stringify(r.settings);
  }catch(e){$('#maintenance-result').textContent='❌ '+e.message}
}
async function runCleanupNow(){
  // S4: the cleanup uses the saved retention, not the value typed in the box.
  if((window.gshUX?.dirtyMaintenance?.())){notify('Enregistre d’abord la durée de conservation : le nettoyage utilise la valeur enregistrée.','info');return}
  const saved=maintenanceSavedRetention??Number($('#maint-retention')?.value||90);
  if(!confirm(`Supprimer maintenant les tâches et journaux de plus de ${saved} jours ? Irréversible.`))return;
  try{const r=await api('/api/maintenance/cleanup',{method:'POST'});$('#maintenance-result').textContent=`✅ Nettoyage : ${r.jobs} tâche(s), ${r.logs} ligne(s) de journal, ${r.client_requests||0} requête(s) GameDeck/API supprimée(s).`;await loadMaintenance({force:true})}catch(e){$('#maintenance-result').textContent='❌ '+e.message}
}
async function downloadBackup(){
  await downloadEndpoint('/api/config-backup?include_secrets=false','gamesourcehub-config-backup.json','#backup-result');
}
async function downloadFullConfigBackup(){
  if(!confirm('Cette sauvegarde contient les secrets configurés : clé Steam Web API, Client ID et secret IGDB/Twitch, jeton de publication, cookies et mots de passe des sources. Continuer ?'))return;
  await downloadEndpoint('/api/config-backup/full','gamesourcehub-config-full-sensitive.json','#backup-result');
}
async function importBackup(){
  const file=$('#backup-file').files?.[0];
  if(!file){$('#backup-result').textContent='⚠️ Choisis un fichier JSON.';return}
  if(!confirm(`Importer ${file.name} ? Les réglages des sources et les planifications présents dans le fichier remplacent ceux du serveur ; le reste est conservé.`))return;
  try{
    const data=JSON.parse(await file.text());
    const r=await api('/api/config-import',{method:'POST',body:JSON.stringify(data)});
    $('#backup-result').textContent=`✅ Import : ${r.sources} source(s), ${r.schedules_created} planification(s) créée(s), ${r.schedules_updated} mise(s) à jour. Rafraîchissement de l'interface…`;
    const refreshers=[
      ['sources',()=>loadPlugins({showStatus:true})],['planifications',()=>loadSchedules()],['publication',()=>loadPublisher()],
      ['IGDB',()=>loadIdentityProviders()],['contrôle des identités',()=>loadIdentityPolicy()],['maintenance',()=>loadMaintenance({force:true})]
    ];
    const errors=[];
    for(const [name,fn] of refreshers){try{await fn()}catch(err){errors.push(`${name}: ${err.message}`)}}
    $('#backup-result').textContent=errors.length?`⚠️ Import terminé, mais certains panneaux n'ont pas pu être rafraîchis : ${errors.join(' | ')}`:`✅ Import terminé : ${r.sources} source(s), ${r.schedules_created} planification(s) créée(s), ${r.schedules_updated} mise(s) à jour.`;
  }catch(e){const out=$('#backup-result');if(out)out.textContent='❌ '+e.message}
}

function renderStateSummary(s){
  const rows=Object.entries(s?.sources||{}).map(([slug,v])=>`${slug}: ${Number(v.current_items||0).toLocaleString('fr-FR')} actuelles${v.has_complete?` · liste de référence ${Number(v.complete_items||0).toLocaleString('fr-FR')}`:' · pas de liste de référence complète'}`);
  const identity=`Rattachements : ${Number(s?.identity_bindings||0).toLocaleString('fr-FR')} · revues : ${Number(s?.identity_reviews||0).toLocaleString('fr-FR')}`;
  const lim=s?.backup_limits||{};
  const limits=lim.archive_bytes?`\nImport ZIP : ${fmtBytes(lim.archive_bytes)} max · ${fmtBytes(lim.uncompressed_bytes)} décompressés max · ${Number(lim.members||0).toLocaleString('fr-FR')} fichiers max`:'';
  return `Catalogue réuni : ${Number(s?.unified_items||0).toLocaleString('fr-FR')} version(s) · ${Number(s?.files||0)} fichier(s) durable(s) · ${identity}${limits}${rows.length?'\n'+rows.join('\n'):''}`;
}
async function loadStateSummary(){
  try{const s=await api('/api/state-summary');$('#state-summary').textContent=renderStateSummary(s)}catch(e){$('#state-summary').textContent='❌ '+e.message}
}
async function rebuildExportsFromState(){
  if(!confirm('Reconstruire tous les exports depuis l’état durable ? Le travail est lourd (plusieurs Gio de mémoire) et attend son tour s’il y a déjà un scan.'))return;
  const out=$('#exports-rebuild-status')||$('#state-backup-result');
  out.textContent='⏳ Reconstruction des exports depuis l’état durable…';
  try{
    const r=await api('/api/rebuild-exports',{method:'POST',body:'{}'});
    out.textContent=`✅ Exports reconstruits · catalogue réuni ${Number(r.items||0).toLocaleString('fr-FR')} version(s).`;
    await loadExports();
  }catch(e){out.textContent='❌ '+e.message}
}
async function downloadStateBackup(){await downloadEndpoint('/api/state-backup','gamesourcehub-results-backup.zip','#state-backup-result')}
let stateImportPollTimer=null;
let stateImportWarningSuffix='';
async function pollStateImportStatus(){
  const out=$('#state-backup-result');
  try{
    const s=await api('/api/state-import-status');
    if(s.running){
      const labels={queued:'préparation',pc_derivatives:'reconstruction index/Hydra',romdeck:'reconstruction ROMDeck',identity_queue:'file identité'};
      out.textContent=`✅ Résultats restaurés · reconstruction en arrière-plan : ${labels[s.phase]||s.phase||'en cours'}…${stateImportWarningSuffix}`;
      stateImportPollTimer=setTimeout(pollStateImportStatus,1200);
      return;
    }
    if(s.phase==='error'){out.textContent=`⚠️ Résultats restaurés, mais post-traitement en erreur : ${s.last_error||'erreur inconnue'}${stateImportWarningSuffix}`;return}
    if(s.phase==='done'){
      const pc=Number(s.pc_derivatives?.items||0).toLocaleString('fr-FR');
      out.textContent=`✅ Restauration terminée · exports PC ${pc} version(s) · catalogue consoles reconstruit · passe d’identité ${s.identity_reindex?.queued_after_current?'mise en file':(s.identity_reindex?.accepted?'lancée':'inchangée')}.${stateImportWarningSuffix}`;
      await loadExports();
    }
  }catch(e){/* La restauration est déjà validée; ne transforme pas un échec de polling en échec import. */}
}
async function importStateBackup(){
  const file=$('#state-backup-file').files?.[0];
  const out=$('#state-backup-result');
  if(!file){out.textContent='⚠️ Choisis un ZIP de résultats GameSourceHub.';return}
  if(!confirm('Restaurer ce ZIP ? L’état courant des résultats sera remplacé. Une sauvegarde de sécurité locale sera créée automatiquement si quelque chose change.'))return;
  out.textContent=`⏳ Validation + import différentiel de ${file.name}…`;
  try{
    const r=await fetch('/api/state-import',{method:'POST',headers:{'Content-Type':'application/zip'},body:file});
    const raw=await r.text();let data;try{data=raw?JSON.parse(raw):{}}catch{data={detail:raw||`HTTP ${r.status}`}}
    if(!r.ok)throw new Error(`HTTP ${r.status} — ${typeof data.detail==='string'?data.detail:JSON.stringify(data.detail||data)}`);
    const ms=Number(data.elapsed_ms||0);
    const skipped=Array.isArray(data.skipped_files)?data.skipped_files:[];
    stateImportWarningSuffix=skipped.length?` · ⚠️ ${skipped.length} checkpoint(s)/cache(s) legacy ignoré(s) sans bloquer la migration.`:'';
    if(data.no_op){
      out.textContent=`✅ Archive déjà identique : ${data.unchanged_files||data.restored_files||0} fichier(s) inchangé(s), ${Number(data.identity_state?.bindings||0).toLocaleString('fr-FR')} binding(s) identité déjà présents, aucune reconstruction inutile (${ms} ms).${stateImportWarningSuffix}`;
    }else{
      out.textContent=`✅ État restauré en ${(ms/1000).toFixed(1)} s · ${data.changed_files||0} modifié(s), ${data.unchanged_files||0} inchangé(s), ${data.removed_files||0} supprimé(s) · unified ${Number(data.unified?.items||0).toLocaleString('fr-FR')} entrée(s) · ${Number(data.identity_state?.bindings||0).toLocaleString('fr-FR')} binding(s) + ${Number(data.identity_state?.reviews||0).toLocaleString('fr-FR')} revue(s) restauré(s). Reconstruction locale en arrière-plan…${stateImportWarningSuffix}`;
      if(stateImportPollTimer)clearTimeout(stateImportPollTimer);
      stateImportPollTimer=setTimeout(pollStateImportStatus,500);
    }
    $('#state-backup-file').value='';
    await loadStateSummary();
  }catch(e){out.textContent='❌ '+e.message}
}

// ---- Exports / publisher --------------------------------------------------
const categoryLabels={'hydra':'Hydra classique','hydra-enriched':'Hydra enrichi','manifest':'Manifest structuré','unified':'Unified — toutes les sources'};
async function downloadCatalogAuditSample(){
  const out=$('#catalog-audit-result');
  const input=$('#catalog-audit-per-source');
  const n=Math.max(1,Math.min(100,parseInt(input?.value||'20',10)||20));
  if(input)input.value=String(n);
  out.textContent=`⏳ Analyse du catalog.json en streaming · ${n} jeu(x) max par source…`;
  try{
    const r=await fetch(`/api/catalog-audit/sample?per_source=${encodeURIComponent(n)}`);
    if(!r.ok){const t=await r.text();throw new Error(`HTTP ${r.status} — ${t}`)}
    const blob=await r.blob();
    const disp=r.headers.get('content-disposition')||'';
    const match=disp.match(/filename="?([^";]+)"?/i);
    const name=match?.[1]||`gamesourcehub-catalog-audit-sample-${n}xsource.json`;
    const url=URL.createObjectURL(blob);
    const a=document.createElement('a');a.href=url;a.download=name;document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
    const sources=r.headers.get('x-gsh-sample-sources')||'?';
    const sampled=r.headers.get('x-gsh-sample-items')||'?';
    const total=r.headers.get('x-gsh-catalog-items')||'?';
    const warnings=Number(r.headers.get('x-gsh-audit-warnings')||0);
    out.textContent=`✅ ${sampled} entrée(s) échantillonnée(s) sur ${total} · ${sources} source(s) · ${fmtBytes(blob.size)}${warnings?` · ⚠️ ${warnings} signalement(s) dans auditWarnings`:''}.`;
  }catch(e){out.textContent='❌ '+e.message}
}

async function loadExports(){
  try{
    const xs=await api('/api/exports');
    if(!xs.length){$('#exports-list').innerHTML='<p class="muted">Aucun export. Lance un scraper ou restaure une sauvegarde de résultats.</p>';return}
    const groups={};xs.forEach(x=>(groups[x.category]??=[]).push(x));
    $('#exports-list').innerHTML=Object.entries(groups).map(([cat,items])=>`<div class="export-group"><h2>${esc(categoryLabels[cat]||cat)}</h2><p class="muted">${esc(items[0]?.description||'')}</p>${items.map(x=>`<div class="export"><b>${esc(x.path)}</b> <span class="muted">(${fmtBytes(x.size)})</span><div class="actions compact"><a class="button-link" href="/download/${esc(encodeURI(x.path))}">Télécharger</a><button class="secondary" onclick="publishFiles(${jsArg([x.path])})">Publier ce fichier</button></div></div>`).join('')}</div>`).join('');
  }catch(e){$('#exports-list').innerHTML=`<p class="warn">❌ Impossible de charger les exports : ${esc(e.message)}</p>`}
}
async function loadGameDeckFederation({force=false}={}){
  if(window.gshUX?.beforeReloadFederation?.({force})===false)return;
  const box=$('#gamedeck-federation-result');
  try{
    const [saved,health]=await Promise.all([api('/api/catalog-federation'),api('/api/gamedeck/compatibility')]);
    $('#gamedeck-federation-lines').value=(saved.items||[]).map(x=>`${x.name} | ${x.url} | ${x.type||'manifest'}`).join('\n');
    window.gshUX?.afterFederationLoaded?.();
    box.textContent=`✅ ${saved.count||0}/${saved.maxItems||10} catalogues secondaires proposés. GameDeck demandera confirmation avant import.`;
    const warnings=health.warnings||[];
    const discovery=health.storefrontDiscovery||{},integration=health.discoveryIntegration||{};
    const ready=discovery.available?'prêt':(discovery.indexAvailable?'indexation nécessaire':'catalogue absent');
    const advertised=integration.advertised?'annoncé à GameDeck':'non annoncé dans le catalogue';
    $('#gamedeck-compatibility').textContent=`Intégration GameDeck : index ${health.compactIndex?.available?'disponible':'absent'} · média ${health.mediaService?.enabled?(health.mediaService.public?'public':'authentifié'):'désactivé'} · résolution des liens ${health.runtimeResolver?.enabled?'active':'désactivée'}\nMagasin : ${ready} · ${advertised} · API ${integration.publicReadEnabled?'accessible':'authentification requise'}${integration.advertisedBaseUrl?'\nURL du magasin : '+integration.advertisedBaseUrl:''}\nFiches individuelles, lots de 100 cartes et catégories de navigation : disponibles sur 0.1.209+ (qualité des facettes renforcée en 0.1.210)${discovery.facetCoverage?'\nCouverture facettes : '+Object.entries(discovery.facetCoverage).map(([kind,v])=>`${kind} ${v.games||0} jeux / ${v.values||0} valeurs`).join(' · '):''}`+(warnings.length?'\n⚠️ '+warnings.join('\n⚠️ '):'');
  }catch(e){box.textContent='❌ Lecture des catalogues liés : '+e.message;}
}
async function testGameDeckDiscovery(){
  const box=$('#gamedeck-compatibility');
  if(box)box.textContent='Vérification et préparation locale du magasin…';
  try{
    const r=await api('/api/discovery/capabilities');
    await loadGameDeckFederation({force:true});
    const cats=r.available?await api('/api/discovery/categories?limit=24'):null;
    const message=r.available?`✅ Magasin opérationnel · ${Number(r.gameCount||0).toLocaleString('fr-FR')} jeux canoniques · ${Number(cats?.count||0)} catégories · genres ${r.facetCoverage?.genre?.values||0} · révision ${r.catalogRevision||'non disponible'}${cats?.fallbackUsed?'\n⚠️ Aucun genre indexé : navigation de secours active. Vérifie la couverture IGDB.':''}`:`⚠️ Magasin non prêt : ${r.state||'index indisponible'}. Vérifie les exports.`;
    if(box)box.textContent=message+'\n'+box.textContent;
    // v0.1.218: the local route can answer 200 while the public URL GameDeck uses is
    // stopped by the reverse proxy. Check that URL from the server too.
    if(box)box.textContent=publicCheckText(await api('/api/gamedeck/public-check',{method:'POST',body:'{}'}).catch(e=>({checked:false,error:e.message})))+'\n'+box.textContent;
  }catch(e){if(box)box.textContent='❌ Magasin : '+e.message;}
}
function publicCheckText(c){
  if(!c||!c.checked)return `⚠️ URL publique non vérifiée : ${c?.error||'indisponible'}`;
  const who=r=>r.status?`HTTP ${r.status}${r.gameSourceHub?' (GameSourceHub)':` (pas GameSourceHub${r.server?' · '+r.server:''} : reverse proxy)`}`:`injoignable${r.error?' ('+r.error+')':''}`;
  const R=c.results||{};
  const head=`URL publique ${c.base} : médias ${who(R.media||{})} · Discovery ${who(R.discovery||{})} · Discovery via /api/media/discovery/ ${who(R.discoveryViaMedia||{})}`;
  const verdict={
    ok:'✅ GameDeck atteint Discovery par l’URL publique.',
    alias_only:'⚠️ Le reverse proxy ne transmet pas /api/discovery/ mais transmet /api/media/ : GameDeck rc442+ passe par /api/media/discovery/. Ajoute /api/discovery/ au même routage que /api/media/ pour les autres clients.',
    proxy_blocks_discovery:'❌ /api/discovery/ est bloqué par le reverse proxy (la réponse ne vient pas de GameSourceHub) : transmets /api/discovery/ (ou au moins /api/media/) vers GameSourceHub.',
    gamesourcehub_error:'❌ GameSourceHub répond une erreur sur l’URL publique : voir le journal GameDeck/API.',
    unreachable:'⚠️ URL publique injoignable depuis le serveur (DNS, TLS ou NAT) : teste-la depuis l’appareil client.',
  }[c.verdict]||'';
  return head+(verdict?'\n'+verdict:'');
}

async function saveGameDeckFederation(){
  const box=$('#gamedeck-federation-result');
  try{
    const lines=($('#gamedeck-federation-lines')?.value||'').split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
    const items=lines.map((line,i)=>{
      const parts=line.split('|').map(s=>s.trim());
      if(parts.length<2||parts.length>3||!parts[0]||!parts[1])throw new Error(`Ligne ${i+1}: attendu Nom | URL HTTPS | manifest`);
      return {name:parts[0],url:parts[1],type:parts[2]||'manifest'};
    });
    const saved=await api('/api/catalog-federation',{method:'POST',body:JSON.stringify({items})});
    await loadGameDeckFederation({force:true});
    box.textContent=`✅ ${saved.count} catalogue(s) enregistré(s). Exports locaux actualisés : republie catalog.index.json et catalog.json sur Gitea/GitHub ; GameDeck demandera confirmation avant import.`;
  }catch(e){box.textContent='❌ '+e.message;}
}

async function loadPublisher({force=false}={}){
  if(window.gshUX?.beforeReloadPublisher?.({force})===false)return {};
  try{
    const [c,r,m,u]=await Promise.all([api('/api/publisher'),api('/api/runtime-resolver'),api('/api/media'),api('/api/self-update')]);
    $('#pub-kind').value=c.kind||'gitea';$('#pub-base').value=c.base_url||'';$('#pub-owner').value=c.owner||'';$('#pub-repo').value=c.repo||'';$('#pub-branch').value=c.branch||'main';$('#pub-prefix').value=c.path_prefix||'';$('#pub-token').value='';$('#pub-token').placeholder=c.token?'•••••••• — laisser vide pour conserver':'token';
    $('#resolver-advertise-enabled').checked=!!r.enabled;$('#resolver-public-url').value=r.base_url||'';$('#resolver-policy').value=r.policy||'fallback';$('#resolver-public-url').disabled=!!r.env_override;$('#resolver-advertise-enabled').disabled=!!r.env_override;
    const ms=m.settings||{};$('#media-advertise-enabled').checked=!!ms.enabled;$('#media-public-url').value=ms.base_url||r.base_url||'';syncMediaSameUrl({fromLoad:true,resolver:r.base_url||'',media:ms.base_url||''});$('#media-max-age').value=ms.max_age_days||30;$('#media-max-cache-gib').value=ms.max_cache_gib||20;$('#media-optimize-images').checked=ms.optimize_images!==false;$('#media-webp-quality').value=ms.webp_quality||82;renderMediaStatus(m);
    const us=u.settings||{};$('#update-repo-url').value=us.repo_url||'';$('#update-channel').value=us.channel||'stable';$('#update-token').value='';$('#update-token').placeholder=us.token?'•••••••• — laisser vide pour conserver':'token optionnel';renderSelfUpdateStatus(u);
    updateDestinationPreview();updateResolverPreview(r);updateMediaPreview(m);
    await loadGameDeckFederation();
    _publisherSavedUi=_publisherSnapshot();
    window.gshUX?.afterPublisherLoaded?.();
    if(typeof followActivePublication==='function')followActivePublication();
    return c;
  }catch(e){$('#pub-result').textContent='❌ Chargement configuration impossible : '+e.message;return {}}
}
// S11: the media service usually answers at the resolver's address; one box keeps them equal.
function syncMediaSameUrl({fromLoad=false,resolver=null,media=null}={}){
  const box=$('#media-same-url'),url=$('#media-public-url'),res=$('#resolver-public-url');if(!box||!url||!res)return;
  if(fromLoad){const a=String(resolver??res.value).trim().replace(/\/+$/,''),b=String(media??url.value).trim().replace(/\/+$/,'');box.checked=!b||a===b}
  url.disabled=box.checked;
  if(box.checked)url.value=res.value;
}
document.addEventListener('input',e=>{if(e.target?.id==='resolver-public-url'&&$('#media-same-url')?.checked){$('#media-public-url').value=e.target.value;updateMediaPreview()}});
document.addEventListener('change',e=>{if(e.target?.id==='media-same-url'){syncMediaSameUrl();updateMediaPreview();window.gshUX?.refreshDirty?.()}});
function publisherPayload(){return {kind:$('#pub-kind').value,base_url:$('#pub-base').value.trim(),owner:$('#pub-owner').value.trim(),repo:$('#pub-repo').value.trim(),branch:$('#pub-branch').value.trim()||'main',path_prefix:$('#pub-prefix').value.trim(),token:$('#pub-token').value}}
function resolverPayload(){return {enabled:$('#resolver-advertise-enabled').checked,base_url:$('#resolver-public-url').value.trim(),policy:$('#resolver-policy').value||'fallback'}}
function mediaPayload(){return {enabled:$('#media-advertise-enabled').checked,base_url:$('#media-public-url').value.trim(),max_age_days:Number($('#media-max-age').value||30),max_cache_gib:Number($('#media-max-cache-gib').value||20),optimize_images:$('#media-optimize-images').checked,webp_quality:Number($('#media-webp-quality').value||82)}}
function updateMediaPreview(serverState=null){const p=mediaPayload(),box=$('#media-preview');if(!box)return;if(!p.enabled){box.textContent='Service média non annoncé.';return}const st=serverState?.stats||{},base=(p.base_url||'').replace(/\/+$/,'');const auth=serverState?.advertisement?.auth?.mode;const warnings=Array.isArray(serverState?.warnings)?serverState.warnings:[];const phys=Number(st.physical_bytes??st.bytes??0),quota=Number(st.quota_bytes||p.max_cache_gib*1024**3),saved=Number(st.deduplicated_bytes||0),arch=st.runtime?.architecture||'?';box.textContent=`GameDeck media → ${base||'?'} /api/media/games/{canonical_game_id} · ${Number(st.physical_files||st.cached||0).toLocaleString('fr-FR')} fichier(s) physiques / ${Number(st.cached||0).toLocaleString('fr-FR')} asset(s) · ${fmtBytes(phys)} / ${fmtBytes(quota)} (${quota?Math.round(phys/quota*100):0} %) · dédup ${fmtBytes(saved)} · ${arch}${auth?` · auth ${auth}`:''}`+(warnings.length?'\n⚠️ '+warnings.join('\n⚠️ '):'');}
function renderMediaStatus(m){updateMediaPreview(m)}
let resolverServerWarnings=[];
function updateResolverPreview(serverState=null){const p=resolverPayload(),box=$('#resolver-preview');if(serverState&&Array.isArray(serverState.warnings))resolverServerWarnings=serverState.warnings;if(!p.enabled){box.textContent='Résolution par ce serveur non proposée.';return}const base=(p.base_url||'').replace(/\/+$/,'');const auth=serverState?.advertisement?.auth?.mode;const warnings=[...resolverServerWarnings];if(/^http:\/\//i.test(base)&&!warnings.some(w=>w.includes('HTTPS')))warnings.push('GameDeck n’appelle que des adresses HTTPS : une adresse http:// sera ignorée.');box.textContent=`GameDeck → ${base||'?'}${'/api/download-resolver/resolve'} · ordre ${({fallback:'GameDeck d’abord',prefer_remote:'ce serveur d’abord',remote_only:'ce serveur seulement'})[p.policy]||p.policy}${auth?` · auth ${auth}`:''}`+(warnings.length?'\n⚠️ '+warnings.join('\n⚠️ '):'');}
function updateDestinationPreview(){const p=publisherPayload();const prefix=p.path_prefix.replace(/^\/+|\/+$/g,'');$('#pub-destination').textContent=`Destination : ${p.kind} · ${p.owner||'?'} / ${p.repo||'?'} · branche ${p.branch||'main'} · ${prefix?prefix+'/':''}<type>/<fichier>.json`;updateResolverPreview();updateMediaPreview()}
// Publication does not need to rewrite three large catalogue files when no
// publication/resolver/media setting has actually changed since load/save.
let _publisherSavedUi=null;
function _publisherSnapshot(){const p=publisherPayload();return JSON.stringify({publisher:{...p,token:''},resolver:resolverPayload(),media:mediaPayload()})}
async function savePublisher({silent=false}={}){try{const p=publisherPayload();if(_publisherSavedUi===_publisherSnapshot()&&!p.token){if(!silent)$('#pub-result').textContent='✅ Configuration inchangée, aucune réécriture nécessaire.';return true}await api('/api/publisher',{method:'POST',body:JSON.stringify(p)});const rr=await api('/api/runtime-resolver',{method:'POST',body:JSON.stringify(resolverPayload())});const mm=await api('/api/media/settings',{method:'POST',body:JSON.stringify(mediaPayload())});if(rr.settings){$('#resolver-advertise-enabled').checked=!!rr.settings.enabled;$('#resolver-public-url').value=rr.settings.base_url||'';$('#resolver-policy').value=rr.settings.policy||'fallback'}if(mm.settings){$('#media-advertise-enabled').checked=!!mm.settings.enabled;$('#media-public-url').value=mm.settings.base_url||'';$('#media-max-age').value=mm.settings.max_age_days||30;$('#media-max-cache-gib').value=mm.settings.max_cache_gib||20;$('#media-optimize-images').checked=mm.settings.optimize_images!==false;$('#media-webp-quality').value=mm.settings.webp_quality||82}$('#resolver-public-url').disabled=!!rr.env_override;$('#resolver-advertise-enabled').disabled=!!rr.env_override;syncMediaSameUrl({fromLoad:true});updateDestinationPreview();updateResolverPreview(rr);updateMediaPreview(mm);if($('#pub-token').value===p.token){if(p.token)$('#pub-token').placeholder='•••••••• — enregistré côté serveur';$('#pub-token').value='';}_publisherSavedUi=_publisherSnapshot();window.gshUX?.afterPublisherSaved?.();if(!silent)$('#pub-result').textContent=`✅ Configuration enregistrée. Résolution par ce serveur : ${rr.settings?.enabled?'proposée':'non proposée'} · média : ${mm.settings?.enabled?'annoncé':'non annoncé'}${(rr.catalogs?.updated?.length||mm.catalogs?.updated?.length)?' · catalogues locaux mis à jour : republie les JSON sur Gitea/GitHub':''}.`;return true}catch(e){if(silent)throw e;$('#pub-result').textContent='❌ Enregistrement impossible : '+e.message;return false}}
async function testPublisher(){try{await savePublisher({silent:true});$('#pub-result').textContent='Test de connexion…';const r=await api('/api/publisher/test',{method:'POST'});$('#pub-result').textContent=r.ok?`✅ Connexion OK — HTTP ${r.status}`:`❌ Test échoué — ${r.detail||'erreur inconnue'}`}catch(e){$('#pub-result').textContent='❌ '+e.message}}
function selectedUnifiedFiles(){return $$('.pub-file:checked').map(x=>x.value)}
async function publishSelected(){const files=selectedUnifiedFiles();if(!files.length){$('#pub-result').textContent='⚠️ Coche au moins un fichier à publier.';return}const pp=publisherPayload(),dirty=!!window.gshUX?.dirtyPublisher?.();if(!confirm(`Publier ${files.length} fichier(s) vers ${pp.owner||'?'}/${pp.repo||'?'} (${pp.branch||'main'}) ?`+(dirty?'\nLes réglages modifiés seront enregistrés d’abord.':'')))return;try{await savePublisher({silent:true});await publishFiles(files,{saveConfig:false})}catch(e){$('#pub-result').textContent='❌ '+e.message}}
function renderPublishResult(r){const lines=[];if(r.published?.length){lines.push(`✅ ${r.published.length} fichier(s) traité(s) sur ${r.repository} (${r.branch})`);r.published.forEach(x=>lines.push(`  • ${x.file} → ${x.remote_path} [${x.action}]`))}if(r.skipped?.length){lines.push(`⚠️ ${r.skipped.length} fichier(s) ignoré(s)`);r.skipped.forEach(x=>lines.push(`  • ${x.file}: ${x.reason}`))}if(r.failed?.length){lines.push(`❌ ${r.failed.length} échec(s)`);r.failed.forEach(x=>lines.push(`  • ${x.file}${x.remote_path?' → '+x.remote_path:''}: ${x.error}`))}if(!lines.length)lines.push('⚠️ Aucun fichier publié.');return lines.join('\n')}
async function publishFiles(files,{saveConfig=false}={}){
  const cameFromExports=$('#exports').classList.contains('active');
  const pubButton=$$('nav button[data-tab]').find(b=>b.dataset.tab==='publisher');
  try{
    if(saveConfig)await savePublisher({silent:true});
    if(cameFromExports&&pubButton)pubButton.click();
    $('#pub-result').textContent='⏳ Démarrage de la publication en arrière-plan…';
    const job=await api('/api/publish/start',{method:'POST',body:JSON.stringify({files,rebuild:false})});
    await pollPublishJob(job.job_id);
  }catch(e){
    if(pubButton&&!$('#publisher').classList.contains('active'))pubButton.click();
    const msg=String(e?.message||e||'erreur inconnue');
    $('#pub-result').textContent='❌ Publication impossible : '+(msg==='Load failed'?'connexion interrompue avant le démarrage du job (vérifie le reverse proxy / recharge la page)':' '+msg);
  }
}
async function pollPublishJob(jobId){
  if(pollPublishJob.current===jobId)return null; // 0.1.445: one loop per publication
  pollPublishJob.current=jobId;
  try{return await pollPublishJobLoop(jobId)}finally{if(pollPublishJob.current===jobId)pollPublishJob.current=null}
}
async function pollPublishJobLoop(jobId){
  const out=$('#pub-result');
  for(;;){
    const job=await api(`/api/publish/status/${encodeURIComponent(jobId)}`);
    const logs=(job.logs||[]).slice(-8);
    if(job.status==='done'){
      out.textContent=(logs.length?logs.join('\n')+'\n\n':'')+renderPublishResult(job.result||{});
      return job.result||{};
    }
    if(job.status==='error'){
      out.textContent=(logs.length?logs.join('\n')+'\n\n':'')+`❌ Publication en arrière-plan échouée : ${job.error||'erreur inconnue'}`;
      return null;
    }
    out.textContent=`⏳ Publication en arrière-plan (${job.status||'running'}) · job ${jobId}${logs.length?'\n'+logs.join('\n'):''}`;
    await new Promise(resolve=>setTimeout(resolve,1200));
  }
}

async function prefetchMedia(mode){if(mode==='all'&&!confirm('Précharger toutes les images ? Très long et lourd en disque ; « Jaquettes » suffit pour GameDeck.'))return;try{await savePublisher({silent:true});const out=$('#pub-result');out.textContent=`⏳ Préchargement média ${mode==='covers'?'jaquettes':(mode==='all'?'complet':'jaquettes + artworks')}…`;await api('/api/media/prefetch',{method:'POST',body:JSON.stringify({mode})});for(;;){const st=await api('/api/media/prefetch');out.textContent=`⏳ Cache média ${Number(st.completed||0).toLocaleString('fr-FR')}/${Number(st.total||0).toLocaleString('fr-FR')} · OK ${Number(st.cached||0).toLocaleString('fr-FR')} · erreurs ${Number(st.failed||0).toLocaleString('fr-FR')}${st.cancel_requested?' · annulation…':''}`;if(!st.running){const m=await api('/api/media');renderMediaStatus(m);out.textContent=`✅ Préchargement média terminé · ${Number(st.cached||0).toLocaleString('fr-FR')} OK · ${Number(st.failed||0).toLocaleString('fr-FR')} erreur(s).`;return}await new Promise(r=>setTimeout(r,1000))}}catch(e){$('#pub-result').textContent='❌ Cache média : '+e.message}}
async function cancelMediaPrefetch(){try{const r=await api('/api/media/prefetch/cancel',{method:'POST'});$('#pub-result').textContent=r.accepted?'⏳ Annulation du préchargement média demandée.':'ℹ️ Aucun préchargement média actif.'}catch(e){$('#pub-result').textContent='❌ '+e.message}}
async function pruneMediaCache(){try{const r=await api('/api/media/cache/prune',{method:'POST',body:'{}'});updateMediaPreview({stats:r.stats,advertisement:null,warnings:[]});$('#pub-result').textContent=`✅ Quota appliqué · ${Number(r.quota?.evicted_files||0)} fichier(s) retiré(s).`}catch(e){$('#pub-result').textContent='❌ Nettoyage média impossible : '+e.message}}
async function clearMediaCache(){if(!confirm('Vider les octets du cache images ? Le registre catalogue est conservé et les images seront retéléchargées à la demande.'))return;try{const r=await api('/api/media/cache',{method:'DELETE'});renderMediaStatus(r);$('#pub-result').textContent=`✅ Cache média vidé · ${r.removed_files||0} fichier(s) supprimé(s).`}catch(e){$('#pub-result').textContent='❌ '+e.message}}
function updateConfigPayload(){return {repo_url:$('#update-repo-url').value.trim(),channel:$('#update-channel').value||'stable',token:$('#update-token').value}}
function renderSelfUpdateStatus(s){const out=$('#update-result');if(!out)return;const st=s.staged||{},a=s.active||{};const lines=[`Version courante : ${s.current_version||'?'}`,`Bootstrap : ${s.bootstrap_managed?'actif':'inactif'} · mise à jour distante : ${s.enabled?'autorisée':'désactivée'}`];if(st.version)lines.push(`Préparée : ${st.version}${st.requires_rebuild?' · ⚠️ reconstruction de l’image Docker requise':''} · SHA-256 ${String(st.sha256||'').slice(0,12)}…`);if(st.version&&st.launcher_update&&!st.requires_rebuild)lines.push('ℹ️ Cette release modifie bootstrap.py : le code s’active ici, le lanceur sera mis à jour au prochain rebuild Docker / redéploiement.');if(a.version)lines.push(`Overlay actif : ${a.version}`);if(!s.bootstrap_managed)lines.push('ℹ️ Déploie d’abord cette release (Dockerfile/run.sh v0.1.176+) pour activer les futures mises à jour sans PC.');if(!s.enabled)lines.push('ℹ️ Ajoute GSH_SELF_UPDATE_ENABLED=1 une seule fois côté déploiement pour autoriser Appliquer/Rollback.');out.textContent=lines.join('\n')}
async function usePublisherForUpdates(){try{const r=await api('/api/self-update/use-publisher',{method:'POST',body:'{}'});const us=r.settings||{};$('#update-repo-url').value=us.repo_url||'';$('#update-channel').value=us.channel||'stable';$('#update-token').value='';$('#update-token').placeholder=us.token?'•••••••• — repris côté serveur':'token optionnel';renderSelfUpdateStatus(r.status||{});$('#update-result').textContent='✅ Dépôt Gitea de publication et son token repris côté serveur.'}catch(e){$('#update-result').textContent='❌ '+e.message}}
async function saveUpdateConfig({silent=false}={}){try{const r=await api('/api/self-update/config',{method:'POST',body:JSON.stringify(updateConfigPayload())});$('#update-token').value='';$('#update-token').placeholder=r.settings?.token?'•••••••• — laisser vide pour conserver':'token optionnel';renderSelfUpdateStatus(r.status||{});window.gshUX?.afterUpdateSaved?.();if(!silent)$('#update-result').textContent='✅ Configuration de mise à jour enregistrée.\n'+$('#update-result').textContent;return r}catch(e){if(silent)throw e;$('#update-result').textContent='❌ '+e.message;return null}}
async function checkSelfUpdate(){try{await saveUpdateConfig({silent:true});const r=await api('/api/self-update/check',{method:'POST'});$('#update-result').textContent=`${r.newer?'🆕':'✅'} Version courante ${r.current_version} · dernière ${r.latest_version||r.tag||'?'}${r.newer?' · mise à jour disponible':' · à jour'}\n${r.release_name||''}\n${r.asset_name||'archive du dépôt'}${r.asset_size?` · ${fmtBytes(r.asset_size)}`:''}`}catch(e){$('#update-result').textContent='❌ Vérification : '+e.message}}
async function downloadSelfUpdate(){try{await saveUpdateConfig({silent:true});$('#update-result').textContent='⏳ Téléchargement et validation de la release…';const r=await api('/api/self-update/download',{method:'POST',body:'{}'});const st=r.staged||{};$('#update-result').textContent=`✅ Release ${st.version} préparée · ${fmtBytes(st.size_bytes)} · SHA-256 ${st.sha256}${st.requires_rebuild?'\n⚠️ requirements.txt diffère : rebuild Docker requis, activation distante bloquée.':'\nPrête à être activée.'}${st.launcher_update&&!st.requires_rebuild?'\nℹ️ bootstrap.py modifié : effectif au prochain rebuild Docker / redéploiement.':''}`}catch(e){$('#update-result').textContent='❌ Téléchargement : '+e.message}}
async function waitForSelfRestart(){const out=$('#update-result');out.textContent='⏳ Redémarrage GameSourceHub…';for(let i=0;i<60;i++){await new Promise(r=>setTimeout(r,1000));try{const r=await fetch('/healthz',{cache:'no-store'});if(r.ok){location.reload();return}}catch(_){}}out.textContent='⚠️ Redémarrage demandé mais l’interface ne répond pas encore. Recharge la page.'}
async function applySelfUpdate(){if(!confirm('Activer la release préparée et redémarrer GameSourceHub ?'))return;try{await api('/api/self-update/apply',{method:'POST',body:'{}'});waitForSelfRestart()}catch(e){$('#update-result').textContent='❌ Activation : '+e.message}}
async function rollbackSelfUpdate(){if(!confirm('Revenir à la version précédente et redémarrer GameSourceHub ?'))return;try{await api('/api/self-update/rollback',{method:'POST',body:'{}'});waitForSelfRestart()}catch(e){$('#update-result').textContent='❌ Retour arrière : '+e.message}}

['pub-kind','pub-base','pub-owner','pub-repo','pub-branch','pub-prefix','media-public-url','media-max-age','media-max-cache-gib','media-webp-quality'].forEach(id=>document.addEventListener('input',e=>{if(e.target?.id===id)updateDestinationPreview()}));
['schedule-name','schedule-source','schedule-mode','schedule-timezone','schedule-enabled','schedule-respect-source','schedule-catchup','schedule-retries','schedule-retry-delay','schedule-jitter','schedule-busy-retry','schedule-publish'].forEach(id=>document.addEventListener('input',e=>{if(e.target?.id===id)queueSchedulePreview()}));
document.addEventListener('change',e=>{if(e.target?.id==='media-advertise-enabled'||e.target?.id==='media-optimize-images')updateMediaPreview();if(e.target?.id==='schedule-trigger-type'){renderTriggerFields();queueSchedulePreview()}if(e.target?.id==='schedule-source'){syncScheduleModeOptions();queueSchedulePreview()}if(e.target?.id==='schedule-publish')toggleSchedulePublishOptions();if(e.target?.classList?.contains('schedule-pub-file'))queueSchedulePreview()});

(async()=>{resetScheduleForm();let deep='';try{deep=decodeURIComponent(location.hash.slice(1))}catch{}if(!$$('nav button[data-tab]').some(b=>b.dataset.tab===deep&&deep!=='overview'))startOverviewPolling()})().catch(e=>console.error('Initial dashboard load failed',e));

// v0.1.52 — metadata providers / visible IGDB setup
async function loadIdentityProviders(){
  const result=$('#igdb-provider-result'), pill=$('#igdb-status-pill'), steamResult=$('#steam-provider-result');
  try{
    const p=await api('/api/identity/providers');
    const igdb=p.igdb||{}, steam=p.steam||{};
    const steamKey=$('#steam-web-api-key'), steamState=$('#steam-provider-state');
    if(steamKey){steamKey.value='';steamKey.placeholder=steam.web_api_key_configured?'•••••••• — laisser vide pour conserver':'Clé Web API Steam';steamKey.disabled=steam.web_api_key_from_env===true}
    if(steamState)steamState.textContent=steam.web_api_key_configured?'Index officiel IStoreService jeux-only actif.':'Mode legacy sans clé actif. Ajoute une clé pour l’index officiel complet recommandé par Valve.';
    if(steamResult&&!steamResult.textContent)steamResult.textContent=steam.web_api_key_from_env?'ℹ️ Clé fournie par GSH_STEAM_WEB_API_KEY.':steam.web_api_key_configured?'✅ Clé Steam configurée.':'ℹ️ La clé Steam est optionnelle mais améliore fortement le bind global.';
    const id=$('#igdb-client-id'), secret=$('#igdb-client-secret');
    if(id)id.value=igdb.client_id||'';
    if(secret){secret.value='';secret.placeholder=igdb.client_secret_configured?'•••••••• — laisser vide pour conserver':'Client Secret Twitch';secret.disabled=igdb.client_secret_from_env===true}
    if(id)id.disabled=igdb.client_id_from_env===true;
    const reindex=p.reindex||{};
    if(pill){pill.textContent=reindex.running||reindex.queued?'IGDB · scan en cours':igdb.configured?'IGDB configuré':'IGDB non configuré';pill.className=`status-pill ${reindex.running||reindex.queued?'warning':igdb.configured?'ok':'warning'}`}
    if(result){
      if(reindex.running||reindex.queued){
        const cur=Number(reindex.current||0), total=Number(reindex.total||0), pct=total?Math.min(100,Math.round(cur*100/total)):0;
        const detail=reindex.detail|| (reindex.phase==='waiting_for_scans'?'En attente de la fin des scans':'Attributions Steam / IGDB');
        const prog=reindex.progress||{};
        const extra=prog.phase==='igdb_direct'?` · IGDB exacts ${Number(prog.exact||0).toLocaleString('fr-FR')} · sans correspondance ${Number(prog.misses||0).toLocaleString('fr-FR')} · cache ${Number(prog.cache_hits||0).toLocaleString('fr-FR')} · réseau restant ${Number(prog.remaining||0).toLocaleString('fr-FR')}/${Number(prog.network_total||0).toLocaleString('fr-FR')} · requêtes ${Number(prog.requests||0).toLocaleString('fr-FR')}${prog.workers?` · ${Number(prog.workers)} workers`:''}`:prog.phase==='igdb_fallback'?` · variantes tour ${Number(prog.fallback_round||0)}/${Number(prog.fallback_rounds||0)} · ${Number(prog.fallback_processed||0).toLocaleString('fr-FR')}/${Number(prog.fallback_total||0).toLocaleString('fr-FR')} · résolus ${Number(prog.fallback_resolved||0).toLocaleString('fr-FR')} · requêtes ${Number(prog.requests||0).toLocaleString('fr-FR')}${prog.workers?` · ${Number(prog.workers)} workers`:''}`:prog.phase==='igdb_metadata'?` · métadonnées trouvées ${Number(prog.found||0).toLocaleString('fr-FR')} · cache ${Number(prog.cache_hits||0).toLocaleString('fr-FR')}`:'';
        result.textContent=`⏳ ${detail}${total?` · ${cur.toLocaleString('fr-FR')}/${total.toLocaleString('fr-FR')} (${pct}%)`:''}${extra}. Aucun reload nécessaire.`
      }
      else if(reindex.phase==='error')result.textContent='❌ Dernière passe identité: '+(reindex.last_error||'erreur inconnue');
      else if(reindex.phase==='done'&&reindex.last_result?.identity_scan){const st=reindex.last_result.identity_scan,ig=st.igdb_title_lookup||{},tot=st.binding_totals||{},md=reindex.last_result.identity_metadata||{};const direct=Number(st.igdb_title_exact||0)+Number(st.igdb_title_alias||0)+Number(st.igdb_title_fuzzy||0);result.textContent=`✅ Passe terminée · liés actuels: Steam ${Number(tot.steam||0).toLocaleString('fr-FR')} · IGDB ${Number(tot.igdb||0).toLocaleString('fr-FR')} · propagation locale ${Number(st.lookup_propagated||0).toLocaleString('fr-FR')} · Steam exact ${Number(st.steam_exact||0).toLocaleString('fr-FR')} · Steam→IGDB ${Number(st.igdb_crosswalk||0).toLocaleString('fr-FR')} · GOG→IGDB ${Number(st.igdb_gog_crosswalk||0).toLocaleString('fr-FR')} · Epic→IGDB ${Number(st.igdb_epic_crosswalk||0).toLocaleString('fr-FR')} · Steam via IGDB ${Number(st.steam_from_igdb||0).toLocaleString('fr-FR')} · IGDB direct ${direct.toLocaleString('fr-FR')} (exact ${Number(st.igdb_title_exact||0).toLocaleString('fr-FR')} · alias ${Number(st.igdb_title_alias||0).toLocaleString('fr-FR')} · proche ${Number(st.igdb_title_fuzzy||0).toLocaleString('fr-FR')}) · réseau IGDB ${Number(ig.network_titles||0).toLocaleString('fr-FR')} titre(s) · cache ${Number(ig.cache_hits||0).toLocaleString('fr-FR')}${ig.workers?` · ${Number(ig.workers)} workers`:''} · metadata IGDB ${Number(md.found||0).toLocaleString('fr-FR')} (cache ${Number(md.cache_hits||0).toLocaleString('fr-FR')}) · sans correspondance ${Number(st.unresolved||0).toLocaleString('fr-FR')}${ig.stale_negative_rechecks?` · cache négatif revalidé ${Number(ig.stale_negative_rechecks).toLocaleString('fr-FR')}`:''}${ig.query_errors?` · erreurs requêtes ${ig.query_errors}`:''}${ig.rate_limited?` · rate-limit ${ig.rate_limited}`:''}`;}
      else result.textContent=igdb.client_id_from_env||igdb.client_secret_from_env?'ℹ️ Configuration IGDB fournie par GSH_IGDB_CLIENT_ID / GSH_IGDB_CLIENT_SECRET. Les variables d’environnement sont prioritaires.':igdb.configured?'✅ IGDB est configuré. Une passe automatique est lancée après connexion et après les scans PC.':'⚠️ Renseigne le Client ID et le Client Secret de ton application Twitch Developer.';
    }
    return p;
  }catch(e){if(result)result.textContent='❌ Impossible de charger la configuration IGDB : '+e.message;if(pill){pill.textContent='IGDB erreur';pill.className='status-pill error'};throw e}
}
async function saveSteamProvider(){
  const out=$('#steam-provider-result'), value=$('#steam-web-api-key')?.value.trim()||'';if(out)out.textContent='⏳ Enregistrement Steam…';
  try{if(!value)throw new Error('Renseigne une clé Steam Web API');await api('/api/identity/providers/steam',{method:'POST',body:JSON.stringify({web_api_key:value})});if(out)out.textContent='✅ Clé Steam enregistrée · passe automatique lancée…';await loadIdentityProviders();pollIdentityReindex()}catch(e){if(out)out.textContent='❌ '+e.message}
}
async function testSteamProvider(){
  const out=$('#steam-provider-result');if(out)out.textContent='⏳ Test Steam IStoreService…';
  try{const value=$('#steam-web-api-key')?.value.trim()||'';if(value)await api('/api/identity/providers/steam',{method:'POST',body:JSON.stringify({web_api_key:value})});const r=await api('/api/identity/providers/steam/test',{method:'POST',body:'{}'});if(out)out.textContent='✅ '+(r.message||'Steam API valide')+' · test uniquement, aucun second scan lancé';await loadIdentityProviders();pollIdentityReindex()}catch(e){if(out)out.textContent='❌ '+e.message}
}
async function clearSteamProvider(){
  if(!confirm('Effacer la clé Steam Web API enregistrée ?'))return;const out=$('#steam-provider-result');try{await api('/api/identity/providers/steam',{method:'DELETE'});if(out)out.textContent='✅ Clé Steam effacée · retour au mode legacy.';await loadIdentityProviders()}catch(e){if(out)out.textContent='❌ '+e.message}
}
async function saveIgdbProvider(){
  const out=$('#igdb-provider-result');if(out)out.textContent='⏳ Enregistrement IGDB…';
  try{
    const payload={client_id:$('#igdb-client-id')?.value.trim()||'',client_secret:$('#igdb-client-secret')?.value||''};
    await api('/api/identity/providers/igdb',{method:'POST',body:JSON.stringify(payload)});
    if(out)out.textContent='✅ Identifiants IGDB enregistrés · passe automatique lancée…';await loadIdentityProviders();pollIdentityReindex();
  }catch(e){if(out)out.textContent='❌ '+e.message}
}
async function testIgdbProvider(){
  const out=$('#igdb-provider-result');if(out)out.textContent='⏳ Test d’authentification Twitch / IGDB…';
  try{
    // Save first when the user has typed credentials so Test always checks what is visible.
    const id=$('#igdb-client-id')?.value.trim()||'', secret=$('#igdb-client-secret')?.value||'';
    if(id&&secret)await api('/api/identity/providers/igdb',{method:'POST',body:JSON.stringify({client_id:id,client_secret:secret})});
    const r=await api('/api/identity/providers/igdb/test',{method:'POST',body:'{}'});
    if(out)out.textContent=(r.title_search_ok===false?'⚠️ ':'✅ ')+(r.message||'Authentification IGDB valide')+' · test uniquement, aucun second scan lancé';await loadIdentityProviders();pollIdentityReindex();
  }catch(e){if(out)out.textContent='❌ '+e.message}
}
async function clearIgdbProvider(){
  if(!confirm('Effacer les identifiants IGDB enregistrés dans GameSourceHub ?'))return;
  const out=$('#igdb-provider-result');
  try{await api('/api/identity/providers/igdb',{method:'DELETE'});if(out)out.textContent='✅ Identifiants IGDB effacés.';await loadIdentityProviders()}catch(e){if(out)out.textContent='❌ '+e.message}
}

// v0.1.51 — identity review / publication gate
let identityReloadTimer=null;
function queueIdentityReload(){clearTimeout(identityReloadTimer);identityReloadTimer=setTimeout(()=>loadIdentityReview(),250)}
function identityStatusLabel(s){return ({auto_validated:'✅ Validé automatiquement',approved:'✅ Validé',manual_lock:'🔒 Manuel',needs_review:'⚠️ À vérifier',unresolved:'❔ Sans correspondance',rejected:'⛔ Rejeté'})[s]||s}
async function loadIdentityReview(){
  const q=$('#identity-q')?.value||'', status=$('#identity-status')?.value||'';
  try{
    const r=await api(`/api/identity-review?q=${encodeURIComponent(q)}&status=${encodeURIComponent(status)}&limit=500`);
    const s=r.summary||{};
    if($('#identity-summary'))$('#identity-summary').innerHTML=[['Total',s.total],['Validés automatiquement',s.auto_validated],['Validés',s.approved],['Manuels',s.manual_lock],['À vérifier',s.needs_review],['Sans correspondance',s.unresolved],['Rejetés',s.rejected]].map(x=>`<div class="identity-stat"><b>${Number(x[1]||0).toLocaleString('fr-FR')}</b>${esc(x[0])}</div>`).join('');
    const rows=r.items||[];
    if($('#identity-list'))$('#identity-list').innerHTML=rows.length?rows.map(x=>{const steamCandidates=x.id_candidates?.steam_appid||[],igdbCandidates=x.id_candidates?.igdb_id||[];const steamShown=steamCandidates.length?steamCandidates.join(' / '):(x.external_ids?.steam_appid||'—');const igdbShown=igdbCandidates.length?igdbCandidates.join(' / '):(x.external_ids?.igdb_id||'—');const conflict=(steamCandidates.length>1||igdbCandidates.length>1);const lookup=(x.lookup_title||'').trim(),shown=(x.canonical_title||'').trim(),lookupHint=lookup&&lookup.toLocaleLowerCase()!==shown.toLocaleLowerCase()?`<br><span class="muted small">Recherche auto → ${esc(lookup)}</span>`:'';return `<div class="identity-row"><div><b>${esc(x.canonical_title||'Sans titre')}</b><br><span class="muted">${Number(x.release_count||0)} version(s) · ${esc((x.versions||[]).slice(0,4).join(', ')||'version inconnue')}</span>${lookupHint}${conflict?'<br><span class="warn">⚠️ IDs contradictoires entre sources</span>':''}</div><div class="identity-status">${identityStatusLabel(x.review_status)}<br><span class="muted">${Math.round(Number(x.confidence||0)*100)}% · ${esc(x.match_method||'unknown')}</span></div><div class="ids">Steam: ${esc(steamShown)}<br>IGDB: ${esc(igdbShown)}<br>${esc((x.canonical_game_ids||[x.canonical_game_id]).filter(Boolean).join(' / '))}</div><div class="identity-actions"><button class="secondary" onclick="openIdentityEditor(${jsArg(JSON.stringify({binding_key:x.binding_key,title:x.canonical_title,steam:x.external_ids?.steam_appid||'',igdb:x.external_ids?.igdb_id||''}))})">Corriger</button>${x.review_status==='needs_review'?`<button class="good" onclick="setIdentityReview(${jsArg(x.binding_key)},'approved')">Valider</button>`:''}<button class="secondary" onclick="setIdentityReview(${jsArg(x.binding_key)},'rejected')">Rejeter</button></div></div>`}).join(''):'<p class="muted">Aucune attribution correspondant au filtre.</p>';
  }catch(e){if($('#identity-list'))$('#identity-list').innerHTML=`<p class="warn">❌ ${esc(e.message)}</p>`}
  loadIdentityGate().catch(()=>{});
}
function openIdentityEditor(raw){const x=JSON.parse(raw);$('#identity-editor').hidden=false;$('#identity-edit-key').value=x.binding_key||'';$('#identity-edit-title').value=x.title||'';$('#identity-edit-steam').value=x.steam||'';$('#identity-edit-igdb').value=x.igdb||'';$('#identity-candidates').innerHTML=''}
function closeIdentityEditor(){if($('#identity-editor'))$('#identity-editor').hidden=true}
async function setIdentityReview(key,status){try{await api(`/api/identity-review/${encodeURIComponent(key)}`,{method:'POST',body:JSON.stringify({status})});await loadIdentityReview()}catch(e){notify('❌ '+e.message,'error')}}
async function saveIdentityOverride(){try{const title=$('#identity-edit-title').value.trim();if(!title)throw new Error('Titre requis');const payload={binding_key:$('#identity-edit-key').value,title,steam_appid:$('#identity-edit-steam').value.trim()||null,igdb_id:$('#identity-edit-igdb').value.trim()||null};await api('/api/identity-bindings',{method:'POST',body:JSON.stringify(payload)});closeIdentityEditor();await loadIdentityReview()}catch(e){notify('❌ '+e.message,'error')}}
async function searchSteamCandidates(){const q=$('#identity-edit-title').value.trim();if(!q)return;const box=$('#identity-candidates');box.innerHTML='⏳ Recherche…';try{const r=await api(`/api/identity-review/candidates/steam?q=${encodeURIComponent(q)}&limit=20`);box.innerHTML=(r.items||[]).map(x=>`<div class="candidate-row"><span><b>${esc(x.name)}</b><br><span class="muted">Steam ${esc(x.steam_appid)}</span></span><button onclick="selectSteamCandidate(${jsArg(String(x.steam_appid??''))})">Utiliser</button></div>`).join('')||'<p class="muted">Aucun candidat.</p>'}catch(e){box.innerHTML=`<p class="warn">❌ ${esc(e.message)}</p>`}}
let identityReindexPollTimer=null;
async function pollIdentityReindex(){
  clearTimeout(identityReindexPollTimer);
  try{
    const s=await api('/api/identity/reindex-status');
    if(s.running||s.queued){
      const out=$('#igdb-provider-result'),cur=Number(s.current||0),total=Number(s.total||0);
      if(out)out.textContent=`⏳ ${s.detail||(s.phase==='waiting_for_scans'?'En attente de la fin des scans':'Attributions Steam / IGDB')}${total?` · ${cur.toLocaleString('fr-FR')}/${total.toLocaleString('fr-FR')} (${Math.min(100,Math.round(cur*100/total))}%)`:''}`;
      identityReindexPollTimer=setTimeout(pollIdentityReindex,1500);return;
    }
    // UIPERF-05: the hidden legacy review is not reloaded; the providers are read once, at the end.
    if($('#gsh-legacy-identity-review')&&!$('#gsh-legacy-identity-review').hidden)await loadIdentityReview();else await loadIdentityGate();
    await loadIdentityProviders();
    if(typeof window.gshCatalogAdminRefresh==='function')window.gshCatalogAdminRefresh();
  }catch(e){identityReindexPollTimer=setTimeout(pollIdentityReindex,4000)}
}
async function rebuildIdentityReview(){const box=$('#identity-list');if(box)box.innerHTML='⏳ Passe Steam/IGDB lancée en arrière-plan…';try{await api('/api/identity-review/rebuild',{method:'POST',body:'{}'});pollIdentityReindex()}catch(e){if(box)box.innerHTML=`<p class="warn">❌ ${esc(e.message)}</p>`}}
async function downloadIdentityDiagnostics(){
  const out=$('#igdb-provider-result');
  try{if(out)out.textContent='⏳ Préparation du diagnostic identité…';await downloadEndpoint('/api/identity/diagnostics/latest','gamesourcehub-identity-diagnostics-latest.zip','#igdb-provider-result');if(out)out.textContent='✅ Diagnostic identité exporté.'}catch(e){if(out)out.textContent='❌ '+e.message}
}
async function loadIdentityGate(){try{const g=await api('/api/identity-review/gate');if($('#identity-gate-status'))$('#identity-gate-status').innerHTML=g.ok?'✅ <b>Publication autorisée</b>':'⛔ <b>Publication bloquée</b> : '+(g.blockers||[]).map(x=>`${esc(identityStatusLabel(x.status))}: ${x.count}`).join(' · ');return g}catch(e){return null}}
async function loadIdentityPolicy(){try{const p=await api('/api/identity-review/policy');if($('#identity-gate-enabled'))$('#identity-gate-enabled').checked=!!p.enabled;if($('#identity-gate-review'))$('#identity-gate-review').checked=!!p.block_needs_review;if($('#identity-gate-rejected'))$('#identity-gate-rejected').checked=!!p.block_rejected;if($('#identity-gate-unresolved'))$('#identity-gate-unresolved').checked=!!p.block_unresolved;await loadIdentityGate()}catch(e){}}
async function saveIdentityPolicy(){if(!$('#identity-gate-enabled'))return;await api('/api/identity-review/policy',{method:'POST',body:JSON.stringify({enabled:$('#identity-gate-enabled').checked,block_needs_review:$('#identity-gate-review').checked,block_rejected:$('#identity-gate-rejected').checked,block_unresolved:$('#identity-gate-unresolved').checked})});await loadIdentityGate()}
// S5: each change is saved at once; say so, and say when it failed.
['identity-gate-enabled','identity-gate-review','identity-gate-rejected','identity-gate-unresolved'].forEach(id=>document.addEventListener('change',e=>{if(e.target?.id===id)saveIdentityPolicy().then(()=>{const s=$('#identity-gate-saved');if(s)s.textContent='Enregistré.'}).catch(err=>{window.gshUX?.toast?.('Contrôle des identités non enregistré : '+(err.detail||err.message),'error');loadIdentityPolicy()})}));

function selectSteamCandidate(appid){if($('#identity-edit-steam'))$('#identity-edit-steam').value=String(appid||'')}

['resolver-advertise-enabled','resolver-public-url','resolver-policy'].forEach(id=>{const el=document.getElementById(id);if(el)el.addEventListener('input',()=>updateResolverPreview())});


// ---- Cloudflare solver (NAV-10, S1) ----------------------------------------------------------
// One global setting for the scans: automatic discovery on the network, a fixed address, or off.
// A source's own setting wins over it. Saving posts {url:''|'off'|address}, as the API expects.
const CF_ORIGINS={setting:'réglage global',environment:'variable d’environnement',network:'trouvé sur le réseau'};
let cfSolverLoading=null;
function cfSolverSync(){const mode=$('#cf-solver-mode')?.value,field=$('#cf-solver-url-field');if(field)field.hidden=mode!=='address'}
function renderCloudflareSolver(s,{fill=false}={}){
  const mode=$('#cf-solver-mode'),url=$('#cf-solver-url'),status=$('#cf-solver-status');if(!mode||!status)return;
  if(fill){mode.value=['automatic','address','off'].includes(s.mode)?s.mode:'automatic';if(url)url.value=s.mode==='address'?(s.setting||''):'';cfSolverSync();window.gshUX?.afterCloudflareLoaded?.()}
  status.replaceChildren();
  if(s.mode==='off'){status.textContent='Désactivé partout : aucune page n’est envoyée au solveur.';return}
  if(!s.endpoint){status.textContent='Aucun solveur trouvé';return}
  const where=document.createElement('span');where.translate=false;where.textContent=s.endpoint;
  const origin=CF_ORIGINS[s.origin]?` · ${CF_ORIGINS[s.origin]}`:'';
  status.append('Utilisé : ',where,` · ${s.available?'joignable':'injoignable'}${origin}`);
}
async function loadCloudflareSolver({fill=true}={}){
  if(!$('#cf-solver-card'))return null;
  if(cfSolverLoading)return cfSolverLoading;
  const status=$('#cf-solver-status');
  // Unsaved edits are kept while the page is reloaded.
  const keep=fill&&window.gshUX?.dirtyCloudflare?.();
  cfSolverLoading=api('/api/cloudflare-solver').then(s=>{renderCloudflareSolver(s,{fill:fill&&!keep});return s})
    .catch(e=>{if(status)status.textContent='État du solveur indisponible : '+(e.detail||e.message);return null})
    .finally(()=>{cfSolverLoading=null});
  return cfSolverLoading;
}
async function saveCloudflareSolver(){
  const mode=$('#cf-solver-mode')?.value,url=$('#cf-solver-url');
  if(mode==='address'&&url&&!url.reportValidity())return;
  const value=mode==='off'?'off':mode==='address'?String(url?.value||'').trim():'';
  if(mode==='address'&&!value){notify('Saisis l’adresse du solveur, ou choisis le mode automatique.','error');url?.focus();return}
  const button=$('#cf-solver-save');if(button)button.disabled=true;
  try{
    const s=await api('/api/cloudflare-solver',{method:'POST',body:JSON.stringify({url:value})});
    renderCloudflareSolver(s,{fill:true});
    notify('Solveur Cloudflare enregistré.','success');
  }catch(e){notify('Solveur Cloudflare refusé : '+(e.detail||e.message),'error')}
  finally{if(button)button.disabled=false}
}
document.addEventListener('change',e=>{if(e.target?.id==='cf-solver-mode')cfSolverSync()});
document.addEventListener('click',e=>{
  if(e.target.closest?.('#cf-solver-save'))saveCloudflareSolver();
  else if(e.target.closest?.('#cf-solver-check'))loadCloudflareSolver({fill:false});
});
