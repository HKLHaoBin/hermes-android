"""Focused source contracts for the official Android dashboard route."""

import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "android/app/src/main/assets/ui"
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"


class OfficialDashboardContracts(unittest.TestCase):
    def test_locked_identity_is_the_workflow_input(self):
        lock = json.loads((ROOT / "webui.lock.json").read_text())
        compatibility = json.loads((ROOT / "compatibility.json").read_text())
        expected = {
            "repository": "nesquena/hermes-webui",
            "commit": "21426ee7ffcd620f5e9d53401ee21c4c6dbb9c9d",
        }
        self.assertEqual({key: lock[key] for key in expected}, expected)
        self.assertEqual({key: compatibility[key] for key in expected}, expected)
        workflow = (ROOT / ".github/workflows/build-apk.yml").read_text()
        self.assertIn("repository: nesquena/hermes-webui", workflow)
        self.assertIn("ref: 21426ee7ffcd620f5e9d53401ee21c4c6dbb9c9d", workflow)
        self.assertIn("scripts/stage_android_webui.py build/webui", workflow)

    def test_console_is_secondary_and_uses_official_route(self):
        index = (UI / "index.html").read_text()
        app = (UI / "app.js").read_text()
        self.assertIn('id="view-chat"', index)
        self.assertIn('id="view-console"', index)
        self.assertIn('id="console-frame"', index)
        self.assertIn("frame.setAttribute('src', desired)", app)
        self.assertIn("http://hermes.localhost:' + status.port", app)
        self.assertNotIn("androidComposerTerminal", app)

    def test_loopback_cookie_and_message_security_contract_remains(self):
        activity = (JAVA / "MainActivity.kt").read_text()
        assets = (JAVA / "AssetServer.kt").read_text()
        self.assertIn("CookieManager.getInstance().setCookie", activity)
        self.assertIn("const val SHELL_HOST = \"hermes.localhost\"", assets)
        self.assertIn("const val SHELL_PORT = 19123", assets)
        self.assertIn("frame-ancestors 'none'", assets)
        self.assertIn("event.origin !== parentOrigin", activity)
        self.assertIn("event.source !== window.parent", activity)
        self.assertIn("event.source !== frame.contentWindow", (UI / "app.js").read_text())

    def test_removed_terminal_staging_has_no_network_or_second_endpoint(self):
        workflow = (ROOT / ".github/workflows/build-apk.yml").read_text()
        self.assertNotIn("stage_android_terminal.py", workflow)
        self.assertNotIn("grep -c TERMINAL_OK build/logs/smoke.log", workflow)
        for marker in ("SMOKE_OK", "ANDROID_IMPORT_OK", "ANDROID_IMPORT_IMAGE_OK",
                       "ANDROID_RUNTIME_FIXES_OK", "ANDROID_RUNTIME_CAPABILITIES_OK"):
            self.assertIn(f"grep -c {marker} build/logs/smoke.log", workflow)
        self.assertNotIn("cdn.jsdelivr.net/npm/xterm", workflow)
        self.assertFalse((ROOT / "scripts/stage_android_terminal.py").exists())
        staging = (ROOT / "scripts/stage_android_webui.py").read_text()
        self.assertNotIn("urlopen", staging)
        self.assertNotIn("terminal/start", staging)


if __name__ == "__main__":
    unittest.main()