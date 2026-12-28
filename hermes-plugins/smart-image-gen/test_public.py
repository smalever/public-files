import importlib.util
import os
from pathlib import Path
from unittest import TestCase, mock

spec = importlib.util.spec_from_file_location('image_engine', Path(__file__).with_name('engine.py'))
m = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = m
spec.loader.exec_module(m)

class EndpointTests(TestCase):
    def test_missing_endpoint_is_not_replaced_by_private_default(self):
        with mock.patch.object(m, '_get_secret', return_value=''), mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.dict(sys.modules, {'hermes_cli.config': None}):
                self.assertEqual(m.resolve_newapi_endpoint(), ('', ''))
