import asyncio
from concurrent.futures import ThreadPoolExecutor
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import Mock, patch
from backends import com_backend as com

class Layers(list):
    def Add(self,name):
        layer=Mock(Name=name,Lock=False); self.append(layer);return layer

class LayerPreflight(TestCase):
    def test_documented_default_is_created(self):
        doc=Mock(Layers=Layers())
        with patch.object(com,'_acad_doc',return_value=doc):
            com._prepare_output_layer('TEXT',default='TEXT')
            com._prepare_output_layer('TEXT',default='TEXT')
        self.assertEqual([x.Name for x in doc.Layers],['TEXT'])
    def test_custom_missing_layer_refuses_before_creation(self):
        doc=Mock(Layers=Layers())
        with patch.object(com,'_acad_doc',return_value=doc), self.assertRaisesRegex(ValueError,'does not exist'):
            com._prepare_output_layer('USER_MISSING',default='TEXT')
        self.assertEqual(doc.Layers,[])
    def test_locked_layer_refused(self):
        doc=Mock(Layers=Layers([Mock(Name='DIM',Lock=True)]))
        with patch.object(com,'_acad_doc',return_value=doc), self.assertRaisesRegex(ValueError,'locked'):
            com._prepare_output_layer('DIM',default='DIM')

@skipUnless(com._COM_IMPORTS_OK, "Windows COM dependency")
class Reconnect(TestCase):
    def setUp(self):self.old=dict(com._COM_STATE);com._COM_STATE.clear()
    def tearDown(self):com._COM_STATE.clear();com._COM_STATE.update(self.old)
    def test_expired_proxy_reattaches_without_launching(self):
        class Expired:
            @property
            def Version(self):raise AttributeError('Version')
        healthy=Mock(Version='25.1')
        com._COM_STATE['app']=Expired()
        with patch.object(com.win32com.client,'GetActiveObject',return_value=healthy) as get, patch.object(com.win32com.client,'Dispatch') as launch, patch.object(com,'_com_unnarrow',side_effect=lambda x:x):
            self.assertIs(com._acad_app(),healthy);get.assert_called_once();launch.assert_not_called()
    def test_expired_proxy_does_not_start_another_autocad(self):
        class Expired:
            @property
            def Version(self):raise AttributeError('Version')
        com._COM_STATE['app']=Expired()
        with patch.object(com.win32com.client,'GetActiveObject',side_effect=RuntimeError('no running app')), patch.object(com.win32com.client,'Dispatch') as launch:
            with self.assertRaisesRegex(RuntimeError,'No application was launched'):com._acad_app()
            launch.assert_not_called()
    def test_reconnect_clears_old_document_and_transaction_state(self):
        class Expired:
            @property
            def Version(self):raise AttributeError('Version')
        backend=Mock();backend._transaction_active=True;backend._document_scope_key=('old',)
        com._CONNECTED_BACKENDS.add(backend);com._COM_STATE['app']=Expired()
        try:
            with patch.object(com.win32com.client,'GetActiveObject',return_value=Mock(Version='25.1')),patch.object(com,'_com_unnarrow',side_effect=lambda x:x):
                com._acad_app()
            self.assertFalse(backend._transaction_active)
            self.assertIsNone(backend._document_scope_key)
            backend._reset_document_state.assert_called_once()
        finally:com._CONNECTED_BACKENDS.discard(backend)
    def test_healthy_proxy_is_reused(self):
        healthy=Mock(Version='25.1');com._COM_STATE['app']=healthy
        with patch.object(com.win32com.client,'GetActiveObject') as get:
            self.assertIs(com._acad_app(),healthy);get.assert_not_called()

class UndoGrouping(IsolatedAsyncioTestCase):
    async def exercise(self,transaction=False,undoctl=53,fail=False):
        backend=com.ComBackend();backend._executor=ThreadPoolExecutor(max_workers=1);backend._transaction_active=transaction
        events=[]
        doc=Mock();doc.GetVariable.side_effect=lambda n:0 if n=='CMDACTIVE' else undoctl
        doc.StartUndoMark.side_effect=lambda:events.append('begin')
        doc.EndUndoMark.side_effect=lambda:events.append('end')
        space=Mock()
        def create(*args):
            events.append('create')
            if fail:raise ValueError('creation failed')
            return object()
        space.AddPoint.side_effect=create
        try:
            with patch.object(com,'_acad_doc',return_value=doc),patch.object(com,'_msp',return_value=space),patch.object(com,'_apoint',side_effect=lambda *x:x),patch.object(com,'_apply_entity_attrs'),patch.object(com,'_regen'),patch.object(com,'_entity_info',return_value='created'):
                if fail:
                    with self.assertRaisesRegex(ValueError,'creation failed'):await backend.entity_create_point(1,2)
                else:self.assertEqual(await backend.entity_create_point(1,2),'created')
        finally:backend._executor.shutdown()
        return events
    async def test_direct_edit_is_one_undo_group(self):self.assertEqual(await self.exercise(),['begin','create','end'])
    async def test_existing_transaction_is_not_closed(self):self.assertEqual(await self.exercise(transaction=True),['create'])
    async def test_existing_native_group_is_not_closed(self):self.assertEqual(await self.exercise(undoctl=61),['create'])
    async def test_failure_closes_owned_group(self):self.assertEqual(await self.exercise(fail=True),['begin','create','end'])
