import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('quiet_reset', Path(__file__).with_name('__init__.py'))
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


class ResetTest(unittest.TestCase):
    def test_register_installs_tip_hook(self):
        package = types.ModuleType('hermes_cli')
        tips = types.ModuleType('hermes_cli.tips')
        tips.get_random_tip = lambda: 'original'
        package.tips = tips
        with patch.dict(sys.modules, {'hermes_cli': package, 'hermes_cli.tips': tips}):
            plugin.register(object())
            self.assertIs(tips.get_random_tip, plugin._tips_disabled)
            with self.assertRaisesRegex(RuntimeError, 'disabled'):
                tips.get_random_tip()


if __name__ == '__main__':
    unittest.main()
