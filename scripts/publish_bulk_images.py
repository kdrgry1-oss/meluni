#!/usr/bin/env python3
"""Publish one reviewed partial-view batch into the live Meluni catalog."""
from __future__ import annotations
import asyncio, hashlib, json, os, sys, uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.getcwd())
from routes.deps import db, client
from services import r2_storage as r2

VIEWS = ('front', 'back', 'fashion_model', 'fashion_model_back', 'size_chart')
ROLE = {'front':'front','back':'back','fashion_model':'model','fashion_model_back':'model-back','size_chart':'size-chart'}

def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''): h.update(b)
    return h.hexdigest()

def canon(v):
    return json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str)

async def cleanup_duplicate_ai_size_charts(payload, result_file):
    pub=payload.get('publication_id','')
    products=payload.get('products') or []
    if (not pub.startswith('meluni-images-20261110-v3-') or
        payload.get('publish_authorized_by_user') is not True or
        not 1<=len(products)<=40 or
        len({p.get('product_id') for p in products})!=len(products)):
        raise RuntimeError('unexpected duplicate chart cleanup scope')
    prepared=[]
    for p in products:
        pid=p['product_id'];old=p['expected_images'];obsolete=p['old_record'];approved=p['new_record'];extra=p.get('extra_remove_records') or []
        if (not isinstance(old,list) or not isinstance(obsolete,dict) or not isinstance(approved,dict) or
            old.count(obsolete)!=1 or old.count(approved)!=1 or
            not isinstance(extra,list) or len(extra)>3 or len({canon(x) for x in extra})!=len(extra) or
            any(not isinstance(x,dict) or x.get('is_size_table') is not True or old.count(x)!=1 or x in (obsolete,approved) or not str(x.get('url','')).startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-size-chart-') for x in extra) or
            obsolete.get('is_size_table') is not True or approved.get('is_size_table') is not True or
            '-olcu-oto-' not in str(obsolete.get('url','')) or
            not str(approved.get('url','')).startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-size-chart-') or
            str(p.get('new_master_sha256',''))[:12] not in approved['url'] or
            p.get('numeric_check') not in (
                'old table numeric cells all matched new table numeric cells; checked visually/with OCR; QA source values approved',
                'new Turkish table cells verified against supplier source; remove obsolete automatic table per user instruction')):
            raise RuntimeError(f'invalid chart cleanup evidence: {pid}')
        doc=await db.products.find_one({'id':pid},{'_id':0,'id':1,'is_active':1,'active':1,'stock':1,'variants':1,'attributes':1,'images':1,'images_custom':1,'ai_images_published_assets':1})
        if (not doc or doc.get('is_active',doc.get('active')) is not True or float(doc.get('stock') or 0)<=0 or
            len({v.get('size') for v in (doc.get('variants') or []) if float(v.get('stock') or 0)>0})<3 or
            not any(a.get('name')=='Cinsiyet' and a.get('value')=='Kadın' for a in (doc.get('attributes') or [])) or
            doc.get('images_custom') is not True or canon(doc.get('images') or [])!=canon(old) or
            (doc.get('ai_images_published_assets') or {}).get('size_chart') not in (None,obsolete['url'],approved['url'])):
            raise RuntimeError(f'live product or gallery changed: {pid}; checks='
                               f"{canon({'active':bool(doc and doc.get('is_active',doc.get('active')) is True),'stock':bool(doc and float(doc.get('stock') or 0)>0),'sizes':len({v.get('size') for v in (doc.get('variants') or []) if float(v.get('stock') or 0)>0}) if doc else 0,'female':bool(doc and any(a.get('name')=='Cinsiyet' and a.get('value')=='Kadın' for a in (doc.get('attributes') or []))),'custom':doc.get('images_custom') if doc else None,'gallery_equal':bool(doc and canon(doc.get('images') or [])==canon(old)),'asset_equal':bool(doc and (doc.get('ai_images_published_assets') or {}).get('size_chart')==approved['url'])})}")
        prepared.append((p,doc,[x for x in old if x!=obsolete and x not in extra]))
    now=datetime.now(timezone.utc).isoformat()
    async with await client.start_session() as session:
        async with session.start_transaction():
            for p,doc,new in prepared:
                pid=p['product_id'];filt={'id':pid,'images':doc['images'],'images_custom':True,'stock':{'$gt':0}}
                if doc.get('is_active') is not None:filt['is_active']=True
                else:filt['active']=True
                if 'ai_images_published_assets' in doc:filt['ai_images_published_assets']=doc['ai_images_published_assets']
                else:filt['ai_images_published_assets']={'$exists':False}
                assets={**(doc.get('ai_images_published_assets') or {}),'size_chart':p['new_record']['url']}
                res=await db.products.update_one(filt,{'$set':{'images':new,'images_custom':True,'images_custom_at':now,'ai_images_published_assets':assets}},session=session)
                if res.modified_count!=1:raise RuntimeError(f'concurrent chart gallery change: {pid}')
    done=[]
    for p,doc,new in prepared:
        pid=p['product_id'];check=await db.products.find_one({'id':pid},{'_id':0,'images':1,'images_custom':1,'ai_images_published_assets':1})
        if (not check or canon(check.get('images'))!=canon(new) or check.get('images_custom') is not True or
            canon(check.get('ai_images_published_assets'))!=canon({**(doc.get('ai_images_published_assets') or {}),'size_chart':p['new_record']['url']})):
            raise RuntimeError(f'post-cleanup verification failed: {pid}')
        done.append({'product_id':pid,'removed_url':p['old_record']['url'],'removed_extra_urls':[x['url'] for x in (p.get('extra_remove_records') or [])],'kept_url':p['new_record']['url'],'gallery_image_count':len(new)})
    result={'status':'duplicate_ai_size_charts_removed_and_verified','publication_id':pub,'verified_at_utc':now,'products':done}
    result_file.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'status':result['status'],'cleaned':len(done)}))

async def cleanup_old_size_charts(payload, result_file):
    pub=payload.get('publication_id','')
    products=payload.get('products') or []
    if not pub.startswith('meluni-images-20261110-v3-') or payload.get('publish_authorized_by_user') is not True or not 1<=len(products)<=600 or len({p.get('product_id') for p in products})!=len(products):
        raise RuntimeError('unexpected chart cleanup scope')
    now=datetime.now(timezone.utc).isoformat();done=[];skipped=[]
    for p in products:
        pid=p['product_id'];expected=p.get('expected_images') or [];obsolete=p.get('remove_urls') or []
        if not obsolete or len(obsolete)!=len(set(obsolete)) or not all(isinstance(x,str) and x.startswith('https://') and not x.startswith('https://cdn.meluni.com.tr/ai-products/') and x in expected for x in obsolete):
            raise RuntimeError(f'invalid obsolete chart list: {pid}')
        urls_only=p.get('expected_image_urls_only') is True
        if not urls_only and not any(isinstance(x,dict) and x.get('is_size_table') is True and x.get('url')==p.get('expected_new_chart_url') for x in expected):
            raise RuntimeError(f'approved replacement chart missing: {pid}')
        doc=await db.products.find_one({'id':pid},{'_id':0,'id':1,'is_active':1,'active':1,'stock':1,'images':1,'ai_images_published_assets':1})
        if not doc or doc.get('is_active',doc.get('active')) is not True or float(doc.get('stock') or 0)<=0:
            skipped.append({'product_id':pid,'reason':'inactive_or_out_of_stock'});continue
        old=doc.get('images') or []
        if urls_only:
            current_urls=[x if isinstance(x,str) else x.get('url') if isinstance(x,dict) else None for x in old]
            if p.get('expected_new_chart_is_plain_url') is True:
                chart_count=sum(x==p.get('expected_new_chart_url') for x in old if isinstance(x,str))
            else:
                chart_count=sum(isinstance(x,dict) and x.get('is_size_table') is True and x.get('url')==p.get('expected_new_chart_url') for x in old)
            matches=canon(current_urls)==canon(expected) and chart_count==1
        else:
            matches=canon(old)==canon(expected)
        if not matches:
            skipped.append({'product_id':pid,'reason':'gallery_changed','actual_image_urls':[x if isinstance(x,str) else x.get('url') if isinstance(x,dict) else None for x in old],'size_chart_urls':[x.get('url') for x in old if isinstance(x,dict) and x.get('is_size_table') is True]});continue
        new=[x for x in old if x not in obsolete]
        if len(new)!=len(old)-len(obsolete):
            raise RuntimeError(f'obsolete chart count mismatch: {pid}')
        filt={'id':pid,'images':old,'stock':{'$gt':0}}
        if doc.get('is_active') is not None:filt['is_active']=True
        else:filt['active']=True
        res=await db.products.update_one(filt,{'$set':{'images':new,'images_custom':True,'images_custom_at':now}})
        if res.modified_count!=1:
            skipped.append({'product_id':pid,'reason':'concurrent_gallery_change'});continue
        check=await db.products.find_one({'id':pid},{'_id':0,'images':1,'images_custom':1,'ai_images_published_assets':1})
        if not check or canon(check.get('images'))!=canon(new) or check.get('images_custom') is not True or canon(check.get('ai_images_published_assets'))!=canon(doc.get('ai_images_published_assets')):
            raise RuntimeError(f'post-cleanup verification failed: {pid}')
        done.append({'product_id':pid,'removed_urls':obsolete,'gallery_image_count':len(new)})
    result={'status':'old_size_charts_removed_and_verified' if not skipped else 'old_size_charts_removed_partial_and_verified','publication_id':pub,'verified_at_utc':now,'products':done,'skipped':skipped}
    result_file.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'status':result['status'],'cleaned':len(done),'skipped':len(skipped)}))

async def retract_mismatched_size_chart(payload, result_file):
    pub=payload.get('publication_id','')
    products=payload.get('products') or []
    if (not pub.startswith('meluni-images-20261110-v3-') or
        payload.get('publish_authorized_by_user') is not True or
        not 1<=len(products)<=40 or
        len({p.get('product_id') for p in products})!=len(products)):
        raise RuntimeError('unexpected chart retraction scope')
    prepared=[]
    for p in products:
        pid=p['product_id'];old=p['expected_images'];chart=p['remove_chart_record']
        if (not p.get('reason') or not isinstance(old,list) or
            not isinstance(chart,dict) or chart.get('is_size_table') is not True or
            old.count(chart)!=1 or
            not str(chart.get('url','')).startswith('https://cdn.meluni.com.tr/ai-products/') or
            '-olcu-oto-' not in chart['url'] or
            chart['url'].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-') or
            sum(isinstance(x,dict) and x.get('is_size_table') is True for x in old)!=1):
            raise RuntimeError(f'invalid mismatched chart retraction: {pid}')
        doc=await db.products.find_one({'id':pid},{'_id':0,'id':1,'name':1,'is_active':1,'active':1,'stock':1,'images':1,'ai_images_published_assets':1,'ai_images_publication_id':1})
        if (not doc or doc.get('is_active',doc.get('active')) is not True or
            float(doc.get('stock') or 0)<=0 or
            canon(doc.get('images') or [])!=canon(old) or
            canon(doc.get('name'))!=canon(p.get('name'))):
            raise RuntimeError(f'live chart state changed: {pid}')
        assets=doc.get('ai_images_published_assets') or {}
        if assets.get('size_chart') not in (None,chart['url']):
            raise RuntimeError(f'chart asset marker changed: {pid}')
        new=[x for x in old if x!=chart]
        prepared.append((p,doc,new,{k:v for k,v in assets.items() if k!='size_chart'}))
    now=datetime.now(timezone.utc).isoformat()
    async with await client.start_session() as session:
        async with session.start_transaction():
            for p,doc,new,assets in prepared:
                pid=p['product_id'];marker=pub+'-chart-retracted-'+pid[:8]
                filt={'id':pid,'images':doc['images'],'stock':{'$gt':0}}
                if doc.get('is_active') is not None:filt['is_active']=True
                else:filt['active']=True
                res=await db.products.update_one(filt,{'$set':{'images':new,'images_custom':True,'images_custom_at':now,'ai_images_published_assets':assets,'ai_images_publication_id':marker},'$push':{'ai_image_retractions':{'publication_id':pub,'view':'size_chart','removed_url':p['remove_chart_record']['url'],'reason':p['reason'],'at':now}}},session=session)
                if res.modified_count!=1:raise RuntimeError(f'concurrent gallery change: {pid}')
    done=[]
    for p,doc,new,assets in prepared:
        pid=p['product_id'];check=await db.products.find_one({'id':pid},{'_id':0,'images':1,'images_custom':1,'ai_images_publication_id':1,'ai_images_published_assets':1})
        if (not check or canon(check.get('images'))!=canon(new) or check.get('images_custom') is not True or
            check.get('ai_images_publication_id')!=pub+'-chart-retracted-'+pid[:8] or
            canon(check.get('ai_images_published_assets') or {})!=canon(assets)):
            raise RuntimeError(f'post-retraction verification failed: {pid}')
        done.append({'product_id':pid,'removed_url':p['remove_chart_record']['url'],'gallery_image_count':len(new)})
    result_file.write_text(json.dumps({'status':'mismatched_size_charts_retracted_and_verified','publication_id':pub,'verified_at_utc':now,'products':done},ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'status':'mismatched_size_charts_retracted_and_verified','products':len(done)}))

async def retract_qa_failed_models(payload, result_file):
    pub=payload.get('publication_id','')
    products=payload.get('products') or []
    if not pub.startswith('meluni-images-20261110-v3-') or payload.get('publish_authorized_by_user') is not True or not 1<=len(products)<=40 or len({p.get('product_id') for p in products})!=len(products):
        raise RuntimeError('unexpected QA retraction scope')
    prepared=[]
    for p in products:
        pid=p['product_id'];old=p['expected_images'];url=p['remove_model_url']
        if not p.get('reason') or not isinstance(old,list) or old.count(url)!=1 or not url.startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-model-') or not isinstance(old[2],str) or old[2]!=url:
            raise RuntimeError(f'invalid QA model retraction: {pid}')
        doc=await db.products.find_one({'id':pid},{'_id':0,'id':1,'name':1,'is_active':1,'active':1,'stock':1,'images':1,'images_custom':1,'ai_images_publication_id':1,'ai_images_published_assets':1})
        if not doc or doc.get('is_active',doc.get('active')) is not True or float(doc.get('stock') or 0)<=0 or doc.get('images_custom') is not True or canon(doc.get('name'))!=canon(p['name']) or canon(doc.get('images'))!=canon(old) or (doc.get('ai_images_published_assets') or {}).get('fashion_model')!=url:
            raise RuntimeError(f'live gallery or protection changed: {pid}')
        assets=dict(doc['ai_images_published_assets']);assets.pop('fashion_model')
        prepared.append((p,doc,[x for x in old if x!=url],assets))
    now=datetime.now(timezone.utc).isoformat()
    async with await client.start_session() as session:
        async with session.start_transaction():
            for p,doc,new,assets in prepared:
                pid=p['product_id'];old=p['expected_images'];previous=doc.get('ai_images_publication_id')
                marker=pub+'-qa-retract-model-'+pid[:8]
                filt={'id':pid,'images':old,'images_custom':True,'ai_images_publication_id':previous,'stock':{'$gt':0}}
                if doc.get('is_active') is not None:filt['is_active']=True
                else:filt['active']=True
                result=await db.products.update_one(filt,{'$set':{'images':new,'images_custom':True,'images_custom_at':now,'ai_images_publication_id':marker,'ai_images_published_assets':assets,'ai_images_qa_retracted':{'view':'fashion_model','url':p['remove_model_url'],'reason':p['reason'],'at':now,'previous_publication_id':previous}}},session=session)
                if result.modified_count!=1:raise RuntimeError(f'concurrent gallery change: {pid}')
    done=[]
    for p,doc,new,assets in prepared:
        pid=p['product_id'];check=await db.products.find_one({'id':pid},{'_id':0,'images':1,'images_custom':1,'ai_images_publication_id':1,'ai_images_published_assets':1})
        marker=pub+'-qa-retract-model-'+pid[:8]
        if not check or canon(check.get('images'))!=canon(new) or check.get('images_custom') is not True or check.get('ai_images_publication_id')!=marker or canon(check.get('ai_images_published_assets'))!=canon(assets):
            raise RuntimeError(f'post-retraction verification failed: {pid}')
        done.append({'product_id':pid,'removed_model_url':p['remove_model_url'],'remaining_gallery_count':len(new)})
    result={'status':'qa_failed_models_retracted_and_verified','publication_id':pub,'verified_at_utc':now,'products':done}
    result_file.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'status':result['status'],'products':len(done)}))

async def main(payload_file, assets_root, result_file):
    payload=json.loads(payload_file.read_text())
    if payload.get('mode')=='cleanup_duplicate_ai_size_charts':
        await cleanup_duplicate_ai_size_charts(payload,result_file)
        return
    if payload.get('mode')=='cleanup_old_size_charts':
        await cleanup_old_size_charts(payload,result_file)
        return
    if payload.get('mode')=='retract_mismatched_size_chart':
        await retract_mismatched_size_chart(payload,result_file)
        return
    if payload.get('mode')=='retract_qa_failed_models':
        await retract_qa_failed_models(payload,result_file)
        return
    pub=payload.get('publication_id','')
    products=payload.get('products') or []
    if not pub.startswith('meluni-images-20261110-v3-') or not 1<=len(products)<=40 or len({p.get('product_id') for p in products})!=len(products) or payload.get('publish_authorized_by_user') is not True:
        raise RuntimeError('unexpected publication scope')
    eligible={}; already={}; skipped={}
    for p in products:
        pid=p['product_id']; assets=p.get('assets') or {}; views=tuple(v for v in VIEWS if v in assets)
        if not views or len(assets)!=len(views): raise RuntimeError(f'bad view set: {pid}')
        for view in views:
            a=assets[view]; qa=str(a.get('qa_status','')).lower(); f=assets_root/a['file']
            if a.get('sample')!=p.get('sample') or not any(s in qa for s in ('pass','verified')) or any(s in qa for s in ('fail','open','unverified','insufficient')) or not f.is_file() or digest(f)!=a.get('sha256'):
                raise RuntimeError(f'asset or QA mismatch: {pid} {view}')
        doc=await db.products.find_one({'id':pid},{'_id':0,'id':1,'name':1,'is_active':1,'active':1,'stock':1,'images':1,'images_custom':1,'ai_images_publication_id':1,'ai_images_published_assets':1})
        if not doc:
            skipped[pid]='product_not_found';continue
        if doc.get('ai_images_publication_id')==pub:
            urls=doc.get('ai_images_published_assets') or {}
            if not set(views).issubset(urls):raise RuntimeError(f'incomplete publication marker: {pid}')
            already[pid]=urls;continue
        if doc.get('is_active',doc.get('active')) is not True or float(doc.get('stock') or 0)<=0:
            skipped[pid]='inactive_or_out_of_stock';continue
        if canon(doc.get('name'))!=canon(p.get('name')):
            skipped[pid]='name_changed';continue
        if canon(doc.get('images') or [])!=canon(p.get('expected_original_images') or []):
            skipped[pid]='gallery_changed';continue
        preserved_chart=p.get('preserve_existing_ai_size_chart_record')
        if preserved_chart is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            incoming=set(views)
            preserved_garment=None
            if (incoming=={'back'} and p.get('preserve_leading_existing_count')==1 and
                old and isinstance(old[0],str) and
                old[0].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-front-') and
                previous.get('front') in (None,old[0])):
                preserved_garment='front'
            elif (incoming=={'fashion_model'} and p.get('preserve_leading_existing_count')==1 and
                old and previous.get('front')==old[0]):
                preserved_garment='front'
            elif (incoming=={'fashion_model'} and p.get('preserve_leading_existing_count')==2 and
                  len(old)>=2 and all(isinstance(x,str) and x.startswith('https://cdn.meluni.com.tr/') for x in old[:2]) and
                  previous.get('front') in (None,old[0]) and previous.get('back') in (None,old[1])):
                preserved_garment='front_back'
            elif (incoming=={'front'} and old and previous.get('back')==old[0]):
                preserved_garment='back'
            if (incoming=={'front'} and len(old)>=3 and
                all(isinstance(old[i],str) and old[i].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-{suffix}-')
                    for i,suffix in enumerate(('back','model','model-back'))) and
                set(previous)<={'back','fashion_model','fashion_model_back','size_chart'} and
                previous.get('back') in (None,old[0]) and
                previous.get('fashion_model') in (None,old[1]) and
                previous.get('fashion_model_back') in (None,old[2])):
                preserved_garment='back_model_bundle'
            allowed_previous={'size_chart'} | (
                {'front','back'} if preserved_garment=='front_back' else
                {'back','fashion_model','fashion_model_back'} if preserved_garment=='back_model_bundle' else
                ({preserved_garment} if preserved_garment else set()))
            if (not isinstance(preserved_chart,dict) or preserved_chart.get('is_size_table') is not True or
                (p.get('require_existing_ai_garment_role') and p['require_existing_ai_garment_role']!=preserved_garment) or
                not str(preserved_chart.get('url','')).startswith('https://cdn.meluni.com.tr/ai-products/') or
                old.count(preserved_chart)!=1 or
                sum(isinstance(x,dict) and x.get('is_size_table') is True for x in old)!=1 or
                'size_chart' in assets or set(previous)-allowed_previous or
                previous.get('size_chart') not in (None,preserved_chart.get('url'))):
                skipped[pid]='existing_chart_changed';continue
        preserved_charts=p.get('preserve_existing_ai_size_chart_records')
        if preserved_charts is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            preserving_existing_front=(set(views)=={'fashion_model'} and
                                       p.get('preserve_leading_existing_count')==1 and
                                       old and isinstance(old[0],str) and
                                       old[0].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-front-') and
                                       set(previous)<={'front','size_chart'} and
                                       previous.get('front') in (None,old[0]))
            adding_front_and_model=(set(views)=={'front','fashion_model'} and
                                    not p.get('preserve_leading_existing_count') and
                                    old and isinstance(old[0],str) and
                                    not old[0].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-front-') and
                                    set(previous)<={'size_chart'})
            if (not (preserving_existing_front or adding_front_and_model) or
                not isinstance(preserved_charts,list) or len(preserved_charts)!=2 or
                not all(isinstance(x,dict) and x.get('is_size_table') is True and old.count(x)==1 for x in preserved_charts) or
                sum(isinstance(x,dict) and x.get('is_size_table') is True for x in old)!=2 or
                '-olcu-oto-' not in str(preserved_charts[0].get('url','')) or
                not str(preserved_charts[1].get('url','')).startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-size-chart-') or
                previous.get('size_chart') not in (None,preserved_charts[1]['url'])):
                skipped[pid]='existing_chart_gallery_changed';continue
        existing_front_back=p.get('preserve_existing_front_back_for_model_and_chart')
        if existing_front_back is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            if (set(views)!={'fashion_model','size_chart'} or
                p.get('preserve_leading_existing_count')!=2 or
                not isinstance(existing_front_back,dict) or
                set(existing_front_back)!={'front','back'} or
                len(old)<2 or old[:2]!=[existing_front_back['front'],existing_front_back['back']] or
                not ((all(isinstance(x,str) and x.startswith('https://cdn.meluni.com.tr/uploads/') for x in old[:2])) or
                     (isinstance(old[0],str) and old[0].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-front-') and
                      isinstance(old[1],str) and old[1].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-back-'))) or
                set(previous)-{'front','back','size_chart'} or
                previous.get('front') not in (None,old[0]) or
                previous.get('back') not in (None,old[1]) or
                previous.get('size_chart') not in (None,(p.get('remove_verified_legacy_size_chart_records') or [{}])[0].get('url'),
                                                   *((p.get('remove_original_size_chart_urls') or [])))):
                skipped[pid]='existing_front_back_gallery_changed';continue
        existing_garments=p.get('preserve_existing_ai_garment_prefix_for_chart')
        if existing_garments is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            if (set(assets)!={'size_chart'} or
                not isinstance(existing_garments,dict) or
                list(existing_garments)!=['front','fashion_model'] or
                len(old)<2 or
                old[:2]!=[existing_garments['front'],existing_garments['fashion_model']] or
                not all(isinstance(x,str) and x.startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-') for x in old[:2]) or
                set(previous)-{'front','fashion_model','size_chart'} or
                any(previous.get(k) not in (None,u) for k,u in existing_garments.items())):
                skipped[pid]='existing_garments_changed';continue
        if p.get('replace_existing_size_chart') is not None:
            previous=doc.get('ai_images_published_assets') or {}
            if (set(assets)!={'size_chart'} or
                canon(previous)!=canon(p.get('expected_previous_ai_assets') or {}) or
                doc.get('ai_images_publication_id')!=p.get('expected_previous_publication_id') or
                previous.get('size_chart')!=p['replace_existing_size_chart'].get('url')):
                skipped[pid]='previous_chart_changed';continue
        preserved_front_for_model=p.get('preserve_existing_front_for_model')
        if preserved_front_for_model is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            if (set(assets)!={'fashion_model'} or p.get('preserve_leading_existing_count')!=1 or
                not old or old[0]!=preserved_front_for_model or
                not isinstance(preserved_front_for_model,str) or
                not preserved_front_for_model.startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-front-') or
                previous.get('front') not in (None,preserved_front_for_model)):
                skipped[pid]='existing_front_changed';continue
        preserved_front_back_for_model=p.get('preserve_existing_front_back_for_model')
        if preserved_front_back_for_model is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            if (set(assets)!={'fashion_model'} or p.get('preserve_leading_existing_count')!=2 or
                not isinstance(preserved_front_back_for_model,dict) or
                set(preserved_front_back_for_model)!={'front','back'} or
                len(old)<2 or old[:2]!=[preserved_front_back_for_model['front'],preserved_front_back_for_model['back']] or
                not all(isinstance(old[i],str) and old[i].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-{suffix}-') for i,suffix in enumerate(('front','back'))) or
                any(previous.get(k) not in (None,v) for k,v in preserved_front_back_for_model.items())):
                skipped[pid]='existing_front_back_changed';continue
        preserved_garments_for_chart=p.get('preserve_existing_front_back_model_for_chart')
        if preserved_garments_for_chart is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            if (set(assets)!={'size_chart'} or p.get('preserve_leading_existing_count')!=3 or
                not isinstance(preserved_garments_for_chart,dict) or
                set(preserved_garments_for_chart)!={'front','back','fashion_model'} or
                len(old)<3 or old[:3]!=[preserved_garments_for_chart[k] for k in ('front','back','fashion_model')] or
                not all(isinstance(old[i],str) and old[i].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-{suffix}-') for i,suffix in enumerate(('front','back','model'))) or
                any(previous.get(k) not in (None,v) for k,v in preserved_garments_for_chart.items())):
                skipped[pid]='existing_garment_gallery_changed';continue
        verified_live_chart=p.get('replace_verified_live_chart_record')
        if verified_live_chart is not None:
            old=doc.get('images') or []
            previous=doc.get('ai_images_published_assets') or {}
            chart_url=str(verified_live_chart.get('url','')) if isinstance(verified_live_chart,dict) else ''
            same_product_chart=chart_url.startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-size-chart-')
            cross_product_chart=(p.get('allow_cross_product_chart_replacement') is True and
                                 chart_url.startswith('https://cdn.meluni.com.tr/ai-products/') and
                                 '-size-chart-' in chart_url)
            if (set(assets)!={'size_chart'} or not isinstance(verified_live_chart,dict) or
                verified_live_chart.get('is_size_table') is not True or
                not (same_product_chart or cross_product_chart) or
                old.count(verified_live_chart)!=1 or
                sum(isinstance(v,dict) and v.get('is_size_table') is True for v in old)!=1 or
                previous.get('size_chart') not in (None,verified_live_chart['url'])):
                skipped[pid]='verified_live_chart_changed';continue
        eligible[pid]=doc
    if not eligible and not already: raise RuntimeError('no eligible product remains')
    if eligible:
        if not r2.is_enabled() or not r2.health_check().get('ok') or not (os.environ.get('R2_PUBLIC_URL') or '').startswith('https://'):
            raise RuntimeError('public R2 storage unavailable')
    now=datetime.now(timezone.utc).isoformat(); staged={}
    for p in products:
        pid=p['product_id']
        if pid not in eligible:continue
        staged[pid]={}
        for view in VIEWS:
            if view not in p['assets']:continue
            a=p['assets'][view];f=assets_root/a['file'];key=f"ai-products/{pid}-{ROLE[view]}-{a['sha256'][:12]}.jpg"
            data=f.read_bytes();url=r2.put_object(key,data,'image/jpeg')
            staged[pid][view]=url
            staged[pid][f'_record_{view}']={'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f'meluni:{pub}:{pid}:{view}')),'storage_path':key.rsplit('/',1)[-1],'r2_key':key,'r2_url':url,'original_filename':f.name,'content_type':'image/jpeg','size':len(data),'source':'ai_generated','product_id':pid,'pose':ROLE[view],'is_deleted':False,'created_at':now}
    if eligible:
        async with await client.start_session() as session:
            async with session.start_transaction():
                for p in products:
                    pid=p['product_id']
                    if pid not in eligible:continue
                    doc=eligible[pid];urls=staged[pid]; old=list(doc.get('images') or [])
                    prefix_count=p.get('preserve_leading_existing_count',0)
                    replacement=p.get('replace_previous_ai_assets')
                    if replacement:
                        previous=doc.get('ai_images_published_assets') or {}
                        previous_id=doc.get('ai_images_publication_id')
                        requested=p.get('expected_previous_ai_assets') or {}
                        if (previous_id!=p.get('expected_previous_publication_id') or
                            canon(previous)!=canon(requested) or
                            set(requested) not in ({'front','back','fashion_model'}, {'front','back','fashion_model','size_chart'}) or
                            len(old)<3 or old[:3]!=[requested['front'],requested['back'],requested['fashion_model']] or
                            set(v for v in VIEWS if v in urls)!=set(requested)):
                            raise RuntimeError(f'invalid previous AI gallery for replacement: {pid}')
                        new=[urls[v] for v in ('front','back','fashion_model')]+old[3:]
                    elif prefix_count:
                        incoming={v for v in VIEWS if v in urls}
                        if prefix_count not in (1,2,3) or incoming not in ({'back'},{'fashion_model'},{'back','fashion_model'},{'back','fashion_model_back'},{'fashion_model','size_chart'},{'size_chart'}) or (incoming=={'back'} and prefix_count!=1) or (incoming=={'back','fashion_model_back'} and prefix_count!=1) or (incoming=={'fashion_model','size_chart'} and (prefix_count!=2 or p.get('preserve_existing_front_back_for_model_and_chart') is None)) or (incoming=={'size_chart'} and (prefix_count!=3 or (p.get('replace_verified_live_chart_record') is None and p.get('preserve_existing_front_back_model_for_chart') is None) or not all(isinstance(old[i],str) and old[i].startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-{suffix}-') for i,suffix in enumerate(('front','back','model'))))) or len(old)<prefix_count or not all(isinstance(x,str) and x.startswith('https://cdn.meluni.com.tr/') for x in old[:prefix_count]):
                            raise RuntimeError(f'invalid preserved gallery prefix: {pid}')
                        new=old[:prefix_count]+[urls[v] for v in VIEWS if v in urls]+old[prefix_count:]
                    else:
                        new=[urls[v] for v in ('front','back','fashion_model','fashion_model_back') if v in urls]+old
                    obsolete=p.get('remove_original_size_chart_urls') or []
                    if obsolete:
                        previous_urls=set((doc.get('ai_images_published_assets') or {}).values())
                        def allowed_obsolete(x):
                            if not isinstance(x,str):return False
                            legacy_ai=(p.get('remove_verified_legacy_ai_chart_urls') is True and
                                       x.startswith('https://cdn.meluni.com.tr/ai-products/') and
                                       '-olcu-oto-' in x and x not in previous_urls and
                                       p.get('replace_existing_size_chart') is not None)
                            supplier_ai=(p.get('remove_verified_ai_hd_supplier_chart_url')==x and
                                         x.startswith(f'https://cdn.meluni.com.tr/ai-products/{pid}-hd3-') and
                                         x not in previous_urls and 'size_chart' in urls)
                            return x.startswith('https://') and x in old and (not x.startswith('https://cdn.meluni.com.tr/ai-products/') or legacy_ai or supplier_ai)
                        conflicting_chart_without_replacement=(
                            p.get('remove_verified_conflicting_source_chart_without_replacement') is True and
                            'size_chart' not in urls and
                            {v for v in VIEWS if v in urls} in ({'front','back','fashion_model'},{'front','fashion_model'}) and
                            isinstance(p.get('source_chart_conflict_reason'),str) and
                            bool(p['source_chart_conflict_reason'].strip()) and
                            all(isinstance(x,str) and x.startswith('https://modayakamoz.com/orj/') for x in obsolete))
                        if (('size_chart' not in urls and not conflicting_chart_without_replacement) or
                            len(obsolete)!=len(set(obsolete)) or not all(allowed_obsolete(x) for x in obsolete)):
                            raise RuntimeError(f'invalid original size chart removal: {pid}')
                        new=[x for x in new if x not in obsolete]
                    legacy_records=p.get('remove_verified_legacy_size_chart_records') or []
                    if legacy_records:
                        previous_urls=set((doc.get('ai_images_published_assets') or {}).values())
                        allow_new_legacy=(p.get('allow_verified_legacy_auto_chart_without_existing_ai_asset') is True and
                                          p.get('replace_existing_size_chart') is None and
                                          not (doc.get('ai_images_published_assets') or {}).get('size_chart'))
                        allow_auto_replacement=(p.get('replace_verified_legacy_auto_chart_with_new_chart') is True and
                                                'size_chart' in urls and len(legacy_records)==1 and
                                                p.get('replace_existing_size_chart') is None and
                                                all(isinstance(x,dict) and x.get('is_size_table') is True for x in legacy_records))
                        if ((p.get('replace_existing_size_chart') is None and not allow_new_legacy and not allow_auto_replacement) or
                            len(legacy_records)!=len({canon(x) for x in legacy_records}) or
                            not all(isinstance(x,dict) and x.get('is_size_table') is True and
                                    '-olcu-oto-' in str(x.get('url','')) and
                                    (x.get('url') not in previous_urls or
                                     (allow_auto_replacement and (doc.get('ai_images_published_assets') or {}).get('size_chart')==x.get('url'))) and
                                    x in old for x in legacy_records)):
                            raise RuntimeError(f'invalid legacy size chart records: {pid}')
                        new=[x for x in new if x not in legacy_records]
                    if p.get('move_existing_size_chart_last'):
                        charts=[x for x in new if isinstance(x,dict) and x.get('is_size_table') is True]
                        if len(charts)!=1 or not isinstance(old[-2],dict) or old[-2]!=charts[0]:
                            raise RuntimeError(f'unexpected existing size chart position: {pid}')
                        new=[x for x in new if x is not charts[0]]+charts
                    if 'size_chart' in urls:
                        expected_chart=p.get('replace_existing_size_chart') or p.get('replace_verified_live_chart_record')
                        if expected_chart is not None:
                            matching=[x for x in new if isinstance(x,dict) and x.get('is_size_table') is True]
                            if len(matching)!=1 or canon(matching[0])!=canon(expected_chart):
                                raise RuntimeError(f'existing size chart changed: {pid}')
                            new=[x for x in new if x is not matching[0]]
                        new.append({'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f'meluni:{pub}:{pid}:size_chart_gallery')),'url':urls['size_chart'],'is_size_table':True,'alt':'Ölçü Tablosu','created_at':now})
                    filt={'id':pid,'images':old,'stock':{'$gt':0}}
                    if doc.get('is_active') is not None:filt['is_active']=True
                    else:filt['active']=True
                    public_urls={v:urls[v] for v in VIEWS if v in urls}
                    if p.get('preserve_existing_ai_size_chart_record') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if p.get('preserve_existing_ai_size_chart_records') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if p.get('preserve_existing_front_back_for_model_and_chart') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if p.get('preserve_existing_ai_garment_prefix_for_chart') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if p.get('preserve_existing_front_for_model') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if p.get('preserve_existing_front_back_for_model') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if p.get('preserve_existing_front_back_model_for_chart') is not None:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    if (obsolete or p.get('replace_existing_size_chart') is not None or p.get('replace_verified_live_chart_record') is not None or p.get('replace_verified_legacy_auto_chart_with_new_chart') is True) and set(public_urls)=={'size_chart'}:
                        public_urls={**(doc.get('ai_images_published_assets') or {}),**public_urls}
                    res=await db.products.update_one(filt,{'$set':{'images':new,'images_custom':True,'images_custom_at':now,'ai_images_generated_at':now,'ai_images_publication_id':pub,'ai_images_published_assets':public_urls}},session=session)
                    if res.modified_count!=1:raise RuntimeError(f'concurrent gallery change: {pid}')
                    for view in VIEWS:
                        if view in urls:
                            rec=urls[f'_record_{view}'];await db.files.update_one({'r2_key':rec['r2_key']},{'$setOnInsert':rec},upsert=True,session=session)
                    await db.ai_image_jobs.update_one({'id':f'{pub}:{pid}'},{'$setOnInsert':{'id':f'{pub}:{pid}','product_id':pid,'poses':list(public_urls),'generated':public_urls,'errors':{},'model':'reviewed-product-image-draft','size':'1200x1800','publication_id':pub,'created_at':now}},upsert=True,session=session)
    done=[]
    for p in products:
        pid=p['product_id']
        if pid in skipped:continue
        doc=await db.products.find_one({'id':pid},{'_id':0,'images':1,'ai_images_publication_id':1,'ai_images_published_assets':1})
        expected=already.get(pid) or ({**(eligible[pid].get('ai_images_published_assets') or {}),**{v:staged[pid][v] for v in VIEWS if v in staged[pid]}} if ((p.get('remove_original_size_chart_urls') or p.get('replace_existing_size_chart') is not None or p.get('replace_verified_live_chart_record') is not None or p.get('replace_verified_legacy_auto_chart_with_new_chart') is True) and set(p['assets'])=={'size_chart'}) or p.get('preserve_existing_ai_size_chart_record') is not None or p.get('preserve_existing_ai_size_chart_records') is not None or p.get('preserve_existing_ai_garment_prefix_for_chart') is not None or p.get('preserve_existing_front_back_for_model_and_chart') is not None or p.get('preserve_existing_front_for_model') is not None or p.get('preserve_existing_front_back_for_model') is not None or p.get('preserve_existing_front_back_model_for_chart') is not None else {v:staged[pid][v] for v in VIEWS if v in staged[pid]})
        if not doc or doc.get('ai_images_publication_id')!=pub or doc.get('ai_images_published_assets')!=expected:
            raise RuntimeError(f'post-write verification failed: {pid}')
        done.append({'product_id':pid,'sample':p['sample'],'name':p['name'],'urls':expected,'gallery_image_count':len(doc.get('images') or [])})
    result={'status':'published_and_verified' if not skipped else 'published_partial_and_verified','publication_id':pub,'published_at_utc':now,'products':done,'skipped':[{'product_id':p['product_id'],'sample':p['sample'],'reason':skipped[p['product_id']]} for p in products if p['product_id'] in skipped]}
    result_file.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'status':result['status'],'products':len(done),'assets':sum(len(p['urls']) for p in done),'skipped':len(skipped)}))

if __name__=='__main__':
    try:asyncio.run(main(Path(sys.argv[1]),Path(sys.argv[2]),Path(sys.argv[3])))
    finally:client.close()
