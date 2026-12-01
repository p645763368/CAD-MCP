import math
import re
import unittest
from unittest.mock import Mock
from unittest.mock import AsyncMock, patch

from backends.lisp_transport import run_lisp
from backends.offset_geometry import offset


class LispDoc:
    FullName = 'isolated.dwg'
    def __init__(self, response='OK|nil'):
        self.value = 'PREVIOUS_ENTITY_LIST'
        self.response = response
        self.sent = 0
    def GetVariable(self, name):
        return 0 if name == 'CMDACTIVE' else self.value
    def SetVariable(self, name, value):
        self.value = value
    def SendCommand(self, command):
        self.sent += 1
        request = re.search(r'CADMCP_([0-9a-f]{32})\|', command).group(1)
        if self.response is None:
            self.value = 'PREVIOUS_ENTITY_LIST'
        else:
            self.value = 'CADMCP_' + request + '|' + self.response + '|END_' + request


class LispResults(unittest.TestCase):
    def test_malformed_expression_is_not_sent(self):
        for expression in ['(', ')(', '"unterminated']:
            d=LispDoc()
            with self.assertRaises(ValueError):run_lisp(d,expression,lambda:d)
            self.assertEqual(d.sent,0)
    def test_old_result_cannot_be_reported_as_success(self):
        d = LispDoc(None)
        with self.assertRaisesRegex(RuntimeError, '状态未知'):
            run_lisp(d, '(/ 1 0)', lambda:d, timeout_s=.001)
        self.assertEqual(d.value, 'PREVIOUS_ENTITY_LIST')
        self.assertEqual(d.sent, 1)
    def test_execution_error_is_distinct_from_nil(self):
        d = LispDoc('ERROR|divide by zero')
        with self.assertRaisesRegex(RuntimeError, 'divide by zero'):
            run_lisp(d, '(/ 1 0)', lambda:d)
        self.assertEqual(d.value, 'PREVIOUS_ENTITY_LIST')
        d.response = 'OK|nil'
        result = run_lisp(d, 'nil', lambda:d)
        self.assertEqual(result['result'], 'nil')
        self.assertTrue(result['verified'])
    def test_requests_have_distinct_ids_and_restore_channel(self):
        d = LispDoc('OK|"中文"')
        a = run_lisp(d, '"中文"', lambda:d)
        b = run_lisp(d, '"中文"', lambda:d)
        self.assertNotEqual(a['request_id'], b['request_id'])
        self.assertEqual(a['result'], '"中文"')
        self.assertEqual(d.value, 'PREVIOUS_ENTITY_LIST')
    def test_document_switch_is_not_success(self):
        d = LispDoc();other = Mock(FullName='other.dwg')
        with self.assertRaisesRegex(RuntimeError, '活动图纸改变'):
            run_lisp(d, 'nil', lambda:other)
        self.assertEqual(d.value, 'PREVIOUS_ENTITY_LIST')
    def test_busy_document_is_not_dispatched(self):
        d = LispDoc();d.GetVariable=lambda key:1
        with self.assertRaisesRegex(RuntimeError, '尚未派发'):
            run_lisp(d, 'nil', lambda:d)
        self.assertEqual(d.sent, 0)


class Poly:
    ObjectName='AcDbPolyline'
    Normal=(0,0,1)
    Elevation=0
    Closed=True
    def __init__(self, name, points):
        self.Handle=name
        self.Coordinates=tuple(v for p in points for v in p)
        self.deleted=False
    def GetBulge(self,index):return 0
    def Delete(self):self.deleted=True


def info(e):return {'handle':e.Handle, 'type':'LWPOLYLINE', 'properties':{}}
def rectangle(name,x0,y0,x1,y1):return Poly(name,[(x0,y0),(x1,y0),(x1,y1),(x0,y1)])


class OffsetResults(unittest.TestCase):
    def call(self,source,d=1,**kw):
        return offset(Mock(HandleToObject=lambda h:source),'SRC',d,
                      kw.get('x'),kw.get('y'),kw.get('direction','signed'),info)
    def test_all_native_branches_are_preserved(self):
        a=rectangle('A',0,0,2,2);b=rectangle('B',3,0,5,2)
        source=Mock(Offset=lambda distance:[a,b])
        result=self.call(source)
        self.assertEqual(result['handles'],['A','B'])
        self.assertIsNone(result['handle'])
        self.assertFalse(a.deleted or b.deleted)
        self.assertTrue(result['split'])
    def test_outward_verified_independently_of_vertex_order_and_sign(self):
        for reverse in (False,True):
            source=rectangle('SRC',0,0,10,10)
            if reverse:
                source.Coordinates=tuple(v for p in [(0,10),(10,10),(10,0),(0,0)] for v in p)
            inner=rectangle('I',1,1,9,9);outer=rectangle('O',-1,-1,11,11)
            source.Offset=lambda d:[inner] if d>0 else [outer]
            result=self.call(source,direction='outward')
            self.assertEqual(result['handle'],'O')
            self.assertTrue(result['direction_verified'])
            self.assertTrue(inner.deleted)
            self.assertFalse(outer.deleted)
    def test_split_inward_keeps_both_disjoint_regions(self):
        source=Poly('SRC',[(0,0),(4,0),(4,1.5),(6,1.5),(6,0),(10,0),(10,4),(6,4),(6,2.5),(4,2.5),(4,4),(0,4)])
        a=rectangle('A',1,1,3,3);b=rectangle('B',7,1,9,3)
        source.Offset=lambda d:[a,b]
        result=self.call(source,direction='inward')
        self.assertEqual(result['count'],2)
        self.assertFalse(a.deleted or b.deleted)
    def test_closed_side_point_uses_containment(self):
        source=rectangle('SRC',0,0,10,10)
        inner=rectangle('I',1,1,9,9);outer=rectangle('O',-1,-1,11,11)
        source.Offset=lambda d:[outer] if d>0 else [inner]
        result=self.call(source,x=5,y=5)
        self.assertEqual(result['handle'],'I')
        self.assertTrue(outer.deleted)
    def test_ambiguous_side_and_invalid_inputs_create_nothing(self):
        source=rectangle('SRC',0,0,10,10);source.Offset=Mock()
        for kwargs in [dict(d=0),dict(d=math.nan),dict(d=-1,direction='outward'),
                       dict(x=1),dict(x=0,y=2),dict(direction='outward',x=20,y=20)]:
            with self.assertRaises(ValueError):self.call(source,**kwargs)
        source.Offset.assert_not_called()
    def test_rejected_candidates_are_all_cleaned(self):
        source=rectangle('SRC',0,0,10,10)
        a=rectangle('A',20,20,30,30);b=rectangle('B',30,30,40,40)
        source.Offset=lambda d:[a] if d>0 else [b]
        with self.assertRaises(ValueError):self.call(source,direction='inward')
        self.assertTrue(a.deleted and b.deleted)


class FastRead(unittest.IsolatedAsyncioTestCase):
    async def test_summary_pages_and_checks_revision_without_geometry(self):
        from engineering.understand import fast_read
        rows=[{'handle':str(i),'type':'LINE','layer':'WALL'} for i in range(2001)]
        b=Mock();b._run=AsyncMock(return_value={'name':'x.dwg','path':'','saved':True,'count':2001,'insunits':6})
        async def page(**kwargs):
            self.assertEqual(kwargs['fields'],['handle','type','layer'])
            n=kwargs.get('offset',0)
            return {'rows':rows[n:n+kwargs['limit']],'total':2001,'errors':[],'snapshot_token':'one'}
        b.entity_snapshot=AsyncMock(side_effect=page)
        result=await fast_read.read(b)
        self.assertEqual(result['entities'],2001)
        self.assertEqual(result['read_metadata']['snapshot_calls'],4)
        self.assertFalse(result['units']['inferred'])
        self.assertEqual(b.entity_snapshot.call_args.kwargs['snapshot_token'],'one')
    async def test_partial_read_requires_explicit_opt_in(self):
        from engineering.understand import fast_read
        b=Mock();b._run=AsyncMock(return_value={'name':'x','saved':True,'insunits':6})
        b.entity_snapshot=AsyncMock(return_value={'rows':[],'total':0,'snapshot_token':'one','errors':[{'path':'A','reason':'unsupported'}]})
        with self.assertRaisesRegex(ValueError,'读取不完整'):await fast_read.read(b)
        r=await fast_read.read(b,allow_partial=True)
        self.assertFalse(r['read_metadata']['complete'])
    async def test_revision_invalidation_does_not_return_report(self):
        from engineering.understand import fast_read
        b=Mock();b._run=AsyncMock(return_value={'name':'x','saved':True,'insunits':6})
        b.entity_snapshot=AsyncMock(side_effect=[{'rows':[],'total':0,'snapshot_token':'one','errors':[]},ValueError('expired')])
        with self.assertRaisesRegex(ValueError,'expired'):await fast_read.read(b)
    def test_full_conversion_preserves_arc_and_polyline_geometry(self):
        from engineering.understand.fast_read import convert
        arc=convert({'handle':'A','type':'ARC','layer':'WALL','properties':{'center':[1,2],'radius':3,'start_angle':90,'end_angle':0,'ccw':False}})
        self.assertEqual(arc.angles,(0,90))
        poly=convert({'handle':'P','type':'POLYLINE','layer':'WALL','properties':{'points':[[0,0],[1,0],[1,1]],'bulges':[0,1,0],'closed':True}})
        self.assertEqual(poly.bulges,(0,1,0));self.assertTrue(poly.closed)


class BatchResults(unittest.IsolatedAsyncioTestCase):
    def context(self):
        import server
        from types import SimpleNamespace
        registry={t.name:t for t in server._local_tool_components()}
        c=Mock();c.info=AsyncMock();c.warning=AsyncMock();c.report_progress=AsyncMock()
        c.fastmcp=SimpleNamespace(get_tool=AsyncMock(side_effect=registry.get),call_tool=AsyncMock())
        return c
    def test_compact_batch_keeps_every_offset_handle(self):
        import server
        result=server._compact_batch_result({'handle':None,'handles':['A','B'],'count':2,'split':True,'direction_verified':True},False)
        self.assertEqual(result['handles'],['A','B'])
        self.assertTrue(result['split'])
    async def test_failed_edit_stops_dependent_offset(self):
        import server
        from types import SimpleNamespace
        c=self.context()
        c.fastmcp.call_tool.side_effect=[SimpleNamespace(structured_content={'handle':'A'},is_error=False),RuntimeError('edit failed')]
        with patch.object(server,'_backend',return_value=Mock()):
            result=await server.cad_batch(steps=[
                {'tool':'entity_create_polyline','args':{'points':[[0,0],[1,0],[1,1]],'closed':True},'bind':'base'},
                {'tool':'polyline_edit','args':{'handle':'$base','edits':[{'action':'set','index':0,'point':[0,0],'bulge':1}]}},
                {'tool':'entity_offset','args':{'handle':'$base','distance':1,'direction':'outward'}}],ctx=c)
        self.assertEqual(c.fastmcp.call_tool.await_count,2)
        self.assertFalse(result['ok'])
        self.assertEqual(result['results'][-1]['status'],'skipped')
    async def test_missing_native_module_prevents_every_step(self):
        import server
        class B:
            async def batch_native_preflight(self,names):return {'ready':False,'status':'waiting_for_load'}
        c=self.context()
        with patch.object(server,'_backend',return_value=B()):
            result=await server.cad_batch(steps=[{'tool':'entity_create_circle','args':{'cx':0,'cy':0,'radius':1}}],ctx=c)
        self.assertEqual(result['executed'],0)
        c.fastmcp.call_tool.assert_not_called()


if __name__=='__main__':unittest.main()
