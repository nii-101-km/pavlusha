"""An adapter can register its own CLI options and launch configuration."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pavlusha_agent.adapters import ADAPTERS
from pavlusha_agent.adapters._chat import ChatProvider
from pavlusha_agent.adapters.lifecycle import BackendLaunch, configure_backend
from pavlusha_agent.assembly_config import load_assembly
from contextlib import ExitStack


class ExampleAdapter(ChatProvider):
    backend_name = 'example-test'

    @classmethod
    def add_backend_arguments(cls, parser):
        parser.add_argument('--example-mode', default='normal')

    @classmethod
    def configure_options(cls, provider, args, storage=None):
        provider.example_mode = args.example_mode


class BackendRegistrationTests(unittest.TestCase):
    def test_registered_adapter_supplies_options_and_provider(self):
        with TemporaryDirectory() as directory, patch.dict(ADAPTERS, {'example-test': ExampleAdapter}):
            root = Path(directory)
            config = root / 'assembly.json'
            config.write_text(json.dumps({'runtime': {'backend': 'example-test', 'model': 'm',
                                                       'example_mode': 'custom'}, 'modules': []}))
            args = load_assembly(config, workdir=root / 'work', session_dir=root / 'session', task='test')
            args.server_control_path = None
            args.kv_storage_dir = None
            configure_backend(args, False)
            with ExitStack() as cleanup:
                backend = BackendLaunch(args, False, root / 'session', cleanup)
                backend.start()
                self.assertIsInstance(backend.provider, ExampleAdapter)
                self.assertEqual(backend.provider.example_mode, 'custom')
