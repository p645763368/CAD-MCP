import asyncio, json, math, os, tempfile, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, AsyncMock, patch
from engineering import workflow_geometry as g
from engineering.building import area_rows
import server

def line(h,a,b,layer='WALL'):
    return {'handle':h,'type':'LINE','layer':layer,'color':256,'linetype':'ByLayer','properties':{'start':a,'end':b,'start_z':0,'end_z':0}}
def square(prefix,x,y,size):
    points=[[x,y],[x+size,y],[x+size,y+size],[x,y+size]]
    return [line(prefix+str(i),points[i],points[(i+1)%4]) for i in range(4)]

class Contours(unittest.TestCase):
    def test_outer_and_hole_keep_source_relationship(self):
        result=g.contours(square('O',0,0,10)+square('H',2,2,2),1e-6)
        self.assertTrue(result['complete']);self.assertEqual([x['role'] for x in result['candidates']],['outer','inner'])
        self.assertEqual(result['candidates'][1]['parent'],0)
    def test_gap_is_visible_and_not_closed_silently(self):
        rows=square('O',0,0,10);rows[3]['properties']['end']=[0,.1]
        r=g.contours(rows,.001);self.assertFalse(r['complete']);self.assertEqual(r['candidates'],[])
        self.assertEqual(len(r['gaps_or_junctions'][0]['nodes']),2)
    def test_arcs_preserve_bulges(self):
        row={'handle':'A','type':'POLYLINE','properties':{'points':[[0,0],[10,0],[10,10],[0,10]],'bulges':[0,1,0,0],'closed':True}}
        r=g.contours([row],1e-5);self.assertTrue(r['complete']);self.assertIn(1,r['candidates'][0]['boundary_bulges'])
    def test_duplicate_edge_does_not_destroy_closed_loop(self):
        rows=square('O',0,0,10);r=g.contours(rows+[line('D',[0,0],[10,0])],1e-6)
        self.assertEqual(len(r['candidates']),1);self.assertEqual(r['duplicate_edges'],['D'])

class Areas(unittest.TestCase):
    def test_deducted_island_can_have_its_own_factor(self):
        outer=[[0,0],[10,0],[10,10],[0,10]];hole=[[2,2],[4,2],[4,4],[2,4]]
        zones=[{'id':'base','floor':'1','rule':'one','boundary':outer,'deductions':[hole]},
               {'id':'ADD','floor':'1','rule':'two','boundary':hole}]
        rules={'one':{'factor':1,'basis':'confirmed','version':'v1'},'two':{'factor':2,'basis':'confirmed','version':'v1'}}
        result=area_rows(zones,rules,1000);self.assertEqual(result['total_m2'],104)
    def test_actual_net_overlap_still_refused(self):
        z={'id':'a','floor':'1','rule':'one','boundary':[[0,0],[10,0],[10,10],[0,10]]}
        with self.assertRaises(ValueError):area_rows([z,{**z,'id':'b'}],{'one':{'factor':1,'basis':'x','version':'v'}},1000)
    def test_repeat_requires_its_own_evidence(self):
        z={'id':'a','floor':'standard','rule':'one','repeat':7,'boundary':[[0,0],[10,0],[10,10],[0,10]]};rules={'one':{'factor':.5,'basis':'project','version':'v'}}
        with self.assertRaisesRegex(ValueError,'repeat_basis'):area_rows([z],rules,1000)
        r=area_rows([{**z,'repeat_basis':'user confirmed seven floors'}],rules,1000)['rows'][0]
        self.assertEqual(r['single_counted_m2'],50);self.assertEqual(r['counted_m2'],350)

class Cleanup(unittest.TestCase):
    def test_partial_overlap_retains_unique_extent(self):
        r=g.clean_lines([line('A',[0,0],[10,0]),line('B',[5,0],[15,0])],1e-6)
        self.assertEqual(r['updates'],[{'handle':'B','segments':[[[10.,0.,0],[15.,0.,0]]]}])
    def test_different_display_styles_are_preserved(self):
        a=line('A',[0,0],[10,0]);b=line('B',[0,0],[10,0])
        a['properties']['display_style']=[25,1,'ByLayer'];b['properties']['display_style']=[50,1,'ByLayer']
        self.assertFalse(g.clean_lines([a,b],1e-6)['updates'])
    def test_cross_layer_and_crossing_lines_remain(self):
        r=g.clean_lines([line('A',[0,0],[10,0]),line('B',[0,0],[10,0],'BOUNDARY'),line('C',[5,-1],[5,1])],1e-6)
        self.assertFalse(r['updates'])

class Doors(unittest.TestCase):
    def test_same_wall_layer_examples_are_not_excluded(self):
        rows=[line('W',[0,0],[20,0]),line('D',[2,-.5],[2,.5]),line('D2',[10,-.5],[10,.5]),line('F',[5,2],[6,2])]
        r=g.detect_doors(rows,['D'],['WALL']);self.assertEqual({x['handle'] for x in r['matches']},{'D','D2'})
    def test_m_does_not_match_mep(self):
        rows=[line('W',[0,0],[20,0]),line('D',[2,-.5],[2,.5]),{'handle':'T','type':'TEXT','layer':'TEXT','properties':{'text':'MEP','insertion':[2,1]}}]
        r=g.detect_doors(rows,['D'],['WALL'],single_keywords=['M']);self.assertIsNone(r['matches'][0]['classification_hint'])

class BatchSafety(unittest.IsolatedAsyncioTestCase):
    async def test_first_failure_stops_mutating_followup(self):
        c=Mock();c.info=AsyncMock();c.report_progress=AsyncMock();b=Mock();b.entity_move=AsyncMock(side_effect=RuntimeError('AutoCAD did not respond; timed out'))
        with patch.object(server,'_backend',return_value=b):
            r=await server.entity_batch_modify([{'handle':'A','action':'move','dx':1},{'handle':'B','action':'move','dx':1}],ctx=c)
        self.assertFalse(r['ok']);self.assertEqual(r['state'],'unknown');self.assertEqual(r['skipped'],1);self.assertEqual(b.entity_move.await_count,1)
    async def test_live_future_remains_pending_after_timeout(self):
        from backends import com_backend as com
        import threading
        done=threading.Event();b=com.ComBackend();b._executor=ThreadPoolExecutor(max_workers=1)
        try:
            with patch.object(com.config.settings,'com_call_timeout',.02):
                with self.assertRaisesRegex(RuntimeError,'did not respond'):await b._run(lambda:done.wait(.4))
                with self.assertRaisesRegex(RuntimeError,'仍在执行'):await b._run(lambda:1)
                done.set();await asyncio.sleep(.05)
                self.assertEqual(await b._run(lambda:2),2)
        finally:done.set();b._executor.shutdown(wait=True)

class Receipts(unittest.TestCase):
    def test_saved_receipt_is_readable_without_reexecution(self):
        from backends import operation_log as log
        import uuid
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'LOCALAPPDATA':d}):
            ident=uuid.uuid4().hex;log.save({'operation_id':ident,'tool':'test','state':'unknown','steps':[]})
            with log._lock:log._records.pop(ident)
            self.assertEqual(log.query(ident)['state'],'unknown')
            with self.assertRaises(ValueError):log.query('../other')

class SceneGuards(unittest.IsolatedAsyncioTestCase):
    async def test_expired_native_snapshot_is_not_published(self):
        from workflow_tools import scene,required_context
        b=Mock();b._run=AsyncMock(return_value={'document':'A','mm_per_unit':1000})
        b.entity_snapshot=AsyncMock(side_effect=[{'rows':[],'total':0,'errors':[],'snapshot_token':'t'},ValueError('expired')])
        with self.assertRaisesRegex(ValueError,'expired'):await scene(b,region=[0,0,1,1])
    async def test_document_change_is_not_published(self):
        from workflow_tools import scene
        b=Mock();b._run=AsyncMock(side_effect=[{'document':'A','mm_per_unit':1000},{'document':'B','mm_per_unit':1000}])
        b.entity_snapshot=AsyncMock(return_value={'rows':[],'total':0,'errors':[],'snapshot_token':'t'})
        with self.assertRaisesRegex(ValueError,'图纸或单位改变'):await scene(b,region=[0,0,1,1])
    def test_output_layer_reports_missing_and_locked(self):
        from workflow_tools import output_layer_state
        from backends import com_backend as com
        layer=Mock();layer.Name='LOCKED';layer.Lock=True
        doc=Mock();doc.Layers.Count=1;doc.Layers.Item.return_value=layer
        with patch.object(com,'_acad_doc',return_value=doc):
            self.assertEqual(output_layer_state('missing'),{'exists':False,'locked':False})
            self.assertEqual(output_layer_state('LOCKED'),{'exists':True,'locked':True})

if __name__=='__main__':unittest.main()
