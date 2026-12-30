/* Separate advisory system catalogue. No binaries, polling or emulator writes. */
(() => {
  'use strict';
  const root=document.getElementById('rom-system-panel');
  if(!root)return;
  const byId=id=>document.getElementById(id);
  const status=byId('rom-system-status'), list=byId('rom-system-items');
  const sourceList=byId('rom-system-sources'), platform=byId('rom-system-platform');
  const node=(tag,value,cls='')=>{const el=document.createElement(tag);el.textContent=value;el.className=cls;return el};
  const sourceFilter=byId('rom-system-source'),emulatorFilter=byId('rom-system-emulator');
  const sourceName=source=>source?.title||source?.name||source?.id||'Source';
  const contentType=byId('rom-system-type');
  const kinds={bios:'BIOS',firmware:'Firmware',support_files:'Fichiers complémentaires',decryption_keys:'Clés de déchiffrement'};
  let loaded=false,offset=0,next=null,timer=null,active=null,sourceCache=[];
  async function request(path,options={}){
    const response=await fetch(path,{...options,headers:{Accept:'application/json'}});
    if(!response.ok){
      const messages={401:'Authentification requise.',429:'Une collecte système est déjà en cours.',502:'Source indisponible. Le dernier état valide est conservé.'};
      throw new Error(messages[response.status]||`Lecture impossible (HTTP ${response.status}).`);
    }
    return response.json();
  }
  function link(label,url){
    if(typeof url!=='string')return null;
    try{const parsed=new URL(url);if(parsed.protocol!=='https:'||parsed.username||parsed.password)return null}catch{return null}
    const a=node('a',label);a.href=url;a.target='_blank';a.rel='noopener noreferrer';return a;
  }
  function versionFacts(item,parent){
    const version=item.assetVersion||{},dates=item.assetDates||{};
    const label=version.label?`${version.scheme==='key_bundle_label'?'Archive annoncée':'Version'} : ${version.label}`:'Version du fichier non documentée';
    const facts=[label];
    if(version.consoleModel)facts.push(version.consoleModel);
    if(version.region)facts.push(version.region);
    parent.append(node('p',facts.join(' · '),'small'));
    for(const [field,title] of [['catalogDate','Date documentée (catalogue)'],['buildDate','Compilation'],['releasedAt','Sortie'],['sourcePublishedAt','Publication sur la source'],['fileUploadedAt','Mise en ligne du fichier'],['sourceUploadMonth','Dossier de mise en ligne']]){
      const value=dates[field];if(value?.value)parent.append(node('p',`${title} : ${value.value}${value.precision==='month'?' (mois)':value.precision==='year'?' (année)':''}`,'small muted'));
    }
    if(version.scheme==='key_bundle_label')parent.append(node('p','Version annoncée de l’archive ; génération des clés à inspecter localement.','small muted'));
    if(version.conflict)parent.append(node('p','Versions contradictoires dans la source : inspecter le fichier avant de choisir.','warn small'));
  }
  function card(item){
    const article=node('article','','card system-asset-card');
    article.append(node('span',`${item.platformLabel} · ${kinds[item.contentType]||item.contentType}`,'eyebrow'),node('h3',item.title));
    const emulatorLabel=item.emulator==='emulator_specific'?'À préciser selon l’émulateur':item.emulator==='unverified'?'Compatibilité émulateur à vérifier':item.emulator.startsWith('libretro:')?'RetroArch · '+item.emulator.slice(9).replaceAll('_',' '):item.emulator;
    article.append(node('p',emulatorLabel,'muted'));
    if(item.expectedPath)article.append(node('code',item.expectedPath,'system-asset-path'));
    const source=sourceCache.find(s=>s.id===item.sourceId);
    article.append(node('p',source?sourceName(source):item.sourceId,'small'));
    if(item.representation==='system_archive_reference'){
      const archive=item.archiveFile;
      if(archive)article.append(node('strong',archive.filename,'system-asset-path'),node('p',`${archive.sizeText||'Taille inconnue'} · archive, contenu non inventorié`,'small'));
      article.append(node('span','Archive · compatibilité à confirmer','badge mini'));
      if(item.compatibleEmulators?.length)article.append(node('p','Émulateurs de cette console : '+item.compatibleEmulators.join(', ')+'. Ce rapprochement ne vérifie pas les fichiers de l’archive.','small muted'));
    }
    versionFacts(item,article);
    if(item.profiledVersion)article.append(node('p',`Profil documenté : ${item.profiledVersion}${item.emulatorMode?' · '+item.emulatorMode.replaceAll('_',' '):''}${item.profiledAt?' · relevé '+item.profiledAt:''}`,'small'));
    if(item.requiredWhen?.contentFormats?.length)article.append(node('p','Nécessaire pour les formats : '+item.requiredWhen.contentFormats.join(', ').toUpperCase(),'small'));
    if(item.regions?.length)article.append(node('p','Régions : '+item.regions.join(', '),'small'));
    if(item.sizeBytes)article.append(node('p',Number(item.sizeBytes).toLocaleString('fr-FR')+' octets déclarés','small'));
    if(item.alternativeGroup)article.append(node('p','Alternatives : choisir le BIOS adapté à la région et au mode ; ne pas exiger tous les fichiers du groupe.','small'));
    if(item.hleFallback===true)article.append(node('span','Alternative HLE documentée · selon le mode','badge mini'));
    if(item.writable)article.append(node('p','Données modifiables : dossier utilisateur de l’émulateur, hors du répertoire BIOS en lecture seule.','small'));
    if(item.optional===true)article.append(node('span','Optionnel selon le profil · dépend du mode / jeu','badge mini'));
    if(item.requiredBySource===true)article.append(node('span','Déclaré requis par le profil · région / version à vérifier','badge mini'));
    if(item.note){const notes=node('details','','system-asset-notes');notes.append(node('summary','Détails et compatibilité'),node('p',item.note,'small muted'));article.append(notes)}
    const technical=node('details','','system-asset-technical');technical.append(node('summary','Empreintes et provenance'));
    for(const hash of item.fileHashes||[])technical.append(node('code',`${hash.algorithm.toUpperCase()} déclaré (${hash.scope==='archive'?'archive':'fichier'}) : ${hash.value}`,'system-asset-hash'));
    if(item.hashSelection==='any_value_per_algorithm')technical.append(node('p','Plusieurs valeurs du même algorithme désignent des alternatives.','small muted'));
    for(const declaration of item.assetCatalogEvidence||[])technical.append(node('p',`${declaration.catalog} : ${declaration.description}`,'small muted'));
    if(item.sourceReference)technical.append(node('p',item.sourceReference,'small muted'));
    if(item.emulatorSourceCommit)technical.append(node('code',item.emulatorSourceCommit,'system-asset-hash'));
    if(item.metadataRevision)technical.append(node('code','Révision des métadonnées : '+item.metadataRevision,'system-asset-hash'));
    if(item.importContractPath){const a=node('a','Contrat d’import pour ROMDeck');a.href=item.importContractPath;a.target='_blank';a.rel='noopener';technical.append(a)}
    if(technical.children.length>1)article.append(technical);
    const actions=node('div','','actions');
    const reference=link(item.sourceId==='retrostic'?'Ouvrir la fiche Retrostic':'Guide / source',item.sourcePageUrl||item.metadataUrl||item.officialPageUrl);
    if(reference)actions.append(reference);
    if(item.browserDownload?.requiresUserAction&&!item.acquisitionAllowed)article.append(node('p','Téléchargement sur le site dans ton navigateur ; aucune session privée transmise.','small muted'));
    const download=link('Fichier officiel · à vérifier',item.downloadUrl);
    if(download)actions.append(download);
    if(item.downloadUnitPath){
      const choose=node('button',`Récupérer le fichier (${item.acquisitionCandidateCount})`,'secondary');choose.type='button';
      const plans=node('div','','system-acquisition-options');
      choose.addEventListener('click',async()=>{
        choose.disabled=true;plans.replaceChildren(node('p','Lecture de la méthode et des vérifications…','muted'));
        const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),20000);
        try{
          const query=new URLSearchParams({platform:item.platform,emulator:item.emulator,system_revision:item.systemCatalogRevision||''});
          const unit=await request(item.downloadUnitPath+'?'+query,{signal:controller.signal});
          plans.replaceChildren(node('p','Vérifie l’empreinte après téléchargement, puis importe dans le bon émulateur.','small'));
          for(const candidate of unit.candidates||[]){
            const row=node('div','','system-acquisition-option');
            row.append(node('strong',candidate.filename),node('p',`${candidate.sourceId} · ${candidate.sizeBytes?Number(candidate.sizeBytes).toLocaleString('fr-FR')+' octets déclarés':'taille à vérifier'}`,'small muted'));
            versionFacts(candidate,row);
            if(candidate.archiveInspectionRequired)row.append(node('p','Archive de clés : inspecter les fichiers avant import ; compatibilité à vérifier dans l’émulateur.','small'));
            if(candidate.versionConflict)row.append(node('p','La version du nom d’archive diffère de celle annoncée par la page.','warn small'));
            for(const hash of candidate.expectedFileHashes||[])row.append(node('code',`${hash.algorithm.toUpperCase()} attendu (${hash.scope==='archive'?'archive':'fichier'}) : ${hash.value}`,'system-asset-hash'));
            const download=link('Télécharger depuis la source',candidate.url);if(download)row.append(download);
            plans.append(row);
          }
        }catch(error){plans.replaceChildren(node('p',error.name==='AbortError'?'Lecture interrompue. Réessaie.':error.message,'warn'))}
        finally{clearTimeout(timeout);choose.disabled=false}
      });
      actions.append(choose);article.append(plans);
    }
    if(item.acquisitionArchiveReferencesPath){
      const inspect=node('button','Voir les archives de référence','secondary');inspect.type='button';
      const references=node('div','','system-acquisition-options');article.append(references);actions.append(inspect);
      inspect.addEventListener('click',async()=>{
        inspect.disabled=true;references.replaceChildren(node('p','Lecture des archives référencées…','small muted'));
        const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),20000);
        try{
          const query=new URLSearchParams({platform:item.platform,emulator:item.emulator,system_revision:item.systemCatalogRevision||''});
          const data=await request(item.acquisitionArchiveReferencesPath+'?'+query,{signal:controller.signal});
          references.replaceChildren(node('p',`${data.total} archive(s). Chercher ${data.requestedMemberNames.join(', ')} après inspection ; la présence du fichier et sa génération ne sont pas encore vérifiées.`,'small'));
          for(const file of data.items){
            const row=node('div','','system-acquisition-option');row.append(node('strong',file.filename));versionFacts(file,row);
            if(file.archiveBytesVerified)row.append(node('p',`${Number(file.sizeBytes).toLocaleString('fr-FR')} octets · SHA-256 de l’archive vérifié ; contenu des clés à inspecter.`,'small muted'));
            const a=link('Ouvrir l’archive sur la source',file.url);if(a)row.append(a);references.append(row);
          }
        }catch(error){references.replaceChildren(node('p',error.name==='AbortError'?'Délai dépassé. Réessaie.':error.message,'warn small'))}
        finally{clearTimeout(timeout);inspect.disabled=false}
      });
    }
    if(item.referenceDownloads?.length){
      const references=node('details','','system-asset-references');references.append(node('summary',`${item.referenceDownloads.length} archive(s) référencée(s)`));
      for(const file of item.referenceDownloads){const row=node('div','','system-reference-row');const a=link(file.filename||'Voir la référence',file.url);if(a)row.append(a);if(file.versionConflict)row.append(node('span',`Version d’archive ${file.filenameVersion||'inconnue'} différente du titre`,'warn small'));references.append(row)}
      article.append(references);
    }
    const evidence=item.contentVerified?'Fichier vérifié par manifeste':item.acquisition==='user_import'?'Import de tes fichiers requis':'Fichier à vérifier avant import';
    article.append(actions,node('small',evidence,'asset-evidence'));
    return article;
  }
  function sourceCard(source){
    const article=node('article','','card system-source-card');
    article.append(node('h3',sourceName(source)),node('p',source.description,'small'));
    const observed=source.observation==='metadata_read'?'Métadonnées lues':source.observation==='http_403'?'Accès automatique refusé (403)':source.observation==='downloads_removed'?'Liens BIOS retirés par le site':source.observation==='not_checked'?'Accès non testé':source.observation||'Non testé';
    article.append(node('p',`${source.recordCount} fiche(s)${source.candidateCount?' · '+source.candidateCount+' fichiers candidats':''} · ${observed}${source.checkedAt?' · '+new Date(source.checkedAt).toLocaleString('fr-FR'):''}`,'small muted'));
    const actions=node('div','','actions'),reference=link('Ouvrir la source',source.url);
    if(reference)actions.append(reference);
    const button=node('button',source.refreshKind==='metadata_catalog'?'Actualiser les métadonnées':'Vérifier l’accès','secondary');button.type='button';
    button.addEventListener('click',async()=>{
      button.disabled=true;const controller=new AbortController();const timeout=setTimeout(()=>controller.abort(),110000);
      status.textContent=`Vérification de ${sourceName(source)}…`;
      try{await request(source.refreshPath,{method:'POST',signal:controller.signal});loaded=false;await load(true,true)}
      catch(error){status.textContent=error.name==='AbortError'?'Délai de lecture dépassé ; aucune récupération de binaire.':error.message}
      finally{clearTimeout(timeout);button.disabled=false}
    });
    actions.append(button);article.append(actions);return article;
  }
  async function load(force=false,reloadSources=false){
    if(loaded&&!force)return;
    active?.abort();const controller=new AbortController();active=controller;
    const timeout=setTimeout(()=>controller.abort(),20000);
    status.textContent='Chargement des prérequis système…';list.setAttribute('aria-busy','true');
    byId('rom-system-prev').disabled=true;byId('rom-system-next').disabled=true;
    try{
      // 0.1.394: the list is asked for at once, not after the sources answered.
      const query=new URLSearchParams({platform:platform.value,source_id:sourceFilter.value,emulator:emulatorFilter.value,q:byId('rom-system-query').value,content_type:contentType.value,limit:'24',offset:String(offset)});
      const wanted=request('/api/rom-discovery/system-assets?'+query,{signal:controller.signal});wanted.catch(()=>{});
      if(!sourceCache.length||reloadSources){const sources=await request('/api/rom-discovery/system-sources',{signal:controller.signal});if(controller!==active)return;sourceCache=sources.items;sourceList.replaceChildren(...sourceCache.map(sourceCard))}
      const data=await wanted;if(controller!==active)return;
      const selection=platform.value;
      platform.replaceChildren(node('option','Toutes les consoles'),...data.platforms.map(p=>{const opt=node('option',p.label);opt.value=p.id;return opt}));
      platform.options[0].value='';platform.value=selection;syncQuick();
      for(const [select,options,title] of [[sourceFilter,sourceCache.map(s=>({id:s.id,label:sourceName(s)})),'Toutes les sources'],[emulatorFilter,data.emulators.map(e=>({id:e,label:e})),'Tous les émulateurs']]){const value=select.value;select.replaceChildren(node('option',title),...options.map(o=>{const opt=node('option',o.label);opt.value=o.id;return opt}));select.options[0].value='';select.value=value}
      list.replaceChildren(...data.items.map(item=>card({...item,systemCatalogRevision:data.systemCatalogRevision})));
      if(!data.items.length)list.append(node('p','Aucun prérequis documenté pour ces filtres. Cela ne prouve pas qu’aucun BIOS n’est nécessaire.','muted'));
      next=data.nextOffset;loaded=true;
      byId('rom-system-prev').disabled=offset===0;byId('rom-system-next').disabled=next==null;
      byId('rom-system-page').textContent=data.items.length?`${offset+1}–${offset+data.items.length} / ${data.total}`:'0 résultat';
      status.textContent=`${data.total} fiche(s) système · ${sourceCache.length} sources / références${data.emulatorProfileCoverage?.documented?' · '+data.emulatorProfileCoverage.documented+' profils d’émulateurs documentés':''} · aucun transfert démarré.`;
    }catch(error){if(controller!==active)return;status.textContent=error.name==='AbortError'?'Lecture interrompue. Réessaie.':error.message}
    finally{clearTimeout(timeout);if(controller===active)list.setAttribute('aria-busy','false')}
  }
  byId('rom-system-reload').addEventListener('click',()=>load(true,true));
  for(const select of [platform,sourceFilter,emulatorFilter,contentType])select.addEventListener('change',()=>{offset=0;load(true)});
  byId('rom-system-query').addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(()=>{offset=0;load(true)},250)});
  byId('rom-system-prev').addEventListener('click',()=>{offset=Math.max(0,offset-24);load(true)});
  byId('rom-system-next').addEventListener('click',()=>{if(next!=null){offset=next;load(true)}});
  const tab=byId('system-assets');new MutationObserver(()=>{if(tab.classList.contains('active'))load()}).observe(tab,{attributes:true,attributeFilter:['class']});
  // 0.1.445: the quick console buttons show which console the list is on (aria-pressed),
  // also when the Console list is changed by hand.
  function syncQuick(){for(const button of root.querySelectorAll('[data-system-platform]'))button.setAttribute('aria-pressed',String(button.dataset.systemPlatform===platform.value))}
  platform.addEventListener('change',syncQuick);
  for(const button of root.querySelectorAll('[data-system-platform]'))button.addEventListener('click',async()=>{
    if(!loaded)await load();platform.value=button.dataset.systemPlatform;syncQuick();sourceFilter.value='';emulatorFilter.value='';offset=0;await load(true);
  });
  // NAV-05: « Prérequis BIOS de cette console » (Parcourir) opens this pane on that console.
  document.addEventListener('click',async e=>{
    const b=e.target.closest('[data-go-tab="system-assets"][data-system-platform]');if(!b||root.contains(b))return;
    const value=b.dataset.systemPlatform||'';
    if(!loaded)await load();
    if(value&&![...platform.options].some(o=>o.value===value)){const o=node('option',value);o.value=value;o.translate=false;platform.append(o)}
    platform.value=value;syncQuick();sourceFilter.value='';emulatorFilter.value='';offset=0;await load(true);
  });
  if(tab.classList.contains('active'))load();
})();
