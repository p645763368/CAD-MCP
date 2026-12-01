"""Bounded model-space analysis using the existing native snapshot reader."""
from collections import Counter
import math
import time

from engineering.understand.snapshot import EntityRecord, Snapshot
from engineering.understand.labels import plain


def header():
    from backends import com_backend as com
    d = com._acad_doc()
    if not bool(d.ActiveLayout.ModelType):
        raise ValueError('快照分析需要当前模型布局；请先切换到模型')
    return {'name':str(d.Name), 'path':str(d.FullName), 'saved':bool(d.Saved),
            'count':int(d.ModelSpace.Count), 'insunits':int(d.GetVariable('INSUNITS'))}


def convert(row):
    p = row['properties'];kind = row['type']
    kind = {'POLYLINE':'LWPOLYLINE','BLOCKREFERENCE':'INSERT'}.get(kind,kind)
    base = dict(handle=row['handle'],type=kind,layer=row['layer'],space='Model')
    box = p.get('bounding_box')
    base['bbox'] = (*box['min'][:2],*box['max'][:2]) if box else None
    if kind == 'LINE':return EntityRecord(**base,points=(tuple(p['start']),tuple(p['end'])))
    if kind == 'LWPOLYLINE':
        return EntityRecord(**base,points=tuple(map(tuple,p['points'])),bulges=tuple(p['bulges']),closed=p['closed'])
    if kind in ('ARC','CIRCLE'):
        angles = (p['start_angle'],p['end_angle']) if kind=='ARC' else None
        if angles and not p.get('ccw',True):angles=angles[::-1]
        return EntityRecord(**base,points=(tuple(p['center']),),radius=p['radius'],angles=angles)
    if kind in ('TEXT','MTEXT'):
        return EntityRecord(**base,points=(tuple(p['insertion']),),text=plain(p['text']),
                            height=p.get('height',p.get('char_height')),rotation=p['rotation'])
    return EntityRecord(**base)


async def read(backend, *, detail='summary', region=None, layer_filter=None, include_blocks=False, allow_partial=False):
    if region is not None and (len(region)!=4 or not all(math.isfinite(v) for v in region)
                               or region[0]>=region[2] or region[1]>=region[3]):
        raise ValueError('region须为有限的[xmin,ymin,xmax,ymax]')
    before = await backend._run(header)
    start = time.perf_counter()
    fields = ['handle','type','layer'] if detail=='summary' else None
    params=dict(layer_filter=layer_filter,region=region,include_blocks=include_blocks,fields=fields)
    first=await backend.entity_snapshot(limit=1000,**params)
    rows=list(first['rows']);calls=1
    while len(rows)<first['total']:
        page=await backend.entity_snapshot(limit=1000,offset=len(rows),snapshot_token=first['snapshot_token'],**params)
        if not page['rows']:raise RuntimeError('快照分页未前进；停止读取')
        rows.extend(page['rows']);calls+=1
    errors=list(first['errors']);notes=Counter();records=[]
    if detail=='full':
        # Supplement only unsupported root records and INSERT attributes.
        # Ordinary lines/arcs/polylines never cross COM one property at a time.
        fallback={r['handle'] for r in rows if r['type']=='BLOCKREFERENCE' and '/' not in r['handle']}
        if not include_blocks:
            fallback.update(e['path'] for e in errors if '/' not in e['path'])
        if len(fallback)>500:
            raise ValueError('完整分析需要补读超过500个复杂对象；请用summary或缩小图层/区域')
        supplemental={}
        if fallback:
            def supplement():
                from backends import com_backend as com
                from engineering.understand.com_snapshot import record
                d=com._acad_doc();out={};fail=[]
                for handle in sorted(fallback):
                    try:out[handle]=record(d.HandleToObject(handle),'Model',com,notes)
                    except Exception as exc:fail.append({'path':handle,'reason':str(exc)})
                return out,fail
            supplemental,failed=await backend._run(supplement)
            errors=[e for e in errors if e['path'] not in supplemental]
            errors.extend(e for e in failed if e['path'] not in {x['path'] for x in errors})
        for row in rows:
            if row['handle'] in supplemental:continue
            try:records.append(convert(row))
            except Exception as exc:errors.append({'path':row['handle'],'reason':str(exc)})
        records.extend(supplemental.values())
    # Verify cached revision after paging and any supplemental reads.
    await backend.entity_snapshot(limit=1,snapshot_token=first['snapshot_token'],**params);calls+=1
    after=await backend._run(header)
    if after!=before:raise RuntimeError('图纸状态在读取期间改变；请重新读取')
    meta={'mode':'native_snapshot','detail':detail,'scope':{'layout':'Model','region':region,
          'layer_filter':layer_filter,'include_blocks':include_blocks},'complete':not errors,
          'errors':errors,'snapshot_calls':calls,'read_seconds':time.perf_counter()-start,
          'build_ms':first.get('build_ms'),'limitations':dict(notes),'document':before['name']}
    if errors and not allow_partial:
        raise ValueError('读取不完整；请缩小范围或allow_partial=true查看遗漏: '+str(errors[:10]))
    if detail=='summary':
        from project_fixes import UNITS
        units=UNITS.get(before['insunits'])
        return {'source':'live-com:'+before['name'],'entities':len(rows),'saved':before['saved'],
                'units':{'insunits':before['insunits'],'declared':units[0] if units else 'unknown',
                         'mm_per_unit':units[1] if units else None,'inferred':False},
                'layers':[{'name':k,'entities':v} for k,v in sorted(Counter(r['layer'] for r in rows).items())],
                'entity_types':dict(Counter(r['type'] for r in rows)),
                'read_metadata':meta,'analysis_skipped':['room_faces','area','unit_inference','paper_layouts'],
                'next_step':'按图层/区域调用entity_list读取几何；需要房间和几何分布分析时选择detail=full。'}
    layers={r.layer:{} for r in records}
    return Snapshot('live-com:'+before['name'],before['insunits'],None,None,layers,('Model',),tuple(records),meta)
