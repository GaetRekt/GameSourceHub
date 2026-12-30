"""Published ROM source IDs; labels never become implicit selection aliases."""

def contract():
    return {'romSourceIdentityContractVersion':1,'romSourceFilterParameter':'source',
            'romSourceFilterValue':'published_source_id_not_display_label',
            'romSourceIdentityScope':'release_origin_metadata_not_payload_verification'}


def rows_for_game(con,game_id):
    rows=con.execute('SELECT variant_id,source_id,MIN(label) FROM variant_sources WHERE game_id=? GROUP BY variant_id,source_id ORDER BY source_id',(game_id,)).fetchall()
    result={}
    from app.services.source_labels import fields
    for vid,sid,label in rows:result.setdefault(vid,[]).append({'id':sid,**fields(label)})
    return result


def project(rows,selected=''):
    rows=[dict(r) for r in rows];ids=[r['id'] for r in rows]
    chosen=next((r for r in rows if r['id']==selected),None) if selected else rows[0] if len(rows)==1 else None
    return {**contract(),'source_id':chosen['id'] if chosen else None,'source_ids':ids,
            'sourceIdentities':rows,'sourceIdentity':{'id':chosen['id'] if chosen else None,
                'label':chosen['label'] if chosen else None,
                'state':'known' if chosen else 'multiple' if len(rows)>1 else 'unknown',
                'scope':'published_release_origin','requiresSelection':len(rows)>1 and chosen is None,
                'verification':'published_origin_metadata','payloadVerified':False}}
