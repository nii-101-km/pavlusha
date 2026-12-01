"""The module loader shares the narrow capability, never a copied backend."""
import json
from pathlib import Path
import tempfile
import unittest

from pavlusha_agent.adapters import ChatProvider
from pavlusha_agent.model_backend import ContextSnapshots, ProviderUnsupported
from pavlusha_modules.loader import load_modules


class Backend:
    def __init__(self):
        self.restored = None
        self.handle = object()

    def __deepcopy__(self, memo):
        raise AssertionError('the model backend must not be deep-copied')

    def save_context(self):
        return self.handle

    def restore_context(self, snapshot):
        self.restored = snapshot

    def context_snapshot_reference(self, snapshot):
        return 'retained-snapshot'


class ContextSnapshotTests(unittest.TestCase):
    def test_loader_passes_capability_for_the_live_backend(self):
        backend = Backend()
        capability = ContextSnapshots(backend)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / 'modules.json'
            manifest.write_text(json.dumps({'modules': [
                {'factory': 'pavlusha_modules.orchestration:create_extension'}]}))
            [module] = load_modules(manifest, context={
                'workdir': str(root), 'context_snapshots': capability})
            service = module.context['context_snapshots']
            self.assertIs(service, capability)
            self.assertNotIn('model_backend', module.context)
            snapshot = service.save()
            service.restore(snapshot)
            self.assertIs(backend.restored, backend.handle)
            self.assertEqual(service.reference(snapshot), 'retained-snapshot')

    def test_ninfer_explicitly_reports_snapshot_unsupported(self):
        backend = ChatProvider('http://localhost/v1', 'model', '', 1, 0, 10, backend='ninfer')
        with self.assertRaises(ProviderUnsupported):
            ContextSnapshots(backend).save()

    def test_attached_llama_cpp_uses_configured_shared_directory(self):
        from unittest.mock import patch
        from pavlusha_agent.assembly_config import load_assembly
        from pavlusha_agent.adapters.llama_cpp_snapshot import SlotSnapshot
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root/'config.json'
            manifest.write_text(json.dumps({'runtime': {'backend':'llama-cpp', 'model':'bonsai',
                                      'kv_snapshot_dir':str(root)}, 'modules':[]}))
            args = load_assembly(manifest, workdir='/tmp/work', session_dir='/tmp/state', task='test')
            backend = ChatProvider('http://local/v1', 'bonsai', '', 5, .1, 30, backend='llama-cpp')
            backend.context_snapshot_dir = args.kv_snapshot_dir
            def request(snapshot, route, payload=None):
                if route == '/slots':
                    return [{'id':0,'is_processing':False}]
                name = payload['filename']
                if route.endswith('save'):
                    (root/name).write_bytes(b'kv')
                    return {'id_slot':0,'filename':name,'n_saved':3,'n_written':2}
                return {'id_slot':0,'filename':name,'n_restored':3,'n_read':2}
            with patch.object(SlotSnapshot, '_request', request):
                service = ContextSnapshots(backend)
                handle = service.save()
                path = Path(service.reference(handle))
                self.assertTrue(path.is_file())
                service.restore(handle)
                self.assertFalse(path.exists())
