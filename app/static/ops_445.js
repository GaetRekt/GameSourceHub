/* GameSourceHub 0.1.445 — operations views.
   1. What runs now (scans, the automatic rebuild + publication, link checks) on every page:
      header pill, a count on « Tâches & journaux », the « En ce moment » strip of the Overview.
      One light GET /api/ops/overview per minute (20 s while work runs), none while the browser
      tab is hidden, none while the Overview already polls it.
   2. Honest memory tile (container usage, page cache included), last start, sources to handle.
   3. Link-health automation card (state, pause/resume behind a confirmation).
   4. Jobs filters (scans, automation, failures) and grouped link-health rechecks.
   5. Scans confirmed inline before launch (last duration, work running now); same request body.
   6. Failure causes in one readable line, the technical trace folded.
   Data written into HTML always goes through esc(). */

let opsLast=null;
let opsHeaderTimer=null;
let opsSourceHealth={at:0,rows:null,pending:null};
let jobsFilter={kind:'scans',source:''};
const jobsOpenGroups=new Set();
let linkHealthLast=null;
let publishFollowing=null;
let opsAttentionHtml='';
const OPS_FAILED=['failed','interrupted','error'];

function fmtUptime(seconds){
  const s=Math.max(0,Math.round(Number(seconds)||0));
  const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);
  if(d)return `${d} ${globalThis.gshLang==='en'?'d':'j'} ${h} h`;
  if(h)return `${h} h ${m} min`;
  return `${m} min`;
}
function opsSince(value){const t=Date.parse(sqlUtc(value));return Number.isFinite(t)?Math.max(0,(Date.now()-t)/1000):null}
function opsSourceName(slug){const p=(pluginCache||[]).find(x=>x.slug===slug);const h=(opsSourceHealth.rows||[]).find(x=>x.slug===slug);return p?.name||h?.name||slug||'source'}

// ---- What runs now ------------------------------------------------------------------------
function opsActiveLines(d){
  const act=d?.active;if(!act)return null;
  const lines=[];
  const pub=act.publish;
  if(pub){
    const elapsed=pub.elapsed_seconds==null?'':` · depuis ${fmtUptime(pub.elapsed_seconds)}`;
    const what=pub.rebuild?(pub.trigger==='link_health_automation'?'Reconstruction et publication automatiques':'Reconstruction et publication'):'Publication des catalogues';
    lines.push({text:`${what}${elapsed}${pub.trigger==='link_health_automation'?' · déclenchée par la santé des liens':''}`,go:'publisher'});
  }
  for(const j of act.jobs||[]){
    const since=opsSince(j.started_at);
    const pct=Math.round(Math.max(0,Math.min(1,Number(j.progress||0)))*100);
    const name=typeof jobPlainName==='function'?jobPlainName(j.source):opsSourceName(j.source);
    lines.push({text:`${name} · ${modeLabel(j.mode)} · ${pct} %${since==null?'':` · depuis ${fmtUptime(since)}`}`,job:j.id,source:j.source});
  }
  if(act.linkHealth?.running&&!(act.jobs||[]).some(j=>opsAutomationSlug(j.source)))lines.push({text:'Contrôle automatique des liens en cours',go:'automation'});
  return lines;
}
function setJobsBadge(n){
  const btn=document.querySelector('#primary-navigation button[data-tab="jobs"]');if(!btn)return;
  let badge=btn.querySelector('.nav-badge');
  if(!n){badge?.remove();return}
  if(!badge){badge=document.createElement('span');badge.className='nav-badge';btn.append(badge)}
  badge.innerHTML=`<span aria-hidden="true">${Number(n)}</span><span class="ops-sr">, ${Number(n)} tâche(s) en cours</span>`;
}
function updateHeaderStatus(d){
  opsLast=d;
  const header=$('#header-live-health');if(!header)return;
  const a=d.api24h||{},attention=attentionErrors(a);
  const lines=opsActiveLines(d);
  const running=lines?lines.length:0;
  setJobsBadge((d.active?.jobs||[]).length);
  if(running){
    // API errors keep the warning colour and their count while work runs (scans last hours).
    header.className='status-pill '+(attention>0?'warning':'running');
    header.textContent=attention>0?`${running} tâche(s) en cours · ${attention.toLocaleString('fr-FR')} erreur(s) API / 24 h`:`${running} tâche(s) en cours`;
    header.title=[...lines.map(x=>x.text),`API : ${errorBreakdown(a)}`].join('\n');
  }else{
    const bad=attention>0;header.className='status-pill '+(bad?'warning':'ok');
    header.textContent=bad?`API · ${attention.toLocaleString('fr-FR')} erreur(s) / 24 h`:'API opérationnelle';header.title=errorBreakdown(a);
  }
}
function scheduleHeaderStatusPoll(){
  clearTimeout(opsHeaderTimer);opsHeaderTimer=null;
  if(document.hidden)return;
  const busy=Number(opsLast?.active?.count||0)>0;
  opsHeaderTimer=setTimeout(refreshHeaderStatus,busy?20000:60000);
}
async function refreshHeaderStatus(){
  try{
    // The Overview polls the same snapshot every 30 s and updates the header itself.
    if(!overviewTabActive()&&!document.hidden)updateHeaderStatus(await api('/api/ops/overview'));
  }catch(e){const header=$('#header-live-health');if(header){header.className='status-pill error';header.textContent='Supervision indisponible';header.title=e.message}}
  finally{scheduleHeaderStatusPoll()}
}
function renderOverviewNow(d){
  opsLast=d;
  ensureOverviewSources();
  const box=$('#overview-now'),list=$('#overview-now-list');if(!box||!list)return;
  const lines=opsActiveLines(d);
  if(!lines){box.hidden=true;return}  // older server: no « active » block
  box.hidden=false;
  if(lines.length){
    list.innerHTML=lines.map(x=>`<div class="overview-detail-row"><span class="status-pill running">${esc(x.text)}</span>${x.job?`<button type="button" class="secondary" data-open-job="${Number(x.job)||0}" data-job-source="${esc(x.source||'')}" data-job-status="running">Ouvrir</button>`:`<button type="button" class="secondary" data-go-tab="${esc(x.go||'jobs')}">Ouvrir</button>`}</div>`).join('');
  }else{
    const lh=d.active.linkHealth;
    const parts=['Rien ne tourne'];
    if(lh)parts.push(lh.enabled?'contrôle automatique des liens actif':'contrôle automatique des liens en pause');
    if(lh&&!lh.exportsCurrent)parts.push(lh.enabled?'exports à republier : reconstruction automatique prévue sous 5 min':'exports à republier');
    list.innerHTML=`<div class="overview-detail-row"><span class="status-pill ok">${esc(parts.join(' · '))}</span><button type="button" class="secondary" data-go-tab="automation">Automatisation</button></div>`;
  }
}

// ---- Memory, last start ---------------------------------------------------------------------
function ramTile(p){
  const cg=Number(p.cgroup_memory_bytes||0),lim=Number(p.cgroup_memory_limit_bytes||0);
  let extra='';
  if(cg>0&&lim>0){
    const pct=Math.min(100,Math.round(cg/lim*100));
    extra=`<small>Conteneur ${esc(fmtBytes(cg))} / ${esc(fmtBytes(lim))} · cache disque compris</small><div class="ops-meter${pct>=85?' attention':''}" role="img" aria-label="Conteneur à ${pct} % de sa limite"><i style="width:${pct}%"></i></div>`;
  }
  return `<div class="ops-stat" data-ops-tile="ram"><span>RAM serveur</span><strong>${esc(fmtBytes(p.rss_bytes||0))}</strong><small>${Number(p.threads||0)} threads · en ligne depuis ${esc(fmtUptime(p.uptime_seconds))}</small>${extra}</div>`;
}
function lastStartRow(d){
  const p=d.process||{};
  let started=d.started_at;
  if(!started&&d.generated_at&&p.uptime_seconds!=null){const t=Date.parse(d.generated_at);if(Number.isFinite(t))started=new Date(t-Number(p.uptime_seconds)*1000).toISOString()}
  const n=Number(d.recent_jobs?.interrupted_since_start||0);
  const oom=p.cgroup_oom_events;
  const value=`${started?formatDate(started):'—'} · il y a ${fmtUptime(p.uptime_seconds)}${n?` · ${n} scan(s) interrompu(s)`:''}`;
  return ['Dernier démarrage',value,oom==null?'manque de mémoire : inconnu':`${oom} arrêt(s) pour manque de mémoire depuis le démarrage`];
}

// ---- Sources to handle -----------------------------------------------------------------------
function rememberSourceHealth(rows){if(Array.isArray(rows))opsSourceHealth={at:Date.now(),rows:[...rows],pending:null}}
function overviewSourcesKey(){return String(opsSourceHealth.at||0)}
function ensureOverviewSources(force=false){
  if(opsSourceHealth.pending)return opsSourceHealth.pending;
  if(!force&&opsSourceHealth.rows&&Date.now()-opsSourceHealth.at<300000){renderOverviewAttention();return null}
  opsSourceHealth.pending=api('/api/source-health').then(rows=>{rememberSourceHealth(rows);refreshSourcesTile();renderOverviewAttention()}).catch(()=>{opsSourceHealth.pending=null});
  return opsSourceHealth.pending;
}
function sourcesTile(){
  const rows=opsSourceHealth.rows;
  if(!rows)return overviewStat('Sources','—','Chargement de l’état des sources…').replace('<div class="ops-stat','<div data-ops-tile="sources" class="ops-stat');
  const err=rows.filter(h=>h.status==='error').length,warn=rows.filter(h=>h.status==='warning').length;
  return overviewStat('Sources',`${err} en échec`,`${warn} à surveiller · sur ${rows.length} sources`,err?'attention':'good').replace('<div class="ops-stat','<div data-ops-tile="sources" class="ops-stat');
}
function refreshSourcesTile(){const tile=document.querySelector('#ops-stat-grid [data-ops-tile="sources"]');if(tile)tile.outerHTML=sourcesTile()}
function opsInterrupted(h){return String(h.last_attempt_status||'')==='interrupted'}
function renderOverviewAttention(){
  const box=$('#overview-attention'),list=$('#overview-attention-list');const rows=opsSourceHealth.rows;
  if(!box||!list||!rows)return;
  const interrupted=rows.filter(opsInterrupted);
  const repeated=rows.filter(h=>!opsInterrupted(h)&&Number(h.consecutive_failures||0)>=2);
  const other=rows.filter(h=>!opsInterrupted(h)&&Number(h.consecutive_failures||0)<2&&['error','warning'].includes(h.status));
  const restart=Number(opsLast?.recent_jobs?.interrupted_since_start||0);
  // An open « Relancer le scan » confirmation stays until the operator answers it: the poll
  // (every 30 s) waits instead of rebuilding the rows under the pointer.
  if(list.querySelector('.ops-confirm'))return;
  if(!interrupted.length&&!repeated.length&&!other.length&&!restart){box.hidden=true;list.innerHTML='';opsAttentionHtml='';return}
  const row=(h,note,relaunch)=>`<div class="overview-detail-row ops-source-row" data-attention-source="${esc(h.slug)}"><span><b translate="no">${esc(h.name||h.slug)}</b><small>${esc(note)}</small></span><span class="actions compact"><button type="button" class="secondary" data-open-source="${esc(h.slug)}">Ouvrir</button>${relaunch?`<button type="button" class="secondary" onclick="askRelaunch(${jsArg(h.slug)},this)">Relancer le scan</button>`:''}</span></div>`;
  const parts=[];
  if(restart)parts.push(`<div class="overview-detail-row"><span>${restart} scan(s) interrompu(s) par le dernier redémarrage</span><button type="button" class="secondary" data-go-tab="jobs" data-jobs-filter="failures">Voir les échecs</button></div>`);
  if(interrupted.length)parts.push(`<h3>Interrompues par un redémarrage · ${interrupted.length}</h3>`+interrupted.map(h=>row(h,`Dernier essai ${formatDate(h.last_attempt_started_at||h.last_attempt_at)}${h.last_attempt_mode?' · '+modeLabel(h.last_attempt_mode):''}`,true)).join(''));
  if(repeated.length)parts.push(`<h3>Échecs répétés · ${repeated.length}</h3>`+repeated.map(h=>row(h,`${Number(h.consecutive_failures)} échec(s) de suite · dernier succès ${h.last_success_at?formatDate(h.last_success_at):'jamais'}${readableCause(h).short?' · '+readableCause(h).short:''}`,false)).join(''));
  if(other.length)parts.push(`<h3>À surveiller · ${other.length}</h3>`+other.map(h=>row(h,`${statusLabel(h.status)}${readableCause(h).short?' · '+readableCause(h).short:Number(h.quarantine_items||0)?` · ${Number(h.quarantine_items)} mises de côté`:''}`,false)).join(''));
  const html=parts.join('');
  if(html!==opsAttentionHtml||!list.innerHTML){list.innerHTML=html;opsAttentionHtml=html}
  box.hidden=false;
}
async function askRelaunch(slug,btn){
  const host=btn.closest('.ops-source-row');if(!host)return;
  host.querySelector('.ops-confirm')?.remove();
  const busy=opsActiveLines(opsLast)||[];
  const box=document.createElement('div');box.className='ops-confirm';box.setAttribute('role','group');box.setAttribute('aria-label','Confirmer le scan');
  box.innerHTML=`<p>Mettre à jour cette source : <b translate="no">${esc(opsSourceName(slug))}</b></p>${busy.length?`<p class="warn">${opsBusyHtml(busy)}</p>`:''}<div class="actions compact"><button type="button" class="good" data-confirm="go">${busy.length?'Lancer quand même':'Lancer'}</button><button type="button" class="secondary" data-confirm="cancel">Annuler</button></div>`;
  host.append(box);box.querySelector('[data-confirm="go"]').focus();
  box.addEventListener('click',async e=>{
    const b=e.target.closest('[data-confirm]');if(!b)return;
    if(b.dataset.confirm==='cancel'){box.remove();btn.focus();return}
    b.disabled=true;
    try{
      if(!(pluginCache||[]).some(p=>p.slug===slug)){const ps=await api('/api/plugins');if(Array.isArray(ps))pluginCache=ps}
      const p=pluginCache.find(x=>x.slug===slug);
      const x=await api(`/api/plugins/${encodeURIComponent(slug)}/run`,{method:'POST',body:JSON.stringify({mode:p?.authoritative_snapshot?'full':'incremental'})});
      box.remove();opsOpenJob(x.job_id,slug,'running');
    }catch(err){b.disabled=false;notify('❌ Impossible de lancer le scan : '+err.message,'error')}
  });
}

// ---- Failure causes ----------------------------------------------------------------------
function opsCauseLine(text){
  const raw=String(text||'').trim();if(!raw)return '';
  const host=raw.match(/host='([^']+)'/);
  if(host&&/Max retries|ConnectionError|NameResolution|timed out|Timeout|ConnectTimeout|ConnectionRefused/i.test(raw))return `${host[1]} injoignable après plusieurs essais`;
  if(!/^Traceback/.test(raw))return raw.split('\n')[0].slice(0,220);
  // The stored reason is cut at 300 characters: its last line is often a line of code.
  // Only an exception line (« requests.exceptions.ConnectionError: … ») is a cause.
  const lines=raw.split('\n').map(x=>x.trim()).filter(Boolean);
  const exc=[...lines].reverse().find(x=>/^[A-Za-z_][\w.]*(?:Error|Exception|Exit|Timeout|Interrupt)\b/.test(x));
  return (exc||'').slice(0,220);
}
function readableCause(h){
  const reason=String(h.last_failure_reason||'').trim(),attempt=String(h.last_attempt_error||'').trim();
  const isTrace=/^Traceback/.test(reason);
  let short=opsCauseLine(reason);
  // A cut traceback (300 characters) often ends inside a frame: the attempt error says more.
  if(!short&&attempt)short=opsCauseLine(attempt);
  return {short,trace:isTrace||reason.length>220?reason:'',attempt};
}
function causeRepeats(h){const c=readableCause(h);const a=c.attempt;return !!a&&(a===String(h.last_failure_reason||'').trim()||opsCauseLine(a)===c.short)}
function healthCauseHtml(h){
  if(!h.last_failure_reason)return '';
  const c=readableCause(h);
  return `<span class="health-failure-reason"><b>Cause :</b> ${esc(c.short||h.last_failure_reason)}</span>${c.trace?`<details class="ops-trace"><summary>Trace technique</summary><pre>${esc(c.trace)}</pre></details>`:''}`;
}
function sourceCauseHtml(h){
  const c=readableCause(h);const id=Number(h.last_job?.id||0);
  return `${c.short?`<span class="ops-cause" title="${esc(c.short)}">${esc(c.short)}</span>`:''}${id?`<button type="button" class="link-button" data-open-job="${id}" data-job-source="${esc(h.slug||'')}" data-job-status="${esc(h.last_job?.status||'')}">Voir la tâche #${id}</button>`:''}`;
}

// ---- Scan launch -------------------------------------------------------------------------
async function askScan(slug,mode,options,btn){
  const card=btn?.closest('[data-plugin]');
  if(!card){runPlugin(slug,mode,options);return}
  card.querySelector('.scan-confirm')?.remove();
  const box=document.createElement('div');box.className='ops-confirm scan-confirm';box.setAttribute('role','group');box.setAttribute('aria-label','Confirmer le scan');
  const what=options?.exhaustive?'Scan complet : lit le site jusqu’à sa dernière page, souvent plusieurs heures':(mode==='full'?'Mise à jour : recharge la liste complète publiée par la source.':'Mise à jour : relit les pages récentes de la source.');
  // S9: unsaved settings are either saved first or set aside; a test limit is said.
  const dirty=card.classList.contains('ux-is-dirty');
  const limit=Number(card.querySelector('[data-key="max_items"]')?.value||0);
  const warn=[dirty?'<p class="warn small">Les réglages modifiés de cette source seront enregistrés avant le scan.</p>':'',limit>0?`<p class="warn small">Limite de test active : ${limit} entrées.</p>`:''].join('');
  const buttons=dirty?'<button type="button" class="good" data-confirm="go">Enregistrer et lancer</button><button type="button" class="secondary" data-confirm="saved">Lancer avec les réglages enregistrés</button>':'<button type="button" class="good" data-confirm="go">Lancer</button>';
  box.innerHTML=`<p><b>${esc(what)}</b></p>${warn}<p class="muted small" data-scan-last>Lecture de l’état…</p><p class="muted small" data-scan-busy></p><div class="actions compact">${buttons}<button type="button" class="secondary" data-confirm="cancel">Annuler</button></div>`;
  card.querySelector('.actions')?.after(box);
  box.querySelector('[data-confirm="go"]').focus();
  box.addEventListener('click',e=>{
    const b=e.target.closest('[data-confirm]');if(!b)return;
    box.remove();
    if(b.dataset.confirm==='go')Promise.resolve(runPlugin(slug,mode,options)).finally(()=>setTimeout(refreshHeaderStatus,1500));
    else if(b.dataset.confirm==='saved'){window.gshUX?.resetSource?.(slug);Promise.resolve(runPlugin(slug,mode,options,{save:false})).finally(()=>setTimeout(refreshHeaderStatus,1500))}
    else btn.focus();
  });
  const h=(opsSourceHealth.rows||[]).find(x=>x.slug===slug);
  const last=box.querySelector('[data-scan-last]');
  if(last)last.textContent=h?.last_success_at?`Dernier succès : ${formatDate(h.last_success_at)} · durée ${fmtDuration(h.last_duration_seconds)}`:'Aucun scan réussi enregistré';
  try{
    const d=await api('/api/ops/overview');updateHeaderStatus(d);
    if(!box.isConnected)return;
    const lines=opsActiveLines(d),busy=box.querySelector('[data-scan-busy]'),go=box.querySelector('[data-confirm="go"]');
    if(!lines){busy.textContent='';return}
    if(lines.length){busy.className='warn small';busy.innerHTML=opsBusyHtml(lines);go.textContent=dirty?'Enregistrer et lancer quand même':'Lancer quand même'}
    else busy.textContent='Rien ne tourne en ce moment.';
  }catch{const busy=box.querySelector('[data-scan-busy]');if(busy)busy.textContent=''}
}
// One line per running item, then the advice: separate text nodes, each translated on its own.
function opsBusyHtml(lines){return `<span>En cours :</span>${lines.map(x=>`<br><span>${esc(x.text)}</span>`).join('')}<br><span>Lancer en parallèle augmente la mémoire ; mieux vaut attendre la fin.</span>`}
function opsOpenJob(id,slug,status){
  if(slug)jobsFilterAdmit(slug,status);
  $$('nav button[data-tab]').find(b=>b.dataset.tab==='jobs')?.click();
  setTimeout(()=>openJob(Number(id)),180);
}

// ---- Jobs filters ------------------------------------------------------------------------
// 0.1.445: the link refresh of the exports (job « link-refresh ») is automation too.
const OPS_AUTOMATION_SLUGS=['link-health','link-refresh'];
function opsAutomationSlug(slug){return OPS_AUTOMATION_SLUGS.includes(String(slug||''))}
function jobsFilterQuery(){
  const {kind,source}=jobsFilter,q=new URLSearchParams();
  if(kind==='scans')q.set('exclude_source',OPS_AUTOMATION_SLUGS.join(','));
  if(kind==='automation')q.set('source',OPS_AUTOMATION_SLUGS.join(','));
  if(kind==='failures')q.set('status','failed,interrupted');
  if(source&&kind!=='automation')q.set('source',source);
  q.set('fields','list'); // UIPERF-04: list rows only, no logs or summaries
  const keep=j=>{
    const slug=String(j.source_slug||'');
    if(kind==='scans'&&opsAutomationSlug(slug))return false;
    if(kind==='automation'&&!opsAutomationSlug(slug))return false;
    if(kind==='failures'&&!['failed','interrupted'].includes(String(j.status||'')))return false;
    return !(source&&kind!=='automation'&&slug!==source);
  };
  const qs=q.toString();
  return {url:'/api/jobs'+(qs?'?'+qs:''),keep,key:`${kind}|${source}`};
}
function jobsLoaded(js){
  const sel=$('#jobs-source-filter');
  if(sel){
    const slugs=new Set([...(pluginCache||[]).map(p=>p.slug),...js.map(j=>String(j.source_slug||'')).filter(s=>s&&!opsAutomationSlug(s)),...(jobsFilter.source?[jobsFilter.source]:[])]);
    const have=[...sel.options].map(o=>o.value).filter(Boolean);
    const wanted=[...slugs].sort();
    if(wanted.join('|')!==have.join('|')){
      sel.innerHTML='<option value="">Toutes les sources</option>'+wanted.map(s=>`<option value="${esc(s)}" translate="no">${esc(opsSourceName(s))}</option>`).join('');
      sel.value=jobsFilter.source;
    }
    sel.disabled=jobsFilter.kind==='automation';
  }
  const count=$('#jobs-filter-count');if(count)count.textContent=`${js.length} tâche(s) affichée(s)`;
}
function jobsListHtml(js){
  const out=[];let i=0;
  while(i<js.length){
    const j=js[i];
    if(String(j.source_slug)==='link-health'&&j.status==='success'){
      let k=i;while(k<js.length&&String(js[k].source_slug)==='link-health'&&js[k].status==='success')k++;
      if(k-i>=2){
        const group=js.slice(i,k),key=String(group[group.length-1].id);
        const open=jobsOpenGroups.has(key)||group.some(x=>Number(x.id)===Number(selectedJobId));
        out.push(`<details class="job-group" data-group-key="${esc(key)}"${open?' open':''}><summary>Santé des liens · ${group.length} contrôles réussis · depuis ${esc(formatDate(group[group.length-1].started_at))}</summary>${group.map(jobCardHtml).join('')}</details>`);
        i=k;continue;
      }
    }
    out.push(jobCardHtml(j));i++;
  }
  return out.join('');
}
function setJobsKind(kind){
  if(!['scans','automation','failures','all'].includes(kind))return;
  jobsFilter.kind=kind;
  $$('#jobs-filters [data-jobs-kind]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.jobsKind===kind)));
}

// A job opened from a launch or a link must be in the list: the filter is widened only as far
// as needed (a source filter on another source dropped, « Échecs » or « Automatisation » left
// for the kind that holds this job). Returns true when the filter changed.
function jobsFilterAdmit(slug,status){
  slug=String(slug||'');if(!slug)return false;
  const failed=['failed','interrupted'].includes(String(status||''));
  let {kind,source}=jobsFilter;
  if(opsAutomationSlug(slug)){
    if(kind==='scans'||(kind==='failures'&&!failed))kind='automation';
    if(kind!=='automation')source='';
  }else{
    if(kind==='automation'||(kind==='failures'&&!failed))kind='scans';
    if(source&&source!==slug)source='';
  }
  if(kind===jobsFilter.kind&&source===jobsFilter.source)return false;
  jobsFilter.source=source;setJobsKind(kind);
  const sel=$('#jobs-source-filter');if(sel){sel.value=source;sel.disabled=kind==='automation'}
  jobsRenderSignature='';
  return true;
}

// ---- Link-health automation card ------------------------------------------------------------
function renderLinkHealthCard(h){
  linkHealthLast=h;
  const state=$('#link-health-state'),details=$('#link-health-details'),toggle=$('#link-health-toggle');
  if(!state)return;
  const tone=h.running?'running':h.lastError?'error':h.enabled?'ok':'warning';
  state.className='status-pill '+tone;
  state.textContent=h.running?'En cours':h.lastError?`Erreur : ${h.lastError}`:h.enabled?'Active':'En pause';
  const n=v=>Number(v||0).toLocaleString('fr-FR');
  const sched=h.schedule||null,reports=h.linkReports||{};
  const rows=[
    // COPY-10: links finished by the person in GameDeck or ROMDeck (a CAPTCHA they answer there) are not failures.
    ['Liens suivis',`${n(h.working)} fonctionnent · ${n(h.blocked)} en échec · ${n(h.retainedForClientResolution)} à finir dans GameDeck/ROMDeck (l’utilisateur y répond au CAPTCHA)`],
    ['Exports',h.exportsCurrent?'À jour':(h.enabled?'Pas à jour : reconstruction et publication dans 5 min au plus':'Pas à jour : automatisation en pause')],
  ];
  if(sched&&h.enabled)rows.push(['Prochain contrôle des liens',sched.nextRecheckInSeconds==null?'Au prochain passage':`Dans ${fmtUptime(sched.nextRecheckInSeconds)}`]);
  if(sched?.publishing)rows.push(['Publication automatique','En cours']);
  rows.push(['Liens signalés en attente',n(reports.pending)]);
  let wanted='';
  if(Array.isArray(reports.sourceRefreshWanted)&&reports.sourceRefreshWanted.length){
    wanted=`<div class="overview-detail-row"><span>Sources à actualiser à la main</span><span class="actions compact">${reports.sourceRefreshWanted.map(x=>`<button type="button" class="secondary" data-open-source="${esc(x.source)}" translate="no">${esc(x.source)} · ${Number(x.replacedLinks||0)}</button>`).join('')}</span></div>`;
  }
  if(details)details.innerHTML=rows.map(([a,b])=>`<div class="overview-detail-row"><span>${esc(a)}</span><strong>${esc(b)}</strong></div>`).join('')+wanted;
  if(toggle){toggle.disabled=false;toggle.textContent=h.enabled?'Mettre en pause':'Reprendre'}
}
async function loadLinkHealthCard(){
  const state=$('#link-health-state');if(!state)return;
  try{renderLinkHealthCard(await api('/api/link-health/status'))}
  catch(e){state.className='status-pill error';state.textContent='Indisponible';const st=$('#link-health-status');if(st)st.textContent='❌ '+e.message}
}
function askLinkHealthToggle(){
  const box=$('#link-health-confirm');if(!box||!linkHealthLast)return;
  const pause=!!linkHealthLast.enabled;
  box.innerHTML=`<p>${pause?'La pause arrête aussi la reconstruction et la publication automatiques. Les clients gardent les catalogues déjà publiés.':'Reprendre les contrôles des liens et la publication automatique des catalogues.'}</p><div class="actions compact"><button type="button" class="${pause?'danger':'good'}" data-confirm="go">${pause?'Mettre en pause':'Reprendre'}</button><button type="button" class="secondary" data-confirm="cancel">Annuler</button></div>`;
  box.hidden=false;box.querySelector('[data-confirm="go"]').focus();
  box.onclick=async e=>{
    const b=e.target.closest('[data-confirm]');if(!b)return;
    box.hidden=true;box.innerHTML='';
    if(b.dataset.confirm==='cancel'){$('#link-health-toggle')?.focus();return}
    const st=$('#link-health-status');
    try{
      renderLinkHealthCard(await api('/api/link-health/automation',{method:'POST',body:JSON.stringify({enabled:!pause})}));
      if(st)st.textContent=pause?'✅ Automatisation des liens mise en pause.':'✅ Automatisation des liens reprise.';
    }catch(err){if(st)st.textContent='❌ '+err.message}
  };
}

// ---- Publication started elsewhere (automation, another browser) -------------------------------
async function followActivePublication(){
  try{
    const r=await api('/api/publish/active');
    const id=r?.active&&r.job?.job_id;
    if(!id||pollPublishJob.current===id||publishFollowing===id)return;
    publishFollowing=id;
    // Progress goes to its own status line: #pub-result keeps the answer of the other actions of
    // the page (Tester, cache média…) while a long automatic publication runs. Only the final
    // result of the followed publication is written there.
    const out=$('#pub-result'),line=$('#pub-follow');
    while($('#publisher')?.classList.contains('active')&&!document.hidden&&pollPublishJob.current!==id){
      const job=await api(`/api/publish/status/${encodeURIComponent(id)}`);
      const logs=(job.logs||[]).slice(-8);
      if(job.status==='done'||job.status==='error'){
        if(out)out.textContent=(logs.length?logs.join('\n')+'\n\n':'')+(job.status==='done'?renderPublishResult(job.result||{}):`❌ Publication en arrière-plan échouée : ${job.error||'erreur inconnue'}`);
        break;
      }
      if(line){
        const last=logs.length?String(logs[logs.length-1]):'';
        line.innerHTML=`<span>${esc(job.rebuild?'⏳ Publication en cours avec reconstruction, lancée hors de cette page':'⏳ Publication en cours, lancée hors de cette page')}</span> · <span>tâche</span> <span translate="no">${esc(id)}</span>${last?`<br><span class="muted" translate="no">${esc(last)}</span>`:''}`;
        line.hidden=false;
      }
      await new Promise(resolve=>setTimeout(resolve,5000));
    }
  }catch{/* the page keeps working without it */}
  finally{publishFollowing=null;const line=$('#pub-follow');if(line){line.hidden=true;line.textContent=''}}
}

// ---- Navigation helpers for console_202.js (no request) ----------------------------------------
window.gshPageSub=id=>{
  if(id!=='gamedeck')return '';
  const name=document.querySelector('.gd-navigation [aria-pressed="true"]')?.id?.replace('gd-nav-','');
  return name&&name!=='overview'?name:'';
};
window.gshPluginList=()=>pluginCache;

// ---- Wiring ------------------------------------------------------------------------------
document.addEventListener('click',e=>{
  // Runs before the [data-go-tab] handler of app.js, so the Jobs page opens on the right filter.
  const f=e.target.closest('[data-jobs-filter]');if(f){setJobsKind(f.dataset.jobsFilter);jobsRenderSignature=''}
},true);
document.addEventListener('click',e=>{
  const job=e.target.closest('[data-open-job]');
  if(job){e.preventDefault();opsOpenJob(job.dataset.openJob,job.dataset.jobSource,job.dataset.jobStatus);return}
  const src=e.target.closest('[data-open-source]');
  if(src){
    const input=$('#sources-filter');if(input)input.value=src.dataset.openSource;
    const only=$('#sources-only-enabled');if(only)only.checked=false;
    $$('nav button[data-tab]').find(b=>b.dataset.tab==='sources')?.click();
    window.applySourcesFilters?.();
    return;
  }
  const kind=e.target.closest('#jobs-filters [data-jobs-kind]');
  if(kind){setJobsKind(kind.dataset.jobsKind);loadJobs({force:true}).finally(()=>scheduleJobsListPoll())}
});
document.addEventListener('change',e=>{
  if(e.target?.id==='jobs-source-filter'){jobsFilter.source=e.target.value||'';loadJobs({force:true}).finally(()=>scheduleJobsListPoll())}
});
document.addEventListener('toggle',e=>{
  const g=e.target;if(!g?.matches?.('details.job-group'))return;
  if(g.open)jobsOpenGroups.add(g.dataset.groupKey);else jobsOpenGroups.delete(g.dataset.groupKey);
},true);
document.addEventListener('click',e=>{
  const b=e.target.closest('#primary-navigation button[data-tab]');
  if(b&&b.dataset.tab!=='overview'&&!opsLast)refreshHeaderStatus();
});
document.addEventListener('visibilitychange',()=>{if(document.hidden){clearTimeout(opsHeaderTimer);opsHeaderTimer=null}else refreshHeaderStatus()});
// After console_202.js restored a deep link: a page other than the Overview reads the state now.
document.addEventListener('DOMContentLoaded',()=>{
  if(!overviewTabActive())refreshHeaderStatus();else scheduleHeaderStatusPoll();
  // Result panels are <pre> (never translated: they receive server lines). Their first text is
  // written by the console, so it is shown in English once, before any result arrives.
  if(window.gshLang==='en'&&typeof window.gshT==='function'){
    for(const id of ['job-log','maintenance-result','backup-result','state-backup-result','pub-result','update-result','catalog-audit-result']){
      const el=document.getElementById(id);if(el&&el.childNodes.length===1&&el.firstChild.nodeType===3)el.textContent=window.gshT(el.textContent);
    }
  }
});
