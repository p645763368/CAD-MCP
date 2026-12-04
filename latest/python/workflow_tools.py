"""Architectural task entry points built on the existing reader and native bridge."""
from __future__ import annotations
from typing import Annotated, Literal
import hashlib,hmac,json,secrets,math
from fastmcp import Context
from engineering import workflow_geometry as g
from project_fixes import dispatch,required_context

_SECRET=secrets.token_bytes(32)
def sign(scene,plan):return hmac.new(_SECRET,json.dumps([scene['identity'],plan],sort_keys=True,ensure_ascii=True,allow_nan=False).encode(),hashlib.sha256).hexdigest()


async def scene(b,handles=None,region=None,layers=None,frame_handle=None,include_blocks=True):
    if not hasattr(b,'entity_snapshot'):raise ValueError('需要AutoCAD 2026 COM及V5原生模块')
    if frame_handle:
        if region is not None or handles:raise ValueError('frame_handle与region/handles二选一')
        info=await b.entity_get(frame_handle);box=info.properties.get('bounding_box')
        if not box:raise ValueError('选框没有可读包围盒')
        region=[*box['min'][:2],*box['max'][:2]]
    if not handles and region is None:raise ValueError('请指定region、frame_handle或handles，避免无范围扫描')
    if region is not None and (len(region)!=4 or not all(math.isfinite(v) for v in region) or region[0]>=region[2] or region[1]>=region[3]):raise ValueError('region格式为[xmin,ymin,xmax,ymax]')
    unit=await b._run(required_context)
    params=dict(region=region,include_blocks=include_blocks,limit=1000)
    first=await b.entity_snapshot(**params);rows=list(first['rows'])
    while len(rows)<first['total']:
        if len(rows)>=20000:raise ValueError('超过20000个图元，请缩小选区')
        page=await b.entity_snapshot(**params,offset=len(rows),snapshot_token=first['snapshot_token'])
        if not page['rows']:raise ValueError('分页未前进')
        rows.extend(page['rows'])
    chosen=set(h.upper() for h in handles or [])
    if chosen:rows=[r for r in rows if r['handle'].split('/')[0].upper() in chosen]
    if layers:rows=[r for r in rows if r['layer'].casefold() in {x.casefold() for x in layers}]
    if frame_handle:rows=[r for r in rows if r['handle']!=frame_handle]
    errors=[e for e in first['errors'] if not chosen or e['path'].split('/')[0].upper() in chosen]
    await b.entity_snapshot(**{**params,'limit':1},snapshot_token=first['snapshot_token'])
    after=await b._run(required_context)
    if after['document']!=unit['document'] or after['mm_per_unit']!=unit['mm_per_unit']:
        raise ValueError('读取期间图纸或单位改变；请重新预览')
    stamp=await b._run(dispatch,'inspect',handles=[])
    identity={'session':stamp['session'],'document':unit['document'],'mm_per_unit':unit['mm_per_unit'],'rows':rows,'errors':errors}
    return {'rows':rows,'errors':errors,'snapshot_token':first['snapshot_token'],'identity':identity,'unit_context':unit}


def output_layer_state(name):
    from backends import com_backend as com
    layers=com._acad_doc().Layers
    for i in range(int(layers.Count)):
        layer=layers.Item(i)
        if str(layer.Name).casefold()==name.casefold():return {'exists':True,'locked':bool(layer.Lock)}
    return {'exists':False,'locked':False}


def register(s):
    def tool(name,summary,risk,aliases):
        def decorate(fn):
            s.mcp.tool(name=name,description=summary+'。\n'+(fn.__doc__ or ''),
                annotations={'readOnlyHint':risk=='read','destructiveHint':risk=='destructive','idempotentHint':risk=='read'},
                meta={'cad':{'summary':summary,'limits':fn.__doc__ or '', 'risk':risk,'cost':'read' if risk=='read' else 'mutate' if risk=='write' else 'destructive','zh_aliases':aliases,'catalog_revision':'2026-12-04.workflow1'}},tags={'arch'})(fn)
            return fn
        return decorate

    @tool('operation_status','查询写入批次记录及当前对象状态','read',['超时核查','修改到哪一步','操作记录','批次状态'])
    async def operation_status(operation_id:Annotated[str|None,'写入返回的operation_id；null列出最近20项']=None,verify:Annotated[bool,'true在记录所指图纸当前活动时只读核查对象；绝不重放操作']=False,ctx:Context=None)->dict:
        """记录保存在本机，含完成/部分完成/失败/未知及逐步结果。completed只说明调用结束，postconditions_verified另示几何校验。未知操作须核查，不能自动重试。MCP重启后仍可读记录；旧COM调用是否结束仅原进程能报告。"""
        from backends.operation_log import query,identity
        row=query(operation_id)
        if not verify or not operation_id:return row
        b=s._backend(ctx);now=await b._run(identity)
        if now['document']!=row.get('document'):return {**row,'verification':{'performed':False,'reason':'请先激活记录中的图纸；未切换文档'}}
        hs=set()
        def collect(value):
            if isinstance(value,dict):
                for k,v in value.items():
                    if k in ('handle','source_handle') and isinstance(v,str) and '/' not in v:hs.add(v)
                    elif k in ('handles','created','modified','deleted') and isinstance(v,list):hs.update(h for h in v if isinstance(h,str) and '/' not in h)
                    elif k not in ('preview_entities',):collect(v)
            elif isinstance(value,list):
                for x in value:collect(x)
        collect(row)
        checked=await b._run(dispatch,'inspect',handles=sorted(hs)) if hs else {'rows':[],'missing':[]}
        return {**row,'verification':{'performed':True,'current_document':now,'objects':checked,'replayed':False,'note':'对象现状用于核对；不会把未知批次自动改为成功。'}}

    @tool('boundary_workflow','从选区提取线弧闭环、预览偏移并生成计量PL','write',['选区轮廓','框选外墙','轮廓预览','外墙面积边界','内院轮廓'])
    async def boundary_workflow(handles:Annotated[list[str]|None,'明确参与拼接的源句柄；与frame_handle二选一']=None,region:Annotated[list[float]|None,'WCS范围[xmin,ymin,xmax,ymax]']=None,layers:Annotated[list[str]|None,'参与识别的图层精确名称；框选时建议指定墙线层']=None,frame_handle:Annotated[str|None,'已有框线句柄，只作为读取范围，不作为建筑轮廓']=None,include_blocks:Annotated[bool,'只读展开静态块；嵌套来源只用于追溯']=True,tolerance_mm:Annotated[float,'端点拼接容差毫米；容差内归并会列出位移']=.01,offset_mm:Annotated[float,'外环偏移毫米；0保留原边界，非负']=0,direction:Literal['outward','inward']='outward',offset_inner:Annotated[bool,'true时内环反向偏移；false保持内环原位']=False,selected_candidates:Annotated[list[int]|None,'执行哪些候选编号；存在断口/未读对象时必须显式选择']=None,layer:Annotated[str,'输出独立图层；须在预览前创建']='A-AREA-BOUNDARY',include_context:Annotated[bool,'返回选区原始图元供进一步分析']=False,dry_run:bool=True,expected_token:str|None=None,ctx:Context=None)->dict:
        """只识别端点能组成简单闭环的LINE/ARC/CIRCLE/二维多段线，保留圆弧；多路交点、自交、超容差断口列为问题，不自动补墙或推断用途。返回环的包含关系、来源句柄、文字和单位；内环仅为几何关系，不自动认定为庭院。偏移/面积由CAD原生临时几何计算，预览不写图。执行须相同参数及preview_token；原生事务写入并保留源图，不保存。"""
        b=s._backend(ctx);read=await scene(b,handles,region,layers,frame_handle,include_blocks);mm=read['unit_context']['mm_per_unit']
        if not math.isfinite(offset_mm) or offset_mm<0:raise ValueError('offset_mm须为非负有限数')
        plan=g.contours(read['rows'],tolerance_mm/mm);ids=selected_candidates if selected_candidates is not None else list(range(len(plan['candidates'])))
        if len(set(ids))!=len(ids) or any(i<0 or i>=len(plan['candidates']) for i in ids):raise ValueError('候选编号无效')
        loops=[]
        for i in ids:
            row=plan['candidates'][i];distance=offset_mm/mm if row['role']=='outer' or offset_inner else 0
            side=direction if row['role']=='outer' else 'inward' if direction=='outward' else 'outward'
            actual=await b._run(dispatch,'curve_preview',boundary=row['boundary'],boundary_bulges=row['boundary_bulges'],distance=distance,direction=side)
            row['preview_curves']=actual['curves']
            for curve in actual['curves']:loops.append({'boundary':[p[:2] for p in curve['points']],'boundary_bulges':curve['bulges'],'candidate_id':i,'role':row['role'],'area_m2':curve['area']*mm*mm/1e6})
        layer_state=await b._run(output_layer_state,layer)
        proposal={'layer_state':layer_state,'plan':plan,'loops':loops,'layer':layer,'offset_mm':offset_mm,'direction':direction,'offset_inner':offset_inner,'selected_candidates':selected_candidates}
        key=sign(read,proposal);complete=plan['complete'] and not read['errors'];can=bool(loops) and (complete or selected_candidates is not None) and layer_state['exists'] and not layer_state['locked']
        result={'ok':True,'dry_run':dry_run,'can_apply':can,'preview_token':key,'unit_context':read['unit_context'],'complete':complete,'read_errors':read['errors'],'output_layer':layer_state,'preparations':[] if layer_state['exists'] else [{'tool':'layer_create','arguments':{'name':layer}}],**plan,'loops':loops,'texts':[r for r in read['rows'] if r['type'] in ('TEXT','MTEXT')]}
        if include_context:result['context_entities']=read['rows']
        if dry_run:return result
        if not can or not expected_token or not hmac.compare_digest(key,expected_token):raise ValueError('预览已改变或存在未确认问题；未写入')
        result.update(await b._run(dispatch,'boundary_apply',snapshot_token=read['snapshot_token'],loops=loops,layer=layer));return result

    @tool('door_line_detect','按预选示例查找开门短线并给出识别依据','read',['按示例找门','开门短线识别','门线候选'])
    async def door_line_detect(sample_handles:list[str],wall_layers:list[str],region:list[float]|None=None,frame_handle:str|None=None,include_blocks:bool=True,length_tolerance:float=.2,angle_tolerance_deg:float=15,room_distance_mm:float=5000,single_room_keywords:list[str]|None=None,ctx:Context=None)->dict:
        """只读匹配直线长度、穿墙关系和近垂直方向；弧墙按局部切线判断。返回候选、附近文字及存疑项，不直接改层。文字只提供single分类线索，不能证明门属于房间或区分入口/内部门；用途须按用户规则确认。块内路径只读。"""
        if not wall_layers or not 0<=length_tolerance<=1 or not 0<angle_tolerance_deg<45 or room_distance_mm<=0:raise ValueError('请提供墙图层和合理容差')
        read=await scene(s._backend(ctx),region=region,frame_handle=frame_handle,include_blocks=include_blocks)
        result=g.detect_doors(read['rows'],sample_handles,wall_layers,length_tolerance,angle_tolerance_deg,room_distance_mm/read['unit_context']['mm_per_unit'],single_room_keywords)
        return {'ok':True,'complete':not read['errors'],'read_errors':read['errors'],'unit_context':read['unit_context'],**result}

    @tool('drawing_clean_lines','预览并清理同层直线的完全或局部重叠','destructive',['局部重线','墙线重叠清理','部分重叠线'])
    async def drawing_clean_lines(handles:list[str]|None=None,region:list[float]|None=None,layers:list[str]|None=None,frame_handle:str|None=None,tolerance_mm:float=.001,dry_run:bool=True,expected_token:str|None=None,ctx:Context=None)->dict:
        """仅处理模型空间的根LINE，按同层、颜色、线型、标高分组；不改跨层共线、圆弧、多段线或块定义。完全覆盖删除，局部覆盖保留未覆盖区间并保留源属性。preview_token绑定源图元，执行为原生事务；不保存。跳过项明确列出。"""
        b=s._backend(ctx);read=await scene(b,handles,region,layers,frame_handle,False)
        if not math.isfinite(tolerance_mm) or tolerance_mm<=0:raise ValueError('容差须为正有限数')
        root_lines=[r for r in read['rows'] if r['type']=='LINE' and '/' not in r['handle']]
        if len(root_lines)>2000:raise ValueError('单次清理最多2000条根直线，请缩小范围')
        def styles():
            from backends import com_backend as com
            doc=com._acad_doc();values={}
            for row in root_lines:
                e=com._com_unnarrow(doc.HandleToObject(row['handle']))
                values[row['handle']]=[int(e.Lineweight),float(e.LinetypeScale),str(e.PlotStyleName)]
            return values
        extra=await b._run(styles)
        for row in root_lines:row['properties']['display_style']=extra[row['handle']]
        plan=g.clean_lines(read['rows'],tolerance_mm/read['unit_context']['mm_per_unit']);key=sign(read,plan)
        result={'ok':True,'dry_run':dry_run,'preview_token':key,'can_apply':not read['errors'],'read_errors':read['errors'],**plan}
        if dry_run:return result
        if read['errors'] or not expected_token or not hmac.compare_digest(key,expected_token):raise ValueError('预览已改变/不完整；未执行')
        result.update(await b._run(dispatch,'clean_lines',snapshot_token=read['snapshot_token'],updates=plan['updates']));return result

    @tool('drawing_flatten','预览并将支持图元的Z坐标及可选厚度归零','destructive',['Z轴归零','全图压平','图元标高归零'])
    async def drawing_flatten(handles:list[str]|None=None,scope:Literal['model','all']='model',include_block_definitions:bool=False,zero_thickness:bool=True,allow_partial:bool=False,dry_run:bool=True,expected_token:str|None=None,ctx:Context=None)->dict:
        """支持直线、平行XY的轻量多段线/圆/弧/文字/块参照，以及点和三维多段线；保留XY，不修正法向。scope=all含布局。共享块定义默认不处理；显式启用会影响该定义的所有实例。外参定义内容不修改；宿主图中的块参照（含外参参照）只处理插入点，未处理的块内几何不保证归零；倾斜平面和未支持类型列明，默认阻止执行，allow_partial才执行支持部分。Z和厚度已为0时不修改。预览与执行须同一状态和token，原生事务，不保存。"""
        return await s._backend(ctx)._run(dispatch,'flatten',handles=handles,scope=scope,include_block_definitions=include_block_definitions,zero_thickness=zero_thickness,allow_partial=allow_partial,dry_run=dry_run,expected_token=expected_token)
