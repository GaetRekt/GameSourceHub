/* Read-only catalogue explorer. Requests and DOM size are bounded. */
(() => {
  'use strict';
  const byId=id=>document.getElementById(id);
  const grid=byId('discover-grid'), status=byId('discover-status');
  if(!grid)return;
  let offset=0, next=null, loaded=false, timer=null, activeRequest=null, detailRequest=null;
  let facetsLoaded=false, sourcesLoaded=false, collectionsLoaded=false, adminLoaded=false, adminTimer=null, adminWasRunning=false, adminBaseline=null;
  const isRom=()=>byId('discover-domain')?.value==='rom';
  const endpoint=()=>isRom()?'/api/rom-discovery':'/api/discovery';
  let romFacetsLoaded=false,romRevision=null,enrichmentPlatforms=false;
  const active=()=>byId('discovery').classList.contains('active');
  const settingsActive=()=>!!byId('catalog-settings')?.classList.contains('active');
  const text=(tag,value,className='')=>{const el=document.createElement(tag);el.textContent=value;el.className=className;return el};
  // 0.1.445 (unslop polish, Damir Sokolovsky, CC BY 4.0): lists read by name, the page can be
  // turned from the top, and a filter folded away on a phone never hides an active value.
  const lang=()=>globalThis.gshLang==='en'?'en':'fr';
  const byName=(items,label)=>[...items].sort((a,b)=>String(label(a)).localeCompare(String(label(b)),lang(),{sensitivity:'base',numeric:true}));
  let languageNames=null;
  function languageName(code){
    try{languageNames=languageNames||new Intl.DisplayNames([lang()],{type:'language'});const name=languageNames.of(String(code));return name&&name!==code?name.charAt(0).toLocaleUpperCase(lang())+name.slice(1):String(code)}catch{return String(code)}
  }
  function fillFacet(id,items){
    const select=byId(id),selected=select.value,list=Array.isArray(items)?items:[];
    const label=id==='discover-language'?item=>languageName(item.id||item.label):item=>item.label;
    const option=item=>{const opt=text('option',`${label(item)} (${Number(item.count||0).toLocaleString('fr-FR')})`);opt.value=item.id;if(id==='discover-language')opt.translate=false;return opt};
    if(id==='discover-rom-genre'&&list.some(item=>Number(item.count)>=5)&&list.some(item=>Number(item.count)<5)){
      // Console genres are not normalised (typos included): the common ones first.
      const common=document.createElement('optgroup'),rare=document.createElement('optgroup');const t=globalThis.gshT||(x=>x);common.label=t('Genres les plus présents');rare.label=t('Autres genres');
      common.append(...byName(list.filter(item=>Number(item.count)>=5),label).map(option));rare.append(...byName(list.filter(item=>Number(item.count)<5),label).map(option));
      select.replaceChildren(select.options[0],common,rare);
    }else select.replaceChildren(select.options[0],...byName(list,label).map(option));
    select.value=selected;if(select.value!==selected)select.value='';
  }
  function setPager(firstPage,lastPage){
    for(const id of ['discover-prev','discover-prev-top'])byId(id).disabled=firstPage;
    for(const id of ['discover-next','discover-next-top'])byId(id).disabled=lastPage;
  }
  function changed(control){
    if(control.type==='checkbox')return control.checked!==control.defaultChecked;
    if(control.tagName==='SELECT'){const first=[...control.options].find(o=>o.defaultSelected)||control.options[0];return control.value!==(first?first.value:'')}
    return control.value!==control.defaultValue;
  }
  function syncMoreFilters(open){
    const form=byId('discover-filters'),toggle=byId('discover-more-filters');
    const active=[...form.querySelectorAll('.discover-secondary:not([hidden])')].filter(label=>{const control=label.querySelector('input,select');return control&&!control.disabled&&changed(control)}).length;
    if(open!==undefined)form.classList.toggle('show-more',open);
    if(active)form.classList.add('show-more');  // an active filter is never folded away
    const shown=form.classList.contains('show-more');
    toggle.setAttribute('aria-expanded',String(shown));toggle.disabled=!!active;
    toggle.textContent=active?`Filtres actifs (${active})`:shown?'Moins de filtres':'Plus de filtres';
  }
  async function read(path,controller=new AbortController()){
    const timeout=setTimeout(()=>controller.abort('timeout'),30000);
    try{
      const response=await fetch(path,{signal:controller.signal,headers:{Accept:'application/json'}});
      if(!response.ok){
        const messages={401:'Authentification requise.',429:'Serveur occupé. Réessaie dans quelques secondes.',503:'Index indisponible. Vérifie les exports et réessaie.'};
        const error=new Error(messages[response.status]||`Lecture impossible (HTTP ${response.status}).`);error.httpStatus=response.status;throw error;
      }
      return await response.json();
    }finally{clearTimeout(timeout)}
  }
  function card(game){
    const button=document.createElement('button');button.type='button';button.className='discover-card';
    const cover=text('span',String(game.displayTitle||game.title||'?').slice(0,1),'discover-cover');cover.setAttribute('aria-hidden','true');
    // 0.1.445: without art, the initial is smaller and the console says what the card is.
    if(game.domain==='rom'&&(game.platformLabel||game.platform))cover.append(text('span',game.platformLabel||game.platform,'discover-cover-platform'));
    // Use only the same-origin image service; never contact scraped remote URLs.
    if(typeof game.media_cover_path==='string'&&game.media_cover_path.startsWith('/api/media/assets/')){
      const img=document.createElement('img');img.alt='';img.loading='lazy';img.width=180;img.height=240;img.src=game.media_cover_path;
      img.addEventListener('error',()=>img.remove(),{once:true});cover.append(img);
    }
    const body=document.createElement('span');body.className='discover-card-body';
    body.append(Object.assign(text('strong',game.displayTitle||game.title||game.canonical_game_id),{translate:false}),text('small',game.domain==='rom'?(game.platformLabel||game.platform||'Système inconnu'):(game.genres||[]).join(' · ')||'Genre non renseigné'));
    if(game.domain==='rom'){
      // 0.1.445: the content type only when the list mixes types; regions and languages on one line.
      if(byId('discover-content-type')?.value==='all')body.append(text('small',game.content_label||'Jeu'));
      body.append(text('small',`${game.release_count||0} variante(s) · ${game.available_release_count||0} avec liens`));
      const where=(game.regions||[]).join(' · ')||'Région non précisée';
      body.append(text('small',game.languages?.length?where+' · '+game.languages.join(' · '):where));
    }else body.append(text('small',`${game.rating==null?'Non noté':game.rating+' / 100'} · ${game.release_count||0} version(s)`));
    // Every game is certified (owner's rule): said once in the status line, kept here for screen readers.
    if(game.providerCertified===true)body.append(text('small','Certifié GameSourceHub','discover-provider-certified visually-hidden'));
    if(game.availability?.state==='metadata_only')body.append(text('small','Fiche informative · aucune version','discover-unavailable'));
    if(game.ranking)body.append(text('small',`Position ${game.ranking.position} · classement IGDB`));
    button.append(cover,body);button.addEventListener('click',()=>showDetail(game.canonical_game_id||game.id));return button;
  }
  async function load(){
    clearTimeout(timer);
    if(!active())return;
    activeRequest?.abort();
    loaded=false;
    const controller=new AbortController();activeRequest=controller;
    const params=new URLSearchParams({q:byId('discover-query').value,genre:byId('discover-genre').value,sort:byId('discover-sort').value,limit:'24',offset:String(offset)});
    if(byId('discover-coop').checked)params.set('coop','true');
    // 0.1.445: the filters GameDeck uses (Linux category, one source), existing API parameters.
    if(byId('discover-files-platform').value)params.set('files_platform',byId('discover-files-platform').value);
    if(byId('discover-source').value)params.set('source',byId('discover-source').value);
    syncMoreFilters();
    grid.setAttribute('aria-busy','true');status.textContent='⏳ Chargement des jeux…';byId('discover-retry').hidden=true;
    setPager(true,true);
    try{
      const collection=byId('discover-collection').value;
      const path=isRom()?(byId('discover-content-type').value==='game'?'/api/rom-discovery/families?':'/api/rom-discovery/games?')+new URLSearchParams({catalog_revision:offset>0?(romRevision||''):'',content_type:byId('discover-content-type').value,q:byId('discover-query').value,platform:byId('discover-platform').value,source:byId('discover-rom-source').value,genre:byId('discover-rom-genre').value,region:byId('discover-region').value,language:byId('discover-language').value,sort:byId('discover-rom-sort').value,has_candidates:String(byId('discover-available-only').checked),limit:'24',offset:String(offset)}):collection?'/api/discovery/collections/'+encodeURIComponent(collection)+'?'+new URLSearchParams({limit:'24',offset:String(offset),available_only:String(byId('discover-available-only').checked)}):'/api/discovery/games?'+params;
      const data=await read(path,controller);
      if(controller!==activeRequest||!active())return;
      grid.replaceChildren(...data.items.map(card));
      if(!data.items.length)grid.append(text('p',data.availableOnly?'Aucune version référencée dans cette sélection. Désactive « Versions référencées uniquement » pour voir aussi les fiches informatives.':'Aucun jeu ne correspond à ces filtres. Essaie un autre titre ou réinitialise la recherche.','card'));
      const certified=data.items.length&&data.items.every(item=>item.providerCertified===true);
      status.textContent=`${Number(data.total).toLocaleString('fr-FR')} ${isRom()&&byId('discover-content-type').value!=='game'?'contenu(s) trouvé(s)':'jeu(x) trouvé(s)'}`+(data.provider?' · '+data.provider:'')+(data.updatedAt?' · '+new Date(data.updatedAt).toLocaleDateString('fr-FR'):'')+(data.stale?' · cache ancien':'')+(certified?' · tous certifiés GameSourceHub':'')+(data.sortUnavailable?' · tri par titre pendant la reconstruction du catalogue':'');
      if(isRom()){romRevision=data.catalogRevision;renderRomSummary(data)}
      if(data.available===false&&!isRom())status.textContent='Classement indisponible : configure IGDB et rafraîchis les sélections. Le catalogue local reste accessible.';
      next=data.nextOffset;loaded=true;
      setPager(offset===0,next==null);
      const n=value=>Number(value).toLocaleString('fr-FR');
      byId('discover-page').textContent=data.items.length?`${n(offset+1)}–${n(offset+data.items.length)} / ${n(data.total)}`:'0 résultat';
      if(isRom()&&!romFacetsLoaded){try{const facets=await read((byId('discover-content-type').value==='game'?'/api/rom-discovery/families/facets?content_type=':'/api/rom-discovery/facets?content_type=')+encodeURIComponent(byId('discover-content-type').value),controller);if(controller!==activeRequest)return;for(const [id,items] of [['discover-rom-source',facets.sources],['discover-rom-genre',facets.genres],['discover-platform',facets.items],['discover-region',facets.regions],['discover-language',facets.languages]])fillFacet(id,items);if(byId('discover-content-type').value==='game'&&!enrichmentPlatforms){fillFacet('rom-enrichment-platform',facets.items);enrichmentPlatforms=true}romFacetsLoaded=true}catch{/* Optional filters must not erase a successfully loaded page. */}}
      if(!isRom()&&!collectionsLoaded){
        try{
          const catalogue=await read('/api/discovery/collections',controller);
          if(controller!==activeRequest)return;
          const selectedCollection=byId('discover-collection').value;
          const t=globalThis.gshT||(x=>x);
          byId('discover-collection').replaceChildren(text('option','Tout le catalogue'),...catalogue.items.map(item=>{const opt=text('option',item.title+(item.available?'':' · '+t('indisponible')));opt.value=item.id;opt.translate=false;return opt}));
          byId('discover-collection').options[0].value='';
          byId('discover-collection').value=selectedCollection;
          collectionsLoaded=true;
        }catch{}
      }
      if(!isRom()&&!adminLoaded){adminLoaded=true;loadAdmin({fill:true})}
      if(!isRom()&&!facetsLoaded){
        try{
          const facets=await read('/api/discovery/facets?kind=genre&limit=100',controller);
          if(controller!==activeRequest)return;
          byId('discover-genre').append(...facets.items.map(item=>{const opt=text('option',item.value);opt.value=item.value;return opt}));
          facetsLoaded=true;
        }catch{/* Search remains usable if optional genre metadata is unavailable. */}
      }
      // The source list has its own flag: a request aborted by typing, thrown away by the guard
      // or failed is asked again on the next load instead of leaving the list empty.
      if(!isRom()&&!sourcesLoaded){
        try{
          const sources=await read('/api/discovery/facets?kind=source&limit=100',controller);
          if(controller!==activeRequest)return;
          const selectedSource=byId('discover-source').value;
          byId('discover-source').replaceChildren(byId('discover-source').options[0],...byName(sources.items||[],item=>item.value).map(item=>{const opt=text('option',`${item.value} (${Number(item.count||0).toLocaleString('fr-FR')})`);opt.value=item.value;opt.translate=false;return opt}));
          byId('discover-source').value=selectedSource;
          sourcesLoaded=true;
        }catch{/* Search remains usable if the optional source list is unavailable. */}
      }
    }catch(error){
      if(controller!==activeRequest||!active())return;
      if(controller.signal.aborted&&controller.signal.reason!=='timeout')return;
      grid.replaceChildren();byId('discover-page').textContent='';loaded=false;if(isRom()&&error.httpStatus===409){offset=0;romRevision=null}
      status.textContent=controller.signal.reason==='timeout'?'Le serveur met trop de temps à répondre. Réessaie.':error.message;
      byId('discover-retry').hidden=false;
    }finally{if(controller===activeRequest)grid.setAttribute('aria-busy','false')}
  }
  const dialog=byId('discover-detail'), detail=byId('discover-detail-content');
  // 0.1.419: the detail reads like the back of a game box: the game's art at the top, its facts
  // as a spec sheet, then the versions as a ledger (version, size and date aligned). Same
  // functions as before: identity check, console/source choice of a family, versions, more
  // versions and the files of a console version. Only same-origin images are shown.
  const FILES={windows:'Windows',linux:'Linux',macos:'macOS'};
  const identityStatus={matched:'Reconnu',ambiguous:'Titre ambigu',unmatched:'Aucun titre exact',pending:'En attente',unsupported:'Plateforme non couverte'};
  function media(path,alt,className){
    if(typeof path!=='string'||!path.startsWith('/api/media/assets/'))return null;
    const img=document.createElement('img');img.src=path;img.alt=alt;img.loading='lazy';img.decoding='async';if(className)img.className=className;
    img.addEventListener('error',()=>{const box=img.parentElement;img.remove();box?.classList.add('is-empty')},{once:true});return img;
  }
  const assetPath=entry=>entry&&typeof entry.key==='string'&&/^[a-f0-9]{64}$/.test(entry.key)?'/api/media/assets/'+entry.key:null;
  function dateLabel(value){const date=new Date(value);return Number.isNaN(date.getTime())?String(value):date.toLocaleDateString('fr-FR',{day:'numeric',month:'long',year:'numeric'})}
  const list=value=>(Array.isArray(value)?value:[]).filter(item=>typeof item==='string'&&item.trim());
  function section(title,className){const box=document.createElement('section');box.className='dd-section '+(className||'');if(title)box.append(text('h3',title,'dd-section-title'));return box}
  function facts(rows){
    const dl=document.createElement('dl');dl.className='dd-facts';
    for(const [label,value] of rows){
      const shown=Array.isArray(value)?list(value).join(' · '):value;
      if(shown==null||shown==='')continue;
      const row=document.createElement('div');row.append(text('dt',label),text('dd',String(shown)));dl.append(row);
    }
    return dl.childElementCount?dl:null;
  }
  function hero({title,subtitle,cover,background,tags}){
    const head=document.createElement('header');head.className='dd-hero';
    const art=media(background,'','dd-hero-art');if(art){art.setAttribute('aria-hidden','true');head.append(art);head.classList.add('has-art')}
    const box=document.createElement('div');box.className='dd-cover';
    const image=media(cover,'Jaquette de '+title);
    if(image)box.append(image);else box.classList.add('is-empty');
    const letter=text('span',String(title||'?').slice(0,1),'dd-cover-letter');letter.setAttribute('aria-hidden','true');box.append(letter);
    const body=document.createElement('div');body.className='dd-hero-body';
    body.append(Object.assign(text('h2',title,'dd-title'),{translate:false,id:'dd-title'}));
    if(subtitle)body.append(Object.assign(text('p',subtitle,'dd-subtitle'),{translate:false}));
    if(tags?.length)body.append(text('p',tags.join(' · '),'dd-tags'));
    head.append(box,body);return head;
  }
  function about(description){
    const box=section('Présentation','dd-about');
    const body=text('p',description,'dd-description');box.append(body);
    if(description.length>520){
      body.classList.add('is-clamped');
      const more=text('button','Lire la suite','dd-link');more.type='button';
      more.addEventListener('click',()=>{const open=body.classList.toggle('is-clamped');more.textContent=open?'Lire la suite':'Réduire'});
      box.append(more);
    }
    return box;
  }
  function shots(paths,title){
    const usable=paths.filter(path=>typeof path==='string'&&path.startsWith('/api/media/assets/')).slice(0,8);
    if(!usable.length)return null;
    const box=section('Captures','dd-shots');const strip=document.createElement('div');strip.className='dd-shot-strip';
    for(const path of usable){const frame=document.createElement('a');frame.href=path;frame.target='_blank';frame.rel='noopener';frame.className='dd-shot';const img=media(path,'Capture de '+title);if(img){frame.append(img);strip.append(frame)}}
    box.append(strip);return box;
  }
  function versionRow(version,game,controller){
    const row=document.createElement('article');row.className='dd-version';
    const main=document.createElement('div');main.className='dd-version-main';
    main.append(Object.assign(text('strong',version.title||version.displayTitle||version.version||'Version non précisée'),{translate:false}));
    const origin=[version.platformLabel,version.source||(version.origins||[]).join(', ')].filter(Boolean).join(' · ');
    if(origin)main.append(Object.assign(text('span',origin,'dd-version-source'),{translate:false}));
    const notes=[];
    if(version.revision)notes.push('Révision '+version.revision);
    if(version.regions?.length)notes.push(version.regions.join(', '));
    if(version.languages?.length)notes.push(version.languages.length>4?version.languages.length+' langues':version.languages.join(', '));
    if(version.disc)notes.push('Disque '+version.disc.number+(version.disc.total?' / '+version.disc.total:''));
    if(version.requires_base_game)notes.push('nécessite le jeu de base');
    if(version.content_kind&&version.content_kind!=='full')notes.push(version.content_kind==='update'?'mise à jour':version.content_kind==='dlc'?'DLC':version.content_kind);
    if(version.hypervisor_required)notes.push('hyperviseur requis');
    if(version.year_label)notes.push('année indiquée par la source : '+version.year_label);
    if(version.flags?.length)notes.push('marqueurs : '+version.flags.join(', '));
    // 0.1.445: what GameDeck reads to order and label versions. Declared by the sources,
    // never verified by a download (payloadVerified / functionalVerified stay false).
    const fresh=version.freshness;
    if(fresh?.isNewestKnown===true)notes.push('plus récente connue');
    else if(fresh?.isNewestKnown===false){const newer=Math.max(Number(fresh.newerSourceDateCount)||0,Number(fresh.higherVersionCount)||0);if(newer)notes.push(newer+' version(s) plus récente(s) référencée(s)')}
    if(version.onlinePlay?.releaseDeclared===true)notes.push('jeu en ligne déclaré'+(version.onlinePlay.networkFix==='online_fix'?' · Online-Fix':version.onlinePlay.networkFix==='lan_fix'?' · correctif LAN':''));
    if(version.steamBuild?.behindLatest===true)notes.push('build Steam en retard');
    // COPY-10: a link GameDeck or ROMDeck finishes with the person (a CAPTCHA answered there) is not a failure.
    const automation={automatic:'téléchargement automatique',server_resolution:'lien résolu par GameSourceHub',unknown:'téléchargement non testé',interactive_likely:'étape humaine dans GameDeck/ROMDeck (CAPTCHA possible)'}[version.downloadAutomation?.level];
    if(automation)notes.push(automation);
    if(notes.length)main.append(text('span',notes.join(' · '),'dd-version-notes'));
    const figures=document.createElement('div');figures.className='dd-version-figures';
    const version_label=version.version&&version.version!==version.title?version.version:'';
    figures.append(Object.assign(text('span',version_label||'—','dd-figure dd-figure-version'),{translate:false,title:version_label||''}));
    // A selective repack gives its smallest download: « ≥ ». A size is otherwise declared by the source.
    const minimum=version.sizeMeaning==='minimum_selective_repack_size';
    const size=text('span',version.size_bytes?(minimum?'≥ ':'')+formatBytes(version.size_bytes):'Taille inconnue','dd-figure');
    if(version.size_bytes)size.title=minimum?'Taille minimale : repack à composants facultatifs':'Taille déclarée par la source, non vérifiée';
    figures.append(size);
    if(game.domain==='rom')figures.append(text('span',`${version.artifact_count||0} fichier(s)`,'dd-figure'));
    else figures.append(text('span',version.date?dateLabel(version.date):(version.uri_count?`${version.uri_count} lien(s)`:'—'),'dd-figure'));
    row.append(main,figures);
    if(game.domain==='rom'){
      if(version.gameInstallSupported===false)row.append(text('p','Contenu hors jeu : consultation des métadonnées uniquement.','dd-version-state'));
      if(version.availability?.state==='unavailable')row.append(text('p','Aucun lien exploitable référencé.','dd-version-state discover-unavailable'));
      else if(version.downloadsPath){
        const button=text('button','Consulter les fichiers','secondary dd-files-button');button.type='button';const files=document.createElement('div');files.className='dd-files';row.append(button,files);
        button.onclick=async()=>{button.disabled=true;try{const plan=await read(version.downloadsPath,controller);if(controller!==detailRequest||!dialog.open)return;files.replaceChildren(...(plan.artifacts||[]).map(artifact=>{const line=document.createElement('p');line.append(Object.assign(text('strong',artifact.filename||'Fichier source'),{translate:false}),text('small',' · '+(artifact.size_bytes?formatBytes(artifact.size_bytes):'Taille inconnue')+' · '+(artifact.direct?'Lien direct déclaré':'Résolution requise')));return line}));button.textContent='Fichiers affichés'}catch(error){files.replaceChildren(text('p',error.message));button.disabled=false}};
      }
    }
    return row;
  }
  async function showDetail(id,choice={}){
    const family=String(id).startsWith('rom-family:');
    // A console game opened from Identités is read as a console game, whatever Parcourir shows.
    const romMode=choice.rom??isRom();
    detailRequest?.abort();const controller=new AbortController();detailRequest=controller;
    detail.replaceChildren(text('p','⏳ Chargement de la fiche…','dd-loading'));
    if(!dialog.open)dialog.showModal();
    try{
      const data=await read((family?'/api/rom-discovery/families/':(romMode?'/api/rom-discovery':'/api/discovery')+'/games/')+encodeURIComponent(id)+(romMode?'?'+new URLSearchParams(family?{catalog_revision:romRevision||'',platform:choice.platform??byId('discover-platform').value,source:choice.source??byId('discover-rom-source').value,region:byId('discover-region').value,language:byId('discover-language').value}:{catalog_revision:romRevision||'',content_type:byId('discover-content-type').value,source:byId('discover-rom-source').value}):''),controller);
      if(controller!==detailRequest||!dialog.open)return;
      const game=data.card||data.game||data, metadata=data.metadata||game;
      const title=game.displayTitle||game.title||game.display_title||id;
      const rom=game.domain==='rom';
      let gallery=list(metadata.screenshots);
      let background=game.media_background_path||null;
      if(!rom&&typeof game.media_game_path==='string'&&game.media_game_path.startsWith('/api/media/games/')){
        try{const assets=await read(game.media_game_path,controller);if(controller!==detailRequest||!dialog.open)return;
          gallery=(assets.screenshots||[]).map(assetPath).filter(Boolean);
          background=background||assetPath(assets.background)||assetPath((assets.artworks||[])[0]);
        }catch{/* the detail stays readable without images */}
      }
      if(rom&&!background&&gallery.length)background=gallery[0];
      const year=(game.launch_date||game.launchDate||metadata.release_date||game.release_date||'').slice(0,4);
      const makers=rom?[metadata.developer,metadata.publisher].filter(Boolean):[...new Set([...list(metadata.developers),...list(metadata.publishers)])];
      const subtitle=rom?[game.platformLabel||(game.platforms||[]).map(p=>p.label).join(' · '),year,makers[0]].filter(Boolean).join(' · '):[year,makers.slice(0,2).join(', ')].filter(Boolean).join(' · ');
      const tags=list(rom?metadata.genres||game.genres:game.genres).slice(0,6);
      const parts=[hero({title,subtitle,cover:game.media_cover_path,background,tags})];
      if(family){
        const choices=document.createElement('div');choices.className='dd-edition family-edition-choices';
        const consoleSelect=document.createElement('select'),sourceSelect=document.createElement('select');consoleSelect.id='family-console';sourceSelect.id='family-source';
        for(const [select,label,empty,options,value] of [[consoleSelect,'Console','Toutes les consoles',game.platforms||[],data.filters?.platform||''],[sourceSelect,'Source','Toutes les sources',game.sourceOptions||[],data.filters?.source||'']]){
          const none=text('option',empty);none.value='';select.append(none);for(const option of options){const node=text('option',option.label);node.value=option.id;select.append(node)}select.value=value;
          const field=document.createElement('label');field.append(text('span',label),select);choices.append(field);
        }
        const apply=text('button','Afficher ces versions');apply.type='button';apply.id='family-apply';apply.onclick=()=>showDetail(id,{platform:consoleSelect.value,source:sourceSelect.value});choices.append(apply);
        const edition=section('Édition','dd-edition-section');edition.append(choices,text('p','Une fiche commune, des éditions distinctes : choisis la console et la source avant les fichiers.','dd-hint'));parts.push(edition);
      }
      const sheet=section('Fiche','dd-sheet');
      if(rom){
        const launch=game.launchDate||game.latestLaunchDate;
        sheet.append(...[facts([
          ['Console',game.platformLabel||(game.platforms||[]).map(p=>p.label)],
          ['Sortie sur cette console',launch?dateLabel(launch):metadata.release_date?dateLabel(metadata.release_date)+' · date indiquée par la source':''],
          ['Développement',metadata.developer],['Éditeur',metadata.publisher],
          ['Genres',metadata.genres||game.genres],
          ['Joueurs locaux',game.max_local_players?'jusqu’à '+game.max_local_players:''],
          ['Régions',game.regions],['Langues',game.languages],
          ['Contenu',(game.content_label||'Jeu')+' · classification indicative, fichier non inspecté'],
          ['Variantes',`${game.release_count||0} variante(s) · ${game.source_count||0} source(s)`],
          ['Métadonnées',metadata.metadata_source==='igdb'?'IGDB':'Source, non enrichie'],
          ['Identité',identityStatus[game.identity_status]||game.identity_status||'En attente'],
        ])].filter(Boolean));
        if(game.qualityIssues?.includes('cover_platform_conflict'))sheet.append(text('p','Illustration source écartée pour conflit de console ; une jaquette de l’identité confirmée est utilisée lorsqu’elle est disponible.','dd-hint discover-unavailable'));
        if(!game.gameInstallSupported)sheet.append(text('p','Ce contenu est séparé des jeux. Aucune installation de jeu ou configuration d’émulateur n’est proposée.','dd-hint'));
        if(!game.media_cover_path)sheet.append(text('p','Jaquette indisponible · '+(game.artwork_reason||'non fournie'),'dd-hint'));
      }else{
        const launch=game.launch_date;
        const platforms=game.executionContext?.gamePlatforms?.values||list(metadata.platforms).filter(p=>!(p in FILES));
        sheet.append(...[facts([
          ['Sortie',launch?dateLabel(launch):game.release_date?dateLabel(game.release_date)+' · date déclarée par une source':''],
          ['Développement',metadata.developers],['Éditeur',metadata.publishers],
          ['Note IGDB',game.rating?`${Math.round(game.rating)} / 100`+(game.rating_count?` · ${game.rating_count} votes`:''):''],
          ['Plateformes du jeu',platforms],
          ['Copies pour',(game.files_platforms||[]).map(p=>FILES[p]||p)],
          ['Modes',metadata.game_modes||game.game_modes],['Thèmes',metadata.themes||game.themes],
          ['Perspective',metadata.player_perspectives],['Série',metadata.franchises],
          ['Sources',game.sources],
        ])].filter(Boolean));
      }
      parts.push(sheet);
      const description=metadata.description||metadata.summary||'';
      if(description)parts.push(about(description));
      else{const box=section('','dd-about');box.append(text('p',rom?'La source ne fournit pas de description du jeu. Les variantes et informations techniques sont détaillées ci-dessous.':'Description non renseignée.','dd-hint'));parts.push(box)}
      const gallerySection=shots(gallery,title);if(gallerySection)parts.push(gallerySection);
      const videos=(metadata.videos||[]).filter(v=>v&&/^[A-Za-z0-9_-]{11}$/.test(v.video_id||'')).slice(0,4);
      if(videos.length){const box=section('Vidéos','dd-videos');for(const video of videos){const link=text('a',(video.name||'Vidéo')+' ↗');link.href='https://www.youtube.com/watch?v='+video.video_id;link.target='_blank';link.rel='noopener noreferrer';box.append(link)}parts.push(box)}
      detail.replaceChildren(...parts);
      if(data.releasesPath||data.releases){
        let versions=data.releases&&Array.isArray(data.releases.items)?data.releases:Array.isArray(data.releases)&&!data.releasesPath?{items:data.releases,total:data.releases.length,nextOffset:null}:await read(data.releasesPath+(data.releasesPath.includes('?')?'&':'?')+'limit=24',controller);
        if(controller!==detailRequest||!dialog.open)return;
        const box=section(`${versions.total} version(s) référencée(s)`,'dd-versions');
        const head=document.createElement('div');head.className='dd-version-head';head.setAttribute('aria-hidden','true');
        head.append(text('span','Version et source'),text('span',rom?'Version · taille · fichiers':'Version · taille · date'));
        const rows=document.createElement('div');rows.className='dd-version-list discover-version-list';box.append(head,rows);detail.append(box);
        const addVersions=page=>{for(const version of page.items)rows.append(versionRow(version,game,controller))};
        addVersions(versions);
        if(versions.nextOffset!=null){const more=text('button','Charger d’autres versions','secondary dd-more');more.type='button';box.append(more);more.onclick=async()=>{more.disabled=true;try{const path=(data.releasesPath||game.releasesPath)+((data.releasesPath||game.releasesPath).includes('?')?'&':'?')+'limit=24&offset='+versions.nextOffset;const page=await read(path,controller);if(controller!==detailRequest||!dialog.open)return;addVersions(page);versions=page;more.hidden=page.nextOffset==null}catch(error){more.textContent=error.message}finally{more.disabled=false}}}
      }
      const foot=document.createElement('footer');foot.className='dd-foot';
      if(game.providerCertified===true)foot.append(text('p','Certifié GameSourceHub · fournisseur légitime','dd-certified discover-provider-certified'));
      if(game.availability?.state==='metadata_only')foot.append(text('p','Fiche informative : aucun lien exploitable référencé.','discover-unavailable'));
      const identity=document.createElement('div');identity.className='dd-identity';
      identity.append(Object.assign(text('code',id),{translate:false}));
      if(!rom){
        const fix=text('button','Vérifier ou corriger l’identité','secondary');fix.type='button';
        fix.addEventListener('click',()=>{const name=game.displayTitle||game.title||'';dialog.close();document.querySelector('nav button[data-tab="identities"]')?.click();const search=byId('gsh-ca-search');if(search){search.value=name;search.dispatchEvent(new Event('input',{bubbles:true}))}});
        identity.append(fix);
      }
      foot.append(identity);detail.append(foot);
    }catch(error){if(controller===detailRequest&&dialog.open)detail.replaceChildren(text('p',controller.signal.reason==='timeout'?'Délai dépassé. Ferme la fiche et réessaie.':error.message,'dd-loading'))}
  }
  byId('discover-close').addEventListener('click',()=>dialog.close());
  dialog.addEventListener('close',()=>detailRequest?.abort());
  dialog.addEventListener('click',e=>{if(e.target===dialog)dialog.close()});
  function resetPage(){offset=0;romRevision=null;load()}
  function formatBytes(value){const units=['o','Kio','Mio','Gio'];let n=value,index=0;while(n>=1024&&index<units.length-1){n/=1024;index++}return n.toLocaleString('fr-FR',{maximumFractionDigits:1})+' '+units[index]}
  function renderRomSummary(data){const root=byId('discover-rom-summary');root.replaceChildren();const metrics=document.createElement('div');metrics.className='discover-rom-metrics';for(const [number,label] of [[data.familyCount??data.gameCount,'fiches regroupées'],[data.gameCount,'éditions par console'],[data.releaseCount,'variantes'],[data.platformCount,'systèmes'],[data.referencedGameCount,'jeux avec liens'],[data.coverCount,'jeux avec jaquette']]){const box=document.createElement('div');box.append(text('strong',Number(number||0).toLocaleString('fr-FR')),text('span',label));metrics.append(box)}root.append(metrics);
    // 0.1.445: one quiet line under the figures (each sentence stays its own text for the translation).
    const notes=document.createElement('p');notes.className='muted discover-rom-notes';
    const types=data.quality?.contentTypeCounts;if(types)notes.append(text('span',`${types.bios||0} BIOS · ${types.firmware||0} firmwares / logiciels système · ${types.utility||0} utilitaires · ${types.demo||0} démos, séparés des jeux.`));
    if(data.quality?.excludedCategories||data.quality?.genericCovers)notes.append(' ',text('span',`${data.quality.excludedCategories||0} pages de catégories écartées · ${data.quality.genericCovers||0} images génériques ignorées.`));
    if(notes.childNodes.length)notes.append(' ');
    notes.append(text('span','Les liens sont référencés par les sources et ne sont pas vérifiés par un téléchargement. Les tailles et langues absentes restent inconnues.'));root.append(notes);
    // The partial-coverage warning sits next to the result count.
    const coverage=byId('discover-coverage');coverage.textContent=data.quality?.legacyPaginationRows?'Couverture partielle : les résultats du collecteur précédent ne suffisent pas à attester un scan complet. Le prochain Full corrigé parcourra les vraies pages de résultats.':'';coverage.hidden=!coverage.textContent}
  function syncCollection(){
    const rom=isRom();byId('discover-platform-label').hidden=!rom;
    byId('discover-hint').textContent=rom?'Les jeux reconnus partagent une fiche ; choisis ensuite console et source. Les variantes gardent région, langue, révision et fichiers propres. Un lien référencé ne garantit pas sa disponibilité ; aucun téléchargement ni émulateur n’est lancé.':'Les collections IGDB indiquent leur source et leur fraîcheur. Le Top 50 local pondère les notes par leur nombre de votes. Les jeux sans version restent des fiches informatives ; aucun scan ni import n’est lancé.';
    byId('discover-rom-links').hidden=!rom;syncBiosLink();
    byId('discover-rom-summary').hidden=!rom;
    if(!rom)byId('discover-coverage').hidden=true;
    byId('discover-files-label').hidden=rom;byId('discover-source-label').hidden=rom;
    ['discover-rom-source-label','discover-rom-genre-label','discover-region-label','discover-language-label','discover-rom-sort-label','discover-content-type-label'].forEach(id=>byId(id).hidden=!rom);
    ['discover-collection','discover-genre','discover-sort','discover-coop'].forEach(id=>{byId(id).closest('label').hidden=rom});
    if(rom){byId('discover-query').disabled=false;byId('discover-available-only').disabled=false;byId('discover-available-only-label').hidden=false;syncMoreFilters();return}
    const selected=!!byId('discover-collection').value;
    ['discover-query','discover-genre','discover-sort','discover-coop','discover-files-platform','discover-source'].forEach(id=>byId(id).disabled=selected);
    // 0.1.445: on PC the box only applies to an IGDB collection; elsewhere it is hidden, not shown checked and inert.
    const igdb=byId('discover-collection').value.startsWith('igdb_');
    byId('discover-available-only').disabled=!igdb;byId('discover-available-only-label').hidden=!igdb;
    syncMoreFilters();
  }
  async function loadAdmin({fill=false}={}){
    clearTimeout(adminTimer);
    const out=byId('discover-provider-status');
    try{
      const data=await api('/api/discovery-admin/settings');
      if(fill){byId('discover-provider-enabled').checked=data.settings.enabled;byId('discover-refresh-hours').value=data.settings.refreshHours;adminBaseline=JSON.stringify(data.settings);window.gshUX?.afterDiscoverSettingsLoaded?.()}
      const state=data.status;
      out.textContent=!state.configured?'Configure IGDB ci-dessus pour obtenir les classements.':state.running?'Rafraîchissement IGDB en cours…':state.lastError?'Dernier rafraîchissement impossible : '+state.lastError:state.updatedAt?'Cache mis à jour : '+new Date(state.updatedAt).toLocaleString('fr-FR'):'Aucun classement en cache. Lance un rafraîchissement.';
      if(adminWasRunning&&!state.running){collectionsLoaded=false;if(active())load()}
      adminWasRunning=state.running;
      if(state.running&&(active()||settingsActive()))adminTimer=setTimeout(loadAdmin,4000);
    }catch(error){out.textContent='État IGDB indisponible : '+error.message}
  }
  window.gshDiscoverLoadSettings=()=>{adminLoaded=true;loadAdmin({fill:true})};
  byId('discover-save-settings').addEventListener('click',async()=>{
    const hours=byId('discover-refresh-hours');if(!hours.reportValidity())return;
    try{await api('/api/discovery-admin/settings',{method:'POST',body:JSON.stringify({enabled:byId('discover-provider-enabled').checked,refreshHours:Number(hours.value)})});await loadAdmin({fill:true})}catch(error){byId('discover-provider-status').textContent=error.message}
  });
  byId('discover-refresh-provider').addEventListener('click',async()=>{
    try{const result=await api('/api/discovery-admin/rankings/refresh',{method:'POST'});adminWasRunning=!!result.accepted;byId('discover-provider-status').textContent=result.accepted?'Rafraîchissement demandé…':'Rafraîchissement non lancé : '+result.reason;adminTimer=setTimeout(loadAdmin,1500)}catch(error){byId('discover-provider-status').textContent=error.message}
  });
  byId('discover-collection').addEventListener('change',()=>{syncCollection();resetPage()});
  byId('discover-available-only').addEventListener('change',resetPage);
  window.addEventListener('beforeunload',e=>{if(adminBaseline&&JSON.stringify({enabled:byId('discover-provider-enabled').checked,refreshHours:Number(byId('discover-refresh-hours').value)})!==adminBaseline){e.preventDefault();e.returnValue=''}});
  byId('discover-domain').addEventListener('change',()=>{byId('discover-collection').value='';dialog.close();syncCollection();resetPage()});
  byId('discover-platform').addEventListener('change',()=>{syncBiosLink();resetPage()});
  // NAV-05: « Prérequis BIOS de cette console » opens BIOS & firmwares on the console chosen here.
  function syncBiosLink(){const link=byId('discover-bios-link');if(link?.dataset)link.dataset.systemPlatform=byId('discover-platform').value||''}
  let enrichmentPoll;
  const identitiesActive=()=>!!byId('identities')?.classList.contains('active');
  const enrichmentPlatform=()=>byId('rom-enrichment-platform')?.value||'';
  // NAV-04: the console identities live in Identités; their console list is filled on first view.
  window.gshRomEnrichmentOpen=async()=>{
    if(!enrichmentPlatforms){try{const facets=await read('/api/rom-discovery/families/facets?content_type=game');fillFacet('rom-enrichment-platform',facets.items);enrichmentPlatforms=true}catch{/* the list stays « Toutes les consoles » */}}
    loadRomEnrichment();
  };
  const identityReasons={not_enriched:'Enrichissement à lancer',no_exact_title:'Aucun titre ou alias exact sur cette console',ambiguous_title:'Plusieurs jeux possibles sur cette console',platform_not_mapped:'Plateforme non couverte par le rapprochement',metadata_pending:'Métadonnées à récupérer',exact_title_or_alias_and_platform:'Titre et console concordants'};
  const identityLabels={matched:'Reconnu',ambiguous:'Titre ambigu',unmatched:'Aucun titre exact',pending:'En attente',unsupported:'Plateforme non couverte'};
  async function loadRomEnrichment(){
    clearTimeout(enrichmentPoll);
    try{const r=await read('/api/rom-identity/status');const c=r.counts||{};const job=r.job||{};
      byId('rom-enrichment-status').textContent=`${c.matched||0} reconnus · ${c.unmatched||0} sans correspondance · ${c.ambiguous||0} ambigus · ${c.pending||0} en attente · ${c.unsupported||0} sur une plateforme non couverte. Tâche : ${job.status||'idle'}${job.platform?' · '+job.platform:''}${job.phase?' · '+job.phase:''}${job.error?' · '+job.error:''}`;
      byId('rom-enrichment-refresh').disabled=job.status==='running';byId('rom-enrichment-cancel').disabled=job.status!=='running';
      if(job.status==='running'&&identitiesActive()&&!document.hidden)enrichmentPoll=setTimeout(loadRomEnrichment,3000);
    }catch(e){byId('rom-enrichment-status').textContent=e.message}
  }
  byId('discover-rom-enrichment').addEventListener('toggle',()=>{if(byId('discover-rom-enrichment').open)loadRomEnrichment();else clearTimeout(enrichmentPoll)});
  byId('rom-enrichment-refresh').addEventListener('click',async()=>{try{const r=await fetch('/api/rom-identity/refresh?'+new URLSearchParams({platform:enrichmentPlatform()}),{method:'POST'});if(!r.ok){const b=await r.json();throw new Error(b.detail||b.code||'Enrichissement indisponible')}await loadRomEnrichment()}catch(e){byId('rom-enrichment-status').textContent=e.message}});
  byId('rom-enrichment-cancel').addEventListener('click',async()=>{try{const r=await fetch('/api/rom-identity/cancel',{method:'POST'});if(!r.ok)throw new Error('Arrêt indisponible');await loadRomEnrichment()}catch(e){byId('rom-enrichment-status').textContent=e.message}});
  byId('rom-enrichment-inspect').addEventListener('click',async()=>{const root=byId('rom-enrichment-review');root.replaceChildren(text('p','Chargement…'));try{let pageOffset=0;const more=text('button','Voir la suite');more.type='button';async function page(){more.disabled=true;const p=await read('/api/rom-identity/games?'+new URLSearchParams({platform:enrichmentPlatform(),limit:24,offset:pageOffset}));if(!pageOffset)root.replaceChildren(text('p',`${p.total} jeux à examiner.`));for(const r of p.items){const item=document.createElement('article');item.className='rom-enrichment-review-row';const open=Object.assign(text('button',r.title),{translate:false});open.type='button';open.addEventListener('click',()=>showDetail(r.id,{rom:true}));const where=document.createElement('small');where.append(Object.assign(text('span',r.platform),{translate:false}),text('span',' · '+(identityLabels[r.status]||r.status)+' · '+(identityReasons[r.reason]||'À examiner')));item.append(open,where);if(r.candidates?.length){const cand=document.createElement('small');cand.append(text('span','Candidats : '),Object.assign(text('span',r.candidates.map(c=>c.name+' (IGDB '+c.id+')').join(' · ')),{translate:false}));item.append(cand)}root.append(item)}pageOffset+=p.items.length;if(pageOffset<p.total){more.disabled=false;root.append(more)}else more.remove()}more.addEventListener('click',()=>page().catch(e=>{more.disabled=false;byId('rom-enrichment-status').textContent=e.message}));await page()}catch(e){root.replaceChildren(text('p',e.message))}});
  syncCollection();
  byId('discover-filters').addEventListener('submit',e=>{e.preventDefault();resetPage()});
  byId('discover-query').addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(resetPage,300)});
  byId('discover-content-type').addEventListener('change',()=>{romFacetsLoaded=false;for(const id of ['discover-platform','discover-rom-source','discover-rom-genre','discover-region','discover-language'])byId(id).value='';resetPage()});
  ['discover-rom-source','discover-rom-genre','discover-genre','discover-sort','discover-coop','discover-region','discover-language','discover-rom-sort','discover-files-platform','discover-source'].forEach(id=>byId(id).addEventListener('change',resetPage));
  byId('discover-more-filters').addEventListener('click',()=>syncMoreFilters(!byId('discover-filters').classList.contains('show-more')));
  byId('discover-reset').addEventListener('click',()=>{byId('discover-filters').reset();byId('discover-filters').classList.remove('show-more');romFacetsLoaded=false;syncCollection();resetPage()});
  byId('discover-retry').addEventListener('click',load);
  // 0.1.445: a page turned from the bottom brings the reader back to the top of the results.
  function toResults(){const bar=document.querySelector('#discovery .discover-toolbar');if(bar&&bar.getBoundingClientRect().top<0)bar.scrollIntoView({block:'start'})}
  const previousPage=()=>{offset=Math.max(0,offset-24);toResults();load()};
  const nextPage=()=>{if(next!=null){offset=next;toResults();load()}};
  for(const id of ['discover-prev','discover-prev-top'])byId(id).addEventListener('click',previousPage);
  for(const id of ['discover-next','discover-next-top'])byId(id).addEventListener('click',nextPage);
  document.querySelectorAll('#primary-navigation button').forEach(button=>button.addEventListener('click',()=>{
    if(active()){if(!loaded)load()}else{clearTimeout(timer);clearTimeout(adminTimer);activeRequest?.abort();grid.setAttribute('aria-busy','false')}
  }));
  if(active())load();
})();
