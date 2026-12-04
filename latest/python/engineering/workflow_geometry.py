"""Bounded, inspectable 2D plans. No CAD writes and no inferred room usage."""
import math,re
from collections import defaultdict
from statistics import median
from shapely.geometry import Polygon, LineString, Point
from backends.offset_geometry import arc_points


def sample(points,bulges,closed=True,tolerance=1e-5):
    from ezdxf.math import bulge_to_arc
    out=[]
    for i in range(len(points) if closed else len(points)-1):
        a,b=points[i][:2],points[(i+1)%len(points)][:2];u=bulges[i] if i<len(bulges) else 0
        if abs(u)<1e-12:out.append(a)
        else:
            c,_,_,radius=bulge_to_arc(a,b,u)
            out.extend(arc_points(c,radius,math.atan2(a[1]-c.y,a[0]-c.x),4*math.atan(u),tolerance)[:-1])
    if not closed:out.append(points[-1][:2])
    return out


def edges(rows):
    out=[];ignored=[]
    for r in rows:
        p=r['properties'];t=r['type'];h=r['handle']
        if t=='LINE':
            if abs(p.get('start_z',0))>1e-9 or abs(p.get('end_z',0))>1e-9:ignored.append({'handle':h,'reason':'nonzero_z'});continue
            out.append((p['start'],p['end'],0.,h))
        elif t in ('POLYLINE','LWPOLYLINE'):
            if abs(p.get('elevation',0))>1e-9:ignored.append({'handle':h,'reason':'nonzero_z'});continue
            pts=p['points'];bs=p.get('bulges',[0]*len(pts))
            out.extend((pts[i],pts[(i+1)%len(pts)],bs[i],h) for i in range(len(pts) if p.get('closed') else len(pts)-1))
        elif t in ('ARC','CIRCLE'):
            if abs(p.get('elevation',0))>1e-9:ignored.append({'handle':h,'reason':'nonzero_z'});continue
            c=p['center'];radius=p['radius']
            if t=='CIRCLE':
                a=[c[0]-radius,c[1]];b=[c[0]+radius,c[1]];out.extend([(a,b,1.,h),(b,a,1.,h)])
            else:
                a=p['start_point'];b=p['end_point'];start=math.atan2(a[1]-c[1],a[0]-c[0]);end=math.atan2(b[1]-c[1],b[0]-c[0])
                sweep=(end-start)%math.tau if p.get('ccw',True) else -((start-end)%math.tau)
                out.append((a,b,math.tan(sweep/4),h))
        elif t in ('BLOCKREFERENCE','INSERT'):ignored.append({'handle':h,'reason':'block_not_expanded'})
    return out,ignored


def contours(rows,tolerance):
    if not math.isfinite(tolerance) or tolerance<=0:raise ValueError('容差须为正有限数')
    segments,ignored=edges(rows)
    if len(segments)>20000:raise ValueError('边数超过20000，请缩小选区')
    nodes=[];buckets=defaultdict(list);adj=defaultdict(list);es=[];seen=set();duplicates=[];snapped=[]
    def node(p):
        key=(math.floor(p[0]/tolerance),math.floor(p[1]/tolerance))
        for dx in [-1,0,1]:
            for dy in [-1,0,1]:
                for i in buckets[(key[0]+dx,key[1]+dy)]:
                    if math.dist(p[:2],nodes[i])<=tolerance:
                        if math.dist(p[:2],nodes[i])>1e-12:snapped.append({'from':p[:2],'to':nodes[i]})
                        return i
        i=len(nodes);nodes.append(list(p[:2]));buckets[key].append(i);return i
    for a,b,u,h in segments:
        i,j=node(a),node(b)
        if i==j:ignored.append({'handle':h,'reason':'zero_length'});continue
        key=(min(i,j),max(i,j),round(u if i<j else -u,12))
        if key in seen:duplicates.append(h);continue
        seen.add(key);idx=len(es);es.append((i,j,u,h));adj[i].append(idx);adj[j].append(idx)
    visited=set();loops=[];problems=[]
    for root in range(len(es)):
        if root in visited:continue
        component=set();stack=[root];vertices=set()
        while stack:
            k=stack.pop()
            if k in component:continue
            component.add(k);i,j,_,_=es[k];vertices.update([i,j]);stack.extend(adj[i]+adj[j])
        visited.update(component)
        bad=[v for v in vertices if len(adj[v])!=2]
        if bad:
            problems.append({'sources':sorted({es[k][3] for k in component}),'nodes':[{'point':nodes[v],'degree':len(adj[v])} for v in bad]});continue
        start=es[root][0];here=start;previous=None;points=[];bulges=[];sources=[]
        for _ in range(len(component)):
            k=next(k for k in adj[here] if k!=previous);a,b,u,h=es[k]
            points.append(nodes[here]);bulges.append(u if a==here else -u);sources.append(h);here=b if a==here else a;previous=k
        if here!=start:raise ValueError('候选未闭合')
        polygon=Polygon(sample(points,bulges,tolerance=tolerance))
        if not polygon.is_valid or polygon.area<=tolerance*tolerance:
            problems.append({'sources':sources,'reason':'self_intersection_or_zero_area'});continue
        loops.append({'boundary':points,'boundary_bulges':bulges,'sources':sorted(set(sources)),'_shape':polygon})
    for i,r in enumerate(loops):
        parents=[j for j,p in enumerate(loops) if p['_shape'].area>r['_shape'].area and p['_shape'].covers(r['_shape'])]
        r.update(id=i,parent=min(parents,key=lambda j:loops[j]['_shape'].area) if parents else None,depth=len(parents),role='outer' if len(parents)%2==0 else 'inner',candidate_only=True)
    for r in loops:r.pop('_shape')
    return {'candidates':loops,'gaps_or_junctions':problems,'ignored':ignored,'duplicate_edges':sorted(set(duplicates)),'snapped_endpoints':snapped,'complete':not problems and not ignored}


def clean_lines(rows,tolerance):
    groups=defaultdict(list);skipped=[]
    for r in rows:
        p=r['properties']
        if r['type']!='LINE' or '/' in r['handle']:skipped.append(r['handle']);continue
        a,b=p['start'],p['end'];length=math.dist(a,b)
        if length<=tolerance:skipped.append(r['handle']);continue
        z=p.get('start_z',0)
        if abs(z-p.get('end_z',0))>tolerance:skipped.append(r['handle']);continue
        u=[(b[i]-a[i])/length for i in range(2)]
        if u[0]<-1e-10 or abs(u[0])<=1e-10 and u[1]<0:u=[-x for x in u]
        n=[-u[1],u[0]];c=sum(n[i]*a[i] for i in range(2));lo,hi=sorted(sum(u[i]*v[i] for i in range(2)) for v in [a,b])
        key=(r['layer'],r.get('color'),r.get('linetype'),p.get('thickness',0),tuple(p.get('normal',[0,0,1])),tuple(p.get('display_style',[])),round(u[0],8),round(u[1],8),round(c/tolerance),round(z/tolerance))
        groups[key].append((hi-lo,lo,hi,u,n,c,z,r))
    updates=[]
    for group in groups.values():
        kept=[]
        for _,lo,hi,u,n,c,z,r in sorted(group,key=lambda x:(-x[0],x[-1]['handle'])):
            remaining=[(lo,hi)]
            for a,b in kept:
                next_=[]
                for l,h in remaining:
                    if b<=l+tolerance or a>=h-tolerance:next_.append((l,h));continue
                    if a-l>tolerance:next_.append((l,min(a,h)))
                    if h-b>tolerance:next_.append((max(l,b),h))
                remaining=next_
            if sum(h-l for l,h in remaining)<hi-lo-tolerance:
                updates.append({'handle':r['handle'],'segments':[[[u[0]*v+n[0]*c,u[1]*v+n[1]*c,z] for v in [l,h]] for l,h in remaining]})
            kept.extend(remaining)
    return {'updates':updates,'delete_count':sum(not x['segments'] for x in updates),'trim_count':sum(bool(x['segments']) for x in updates),'skipped':skipped,'cross_layer_changes':False}


def detect_doors(rows,sample_handles,wall_layers,length_tolerance=.2,angle_tolerance=15,room_distance=5,single_keywords=None):
    by={r['handle']:r for r in rows};samples=[by[h] for h in sample_handles]
    if not samples or any(r['type']!='LINE' for r in samples):raise ValueError('示例须为选区内直线')
    lengths=[math.dist(r['properties']['start'],r['properties']['end']) for r in samples]
    lo,hi=min(lengths)*(1-length_tolerance),max(lengths)*(1+length_tolerance)
    wall_edges,_=edges([r for r in rows if r['layer'] in wall_layers]);walls=[]
    for a,b,u,h in wall_edges:
        pts=sample([a,b],[u,0],False) if u else [a,b]
        walls.append((LineString(pts),h))
    texts=[r for r in rows if r['type'] in ('TEXT','MTEXT')]
    matches=[];uncertain_rows=[]
    for r in rows:
        if r['type']!='LINE':continue
        p=r['properties'];line=LineString([p['start'],p['end']]);length=line.length
        if not lo<=length<=hi:continue
        proofs=[]
        for wall,h in walls:
            if not line.intersects(wall):continue
            point=wall.interpolate(wall.project(line.centroid));at=wall.project(point);delta=min(.01,wall.length/10)
            a=wall.interpolate(max(0,at-delta));b=wall.interpolate(min(wall.length,at+delta));u=[p['end'][i]-p['start'][i] for i in range(2)];v=[b.x-a.x,b.y-a.y]
            denom=math.hypot(*u)*math.hypot(*v)
            if denom and abs(sum(x*y for x,y in zip(u,v))/denom)<=math.sin(math.radians(angle_tolerance)):proofs.append(h)
        if not proofs:continue
        nearby=[]
        for text in texts:
            q=text['properties'];d=line.distance(Point(q['insertion']))
            if d<=room_distance:nearby.append({'handle':text['handle'],'text':q.get('text',''),'distance':d})
        nearby.sort(key=lambda x:x['distance'])
        hints=[x['text'] for x in nearby if any((re.search(r'(?<![A-Za-z0-9])'+re.escape(word.rstrip('.'))+r'\.?(?![A-Za-z0-9])',x['text'],re.I) if word.isascii() else word in x['text']) for word in single_keywords or [])]
        row={'handle':r['handle'],'length':length,'wall_sources':proofs,'nearby_text':nearby[:5],
             'classification_hint':'single' if hints else None,'classification_confirmed':False,'read_only_path':'/' in r['handle'],
             'reason':'长度接近示例，穿过墙线且接近垂直；用途仍须按房间规则确认'}
        matches.append(row)
        if row['read_only_path'] or not hints:uncertain_rows.append(r['handle'])
    return {'matches':matches,'uncertain_handles':uncertain_rows,'sample_count':len(samples),'samples_matched':[h for h in sample_handles if any(x['handle']==h for x in matches)],'classification_automatic':False}
