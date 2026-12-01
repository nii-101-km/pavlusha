"""The shared module services keep resources owned by their creating session."""
import tempfile
import unittest
import ast
from pathlib import Path

from pavlusha_modules.services import ProcessManager, read_image


class ModuleServicesTests(unittest.TestCase):
    def test_modules_use_shared_service_boundary(self):
        root = Path(__file__).resolve().parents[1] / 'pavlusha_modules'
        for name in ('android9', 'images', 'processes'):
            tree = ast.parse((root / (name + '.py')).read_text(encoding='utf-8'))
            imports = [node.module or '' for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
            self.assertIn('services', imports, name)
            self.assertNotIn('bundled._processes', imports, name)
            self.assertNotIn('bundled._images', imports, name)

    def test_process_ids_are_not_shared_between_managers(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = ProcessManager(Path(tmp))
            second = ProcessManager(Path(tmp))
            try:
                # An arbitrary or another session's ID cannot be adopted or stopped.
                result = second.call('process_stop', {'process_id': 'P_other_session'})
                self.assertEqual(result['error'], 'unknown_process')
            finally:
                first.close()
                second.close()

    def test_image_service_rejects_paths_outside_workdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            metadata, block = read_image('/etc/passwd', Path(tmp))
            self.assertIsNone(block)
            self.assertEqual(metadata['error'], 'image_read_error')
