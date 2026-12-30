"""Release announcements are not an inventory of an installed payload."""
import re


def bonus_evidence(row):
    title=str(row.get('release_title') or row.get('title') or '')[:1000]
    declared=[]
    raw=row.get('bonuses')
    if isinstance(raw,str):raw=[raw]
    if isinstance(raw,list):
        for value in raw[:32]:
            name=value.get('name') or value.get('title') if isinstance(value,dict) else value
            if isinstance(name,str) and name.strip():declared.append({'kind':'source_label','label':name.strip()[:160],'provenance':'source_metadata'})
    signals=[('soundtrack',r'\bOST\b|\bsoundtrack\b'),('guide',r'\btravel\s+guide\b|\bart\s*book\b'),('bonus_content',r'\bbonus(?:\s+content)?\b')]
    for kind,pattern in signals:
        m=re.search(pattern,title,re.I)
        if m:declared.append({'kind':kind,'label':m.group(0),'provenance':'release_title'})
    count=row.get('bonus_count')
    announced=bool(declared) or row.get('has_bonus') is True or isinstance(count,int) and not isinstance(count,bool) and 0<count<=10000
    return {'contractVersion':1,'announced':True if announced else None,
            'announcements':declared,'sourceReportedHasBonus':row.get('has_bonus') if isinstance(row.get('has_bonus'),bool) else None,
            'sourceReportedBonusCount':row.get('bonus_count') if isinstance(row.get('bonus_count'),int) and not isinstance(row.get('bonus_count'),bool) and 0<=row['bonus_count']<=10000 else None,
            'sourceDeclarationConflict':bool(declared) and row.get('has_bonus') is False,
            'observedPresence':None,'observedCount':None,'payloadInventoryVerified':False,
            'absenceVerified':False,'scope':'release','provenance':'source_metadata' if announced else None}
