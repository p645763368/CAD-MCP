"""Local, document-bound write receipts. Querying never replays an operation."""
from __future__ import annotations
from contextvars import ContextVar
from pathlib import Path
from datetime import datetime, timezone
import functools, inspect, json, os, re, threading, uuid, asyncio
from dataclasses import is_dataclass,asdict

current = ContextVar('cad_operation', default=None)
_lock = threading.RLock()
_records = {}


def identity():
    from backends import com_backend as com
    d=com._acad_doc()
    return {'document':str(d.FullName or d.Name),'name':str(d.Name),
            'saved':bool(d.Saved),'model_count':int(d.ModelSpace.Count)}


def uncertain(error):
    return any(x in str(error).lower() for x in ['timed out','timeout','状态未知','超时','uncancellable'])


def save(row):
    row['updated_at']=datetime.now(timezone.utc).isoformat()
    root=Path(os.environ.get('LOCALAPPDATA',Path.home()/'.local/share'))/'CAD-MCP/operations'
    root.mkdir(parents=True,exist_ok=True)
    with _lock:
        _records[row['operation_id']]=row
        p=root/(row['operation_id']+'.json');tmp=p.with_suffix('.tmp')
        tmp.write_text(json.dumps(row,ensure_ascii=False,default=str,indent=2),encoding='utf-8')
        os.replace(tmp,p)


def query(operation_id=None):
    root=Path(os.environ.get('LOCALAPPDATA',Path.home()/'.local/share'))/'CAD-MCP/operations'
    if operation_id:
        if not re.fullmatch('[0-9a-f]{32}',operation_id):raise ValueError('operation_id须为返回的32位标识')
        with _lock:
            if operation_id in _records:return json.loads(json.dumps(_records[operation_id],default=str))
        p=root/(operation_id+'.json')
        if not p.is_file():raise ValueError('未找到此操作记录')
        return json.loads(p.read_text(encoding='utf-8'))
    files=sorted(root.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:20] if root.exists() else []
    rows=[query(p.stem) for p in files]
    return {'operations':[{k:r.get(k) for k in ['operation_id','tool','state','document','updated_at']} for r in rows]}


def checkpoint(tool, arguments, state, result=None, error=None):
    row=current.get()
    if row is None:return
    row['steps'].append({'tool':tool,'arguments':arguments,'state':state,'result':result,'error':error})
    save(row)


def guard_document():
    row=current.get()
    if row and row.get('document'):
        from backends import com_backend as com
        d=com._acad_doc()
        if str(d.FullName or d.Name)!=row['document']:
            raise RuntimeError('活动图纸改变，停止本批次；operation_id='+row['operation_id'])


def late_result(row, result=None, error=None):
    if row is not None:
        # Completion of one abandoned COM call does not prove the whole task.
        row['late_call']={'worker_finished':True,'result':asdict(result) if is_dataclass(result) else result,'error':str(error) if error else None,
                          'requires_readback':True}
        save(row)


def install(server):
    prefixes=('entity_','polyline_','curve_','layer_','dimension_','arch_','boundary_')
    extra={'cad_batch','area_schedule','drawing_refine','drawing_flatten','drawing_clean_lines'}
    for tool in server._local_tool_components():
        card=(tool.meta or {}).get('cad',{})
        if card.get('cost')=='read' or not (tool.name.startswith(prefixes) or tool.name in extra):continue
        fn=tool.fn;signature=inspect.signature(fn)
        if str(signature.return_annotation) not in ('dict',"<class 'dict'>"):continue
        def wrap(fn,signature,name):
            @functools.wraps(fn)
            async def run(*args,**kwargs):
                bound=signature.bind_partial(*args,**kwargs);bound.apply_defaults()
                ctx=bound.arguments.get('ctx');backend=server._backend(ctx)
                if getattr(backend,'name',None)!='com' or bound.arguments.get('dry_run') is True:
                    return await fn(*args,**kwargs)
                arguments={k:v for k,v in bound.arguments.items() if k!='ctx'}
                parent=current.get()
                if parent is not None:
                    try:
                        answer=await fn(*args,**kwargs)
                        checkpoint(name,arguments,'partial' if isinstance(answer,dict) and answer.get('ok') is False else 'completed',answer)
                        return answer
                    except Exception as exc:
                        checkpoint(name,arguments,'unknown' if uncertain(exc) else 'failed',error=str(exc));raise
                row={'operation_id':uuid.uuid4().hex,'tool':name,'arguments':arguments,'state':'not_started','steps':[]}
                save(row);scope=None
                try:
                    before=await backend._run(identity);row.update(before=before,document=before['document'],state='running');save(row)
                    scope=current.set(row)
                    answer=await fn(*args,**kwargs)
                    row['result']=answer
                    row['state']=('unknown' if answer.get('state')=='unknown' else 'partial') if isinstance(answer,dict) and (answer.get('ok') is False or answer.get('errors')) else 'completed'
                    try:row['after']=await backend._run(identity)
                    except Exception as exc:row['readback_error']=str(exc)
                    row['postconditions_verified']=bool(isinstance(answer,dict) and answer.get('readback_verified'))
                    save(row)
                    if isinstance(answer,dict):answer={**answer,'operation_id':row['operation_id'],'completion_state':row['state']}
                    return answer
                except asyncio.CancelledError:
                    row['state']='unknown';row['error']='请求被取消，CAD调用可能继续；先核查此批次';save(row);raise
                except Exception as exc:
                    row['state']='unknown' if uncertain(exc) else 'failed'
                    row['error']=str(exc);save(row)
                    raise RuntimeError(str(exc)+'；operation_id='+row['operation_id']) from exc
                finally:
                    if scope is not None:current.reset(scope)
            return run
        tool.fn=wrap(fn,signature,tool.name)
