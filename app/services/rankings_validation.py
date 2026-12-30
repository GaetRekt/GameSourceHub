"""Validate cached provider records independently; one bad game is not a bad store."""
from __future__ import annotations
import math


def finite(value):
    try:return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)
    except (OverflowError,ValueError):return False


def sanitize(payload, *, version, feed_definitions):
    if not isinstance(payload,dict) or payload.get('cacheVersion')!=version:return {}
    generated=payload.get('generatedUnix')
    if not finite(generated) or generated<0 or generated>253402300799:return {}
    feeds=payload.get('feeds');games=payload.get('games')
    if not isinstance(feeds,dict) or not isinstance(games,dict) or len(games)>1200:return {}
    clean_feeds={};clean_games={}
    for key,feed in feeds.items():
        if key not in feed_definitions or not isinstance(feed,dict):continue
        rows=feed.get('rows');updated=feed.get('updatedUnix')
        if not isinstance(rows,list) or len(rows)>100 or not finite(updated) or not 0<=updated<=253402300799:continue
        clean_rows=[];seen=set()
        for row in rows:
            if not isinstance(row,dict):continue
            value=row.get('igdbId')
            try:gid=int(value)
            except (TypeError,ValueError,OverflowError):continue
            if isinstance(value,bool) or gid<=0 or gid>2147483647 or str(gid)!=str(value) or gid in seen:continue
            seen.add(gid)
            clean_rows.append({**row,'igdbId':gid,'value':row.get('value') if finite(row.get('value')) else None,
                'calculatedAt':row.get('calculatedAt') if isinstance(row.get('calculatedAt'),int) and not isinstance(row.get('calculatedAt'),bool) else None})
        if rows and not clean_rows:continue
        title=feed_definitions[key][0]
        clean_feeds[key]={**feed,'id':key,'rows':clean_rows,
            'title':feed['title'] if isinstance(feed.get('title'),str) else title,
            'source':feed['source'] if isinstance(feed.get('source'),str) else 'IGDB',
            'metric':feed['metric'] if isinstance(feed.get('metric'),str) else key}
    for key,game in games.items():
        if not isinstance(key,str) or not key.isdigit() or int(key)<=0 or not isinstance(game,dict):continue
        title=game.get('display_title')
        if not isinstance(title,str) or not title.strip() or game.get('canonical_game_id')!='pc:igdb:'+key:continue
        clean={**game,'display_title':title[:320]}
        for field in ('description','release_date','metadata_source','igdb_id'):
            if field in clean and clean[field] is not None and not isinstance(clean[field],str):clean[field]=None
        for field in ('genres','themes','game_modes','platforms','developers','publishers','screenshots','artworks','alternative_names','franchises','collections'):
            if field in clean:
                clean[field]=[v for v in clean[field][:64] if isinstance(v,str)][:64] if isinstance(clean[field],list) else []
        for field in ('videos','language_supports'):
            if field in clean:
                clean[field]=[v for v in clean[field][:64] if isinstance(v,dict) and all(isinstance(x,(str,int,float,bool,type(None))) for x in v.values())] if isinstance(clean[field],list) else []
        for field in ('artwork','external_ids'):
            if field in clean:
                clean[field]={k:v for k,v in clean[field].items() if isinstance(v,(str,type(None)))} if isinstance(clean[field],dict) else {}
        for field in ('rating','rating_count','total_rating','total_rating_count'):
            if field in clean and clean[field] is not None and not finite(clean[field]):clean[field]=None
        clean_games[key]=clean
    if not clean_feeds:return {}
    return {**payload,'generatedAt':payload.get('generatedAt') if isinstance(payload.get('generatedAt'),str) else None,
            'feeds':clean_feeds,'games':clean_games}
