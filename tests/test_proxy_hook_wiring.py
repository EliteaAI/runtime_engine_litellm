"""The engine hands LiteLLM the provider_reach hook next to the config it generates (#7806).

Run it with the LiteLLM venv (needs PyYAML):
    /data/litellm/venv/bin/python3 tests/test_proxy_hook_wiring.py
"""

import filecmp
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import yaml

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_process_methods():
    """Load methods/process.py as a package member with the pylon imports stubbed out."""
    pylon_tools = types.ModuleType("pylon.core.tools")
    pylon_tools.log = mock.MagicMock()
    pylon_tools.process = mock.MagicMock()
    pylon_tools.web = types.SimpleNamespace(method=lambda *a, **kw: (lambda func: func))
    watcher = types.ModuleType("engine_under_test.tools.watcher")
    watcher.ProcessWatcher = mock.MagicMock()
    stubs = {
        "pylon": types.ModuleType("pylon"),
        "pylon.core": types.ModuleType("pylon.core"),
        "pylon.core.tools": pylon_tools,
        "engine_under_test": types.ModuleType("engine_under_test"),
        "engine_under_test.methods": types.ModuleType("engine_under_test.methods"),
        "engine_under_test.tools": types.ModuleType("engine_under_test.tools"),
        "engine_under_test.tools.watcher": watcher,
    }
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "engine_under_test.methods.process", os.path.join(PLUGIN_ROOT, "methods", "process.py"),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class TestProxyHookWiring(unittest.TestCase):
    """LiteLLM resolves a callback by file next to its config, so both must land in the directory it starts in."""

    def test_runtime_start_ships_the_hook_and_registers_it(self):
        process_methods = _load_process_methods()
        with tempfile.TemporaryDirectory() as base_path:
            bin_litellm = os.path.join(base_path, "litellm")
            open(bin_litellm, "w", encoding="utf-8").close()
            engine = mock.MagicMock()
            engine.runtime_process = None
            engine.venv_find_prisma_schema.return_value = None
            engine.runtime_config.return_value = {
                "prisma_home": os.path.join(base_path, "prisma"), "bin_prisma": "prisma",
                "bin_litellm": bin_litellm, "bin_path": base_path, "runtime_start": True,
                "server_root_path": "/llm", "litellm_master_key": "sk-test", "database_url": "postgresql://db",
                "log_request_response_data": False, "enable_azure_ad_token_refresh": False,
                "debug_raw_request_capture": False, "base_path": base_path,
                "litellm_host": "127.0.0.1", "litellm_port": 8081,
            }
            with mock.patch.object(process_methods.subprocess, "Popen") as popen:
                started = process_methods.Method.runtime_start(engine)
            with open(os.path.join(base_path, "config.yml"), encoding="utf-8") as file:
                proxy_config = yaml.safe_load(file)
            #
            self.assertTrue(started)
            self.assertEqual(proxy_config["litellm_settings"]["callbacks"], ["provider_reach.provider_reach"])
            self.assertTrue(filecmp.cmp(
                os.path.join(base_path, "provider_reach.py"),
                os.path.join(PLUGIN_ROOT, "proxy_hooks", "provider_reach.py"),
                shallow=False,
            ))
            self.assertEqual(popen.call_args.kwargs["cwd"], base_path)


if __name__ == "__main__":
    unittest.main()
