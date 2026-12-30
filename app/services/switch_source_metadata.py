"""Separate public reference metadata from firmware/key payload verification."""
import re
from urllib.parse import urlsplit,urljoin,unquote
from bs4 import BeautifulSoup
PAGES=('https://prodkeys.io/prod-keys-download/','https://prodkeys.io/eden-keys-and-firmware/','https://prodkeys.io/')


def parse(html,page,record):
    if page not in PAGES:raise ValueError('unknown Switch metadata page')
    soup=BeautifulSoup(html,'html.parser');article=soup.select_one('article') or soup
    h=article.find('h1') or soup.find('h1');title=h.get_text(' ',strip=True) if h else ''
    versions=re.findall(r'(?i)\bv?(\d{1,3}\.\d{1,3}\.\d{1,3})\b',title)
    claimed=versions[0] if versions else None
    downloads={}
    for a in article.select('a[href]'):
        href=a['href'];url=urljoin(page,href);p=urlsplit(url)
        if p.scheme!='https' or p.hostname!='prodkeys.io' or p.username or p.password or p.query or p.fragment:continue
        if not re.fullmatch(r'/wp-content/uploads/\d{4}/\d{2}/[^/]+\.(?:zip|7z)',p.path,re.I):continue
        name=unquote(p.path.rsplit('/',1)[-1]);version=re.search(r'(?i)(\d{1,3}[.-]\d{1,3}[.-]\d{1,3})',name)
        downloads[url]={'sourceUploadMonth':p.path.split('/')[3]+'-'+p.path.split('/')[4],'url':url,'filename':name,'filenameVersion':version[1].replace('-','.') if version else None,
                        'payloadVerified':False,'sizeBytes':None,'sha256':None,'referenceOnly':True}
    # A page title and its linked filename may disagree. Neither establishes bytes.
    refs=list(downloads.values())[:40]
    for d in refs:d['versionConflict']=bool(claimed and d['filenameVersion'] and claimed!=d['filenameVersion'])
    return record('prodkeys','switch','emulator_specific',None,title or 'Switch — références de clés et firmware',kind='decryption_keys',role=page,
        version=claimed,sourcePageUrl=page,metadataUrl=page,acquisition='source_page_browser',representation='source_page_reference',
        referenceDownloads=refs,declaredVersion=claimed,versionVerified=False,compatibleEmulators=[],
        sourceClaimsEmulators=['eden','ryujinx','yuzu','citron','sudachi'],
        browserDownload={'requiresUserAction':True,'sessionTransfer':False,'directDownloadUrlAvailable':False},
        note='Switch 1 uniquement. Références du site, pas des octets certifiés. Les noms d’archives peuvent contredire le titre de page ; aucune compatibilité Switch 2 ou émulateur déduite.')


def collect(fetch,record):
    items=[parse(fetch(url),url,record) for url in PAGES]
    return items,{'observation':'metadata_read','pagesChecked':len(PAGES)}
