import asyncio
import math
import unittest
from unittest.mock import Mock,patch
from backends.efficiency import spacing_units,hatch_loop_count
import server

class ExplicitSpacing(unittest.TestCase):
    def test_physical_spacing_is_consistent_across_units(self):
        for code,units,factor in [(4,'mm',1),(5,'cm',10),(6,'m',1000),(1,'inch',25.4),(2,'ft',304.8)]:
            value,name=spacing_units(1000,None,code)
            self.assertEqual(name,units)
            self.assertAlmostEqual(value*factor,1000)
    def test_unknown_units_and_invalid_spacing_refused(self):
        for value in [0,-1,float('inf'),float('nan')]:
            with self.assertRaises(ValueError):spacing_units(value,'m',0)
        with self.assertRaises(ValueError):spacing_units(1000,None,0)
    def test_explicit_override_does_not_depend_on_insunits(self):
        self.assertEqual(spacing_units(1000,'m',4),(1,'m'))

class BoundaryCount(unittest.TestCase):
    def test_multiple_loops_read_from_hatch(self):
        self.assertEqual(hatch_loop_count(Mock(NumberOfLoops=4),'AcDbHatch'),4)
    def test_unreadable_loop_count_is_unknown(self):
        class Unreadable:
            @property
            def NumberOfLoops(self):raise RuntimeError('unavailable')
        self.assertIsNone(hatch_loop_count(Unreadable(),'AcDbHatch'))
    def test_other_surface_does_not_claim_one_loop(self):
        self.assertIsNone(hatch_loop_count(object(),'AcDbRegion'))

class Contracts(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_explicit_boundary_creates_nothing(self):
        from concurrent.futures import ThreadPoolExecutor
        from backends import com_backend as com
        b=com.ComBackend();b._executor=ThreadPoolExecutor(max_workers=1)
        doc=Mock();doc.GetVariable.return_value=6
        try:
            with patch.object(com,'_acad_doc',return_value=doc),patch.object(com,'_msp') as space:
                for points in [[[0,0],[1,1],[0,1],[1,0]],[[0,0],[1,0],[2,0]]]:
                    with self.assertRaises(ValueError):await b.entity_create_hatch_spaced(points,1000)
                space.assert_not_called()
        finally:b._executor.shutdown()
    async def test_spacing_rejects_pattern_ambiguity_before_backend_write(self):
        context=Mock();context.debug=unittest.mock.AsyncMock()
        backend=Mock()
        with patch.object(server,'_backend',return_value=backend):
            for args in [dict(pattern='ANSI31',spacing_mm=1000),dict(pattern='USER'),dict(pattern='USER',spacing_mm=1000,scale=2)]:
                with self.assertRaises(ValueError):await server.entity_create_hatch(boundary_points=[[0,0],[10,0],[10,10]],ctx=context,**args)
        backend.entity_create_hatch.assert_not_called()
    async def test_incomplete_window_refused(self):
        context=Mock();context.info=unittest.mock.AsyncMock()
        with patch.object(server,'_backend',return_value=Mock()):
            with self.assertRaises(ValueError):await server.view_zoom_and_screenshot(x1=0,ctx=context)
    def test_schema_has_explicit_read_limits(self):
        tools={t.name:t for t in server._local_tool_components()}
        read=tools['entity_list']
        for field in ['include_blocks','use_snapshot','snapshot_token','region','allow_partial']:
            self.assertIn(field,read.parameters['properties'])
        self.assertIn('不能',read.description)
        self.assertTrue(read.annotations.readOnlyHint)
        self.assertIn('spacing_mm',tools['entity_create_hatch'].parameters['properties'])

if __name__=='__main__':unittest.main()
