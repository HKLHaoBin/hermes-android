#!/usr/bin/env python3
"""Source-only checks for Issue #42's Compose/console Activity ownership."""

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


APP = Path(__file__).resolve().parents[1] / "android/app"
ACTIVITY = (APP / "src/main/java/io/github/hermesandroid/MainActivity.kt").read_text(encoding="utf-8")
GRADLE = (APP / "build.gradle.kts").read_text(encoding="utf-8")


def method(name: str) -> str:
    start = ACTIVITY.index(f"fun {name}(")
    return " ".join(ACTIVITY[start:ACTIVITY.index("\n    }", start)].split())


class ComposeActivityOwnerTest(unittest.TestCase):
    def test_component_activity_installs_owners_on_the_hybrid_root(self):
        self.assertIn(
            'implementation("androidx.activity:activity-compose:1.10.1")',
            [line.strip() for line in GRADLE.splitlines()],
        )
        self.assertIn("import androidx.activity.ComponentActivity", ACTIVITY)
        self.assertIn("class MainActivity : ComponentActivity()", ACTIVITY)
        create = method("onCreate")
        self.assertLess(create.index("super.onCreate(savedInstanceState)"), create.index("chatView = ComposeView(this)"))
        self.assertIn("root = FrameLayout(this).apply { addView(chatView, -1, -1) addView(statusLabel, -1, -1) }", create)
        self.assertLess(create.index("setContentView(root)"), create.index("HermesService.recoverPersistedRuntimeJobs(this, autoStart)"))
        self.assertLess(create.index("setContentView(root)"), create.index("HermesService.ACTION_START"))
        self.assertNotIn("WebView", create)

    def test_primary_launcher_owns_compose_and_console_route_owns_webview(self):
        create = method("onCreate")
        self.assertIn("onOpenConsole = ::showConsoleRoute", create)
        console_view = method("createConsoleWebView")
        self.assertIn("web = WebView(this)", console_view)
        self.assertIn("root.addView(web, root.indexOfChild(statusLabel), FrameLayout.LayoutParams(-1, -1))", console_view)
        self.assertIn("showChatRoute()", create)
        self.assertIn("window.hermesOpenConsole", ACTIVITY)
        self.assertIn("private fun showConsoleRoute()", ACTIVITY)

        chat = method("showChatRoute")
        self.assertIn("consoleVisible = false", chat)
        self.assertIn("chatView.visibility = View.VISIBLE", chat)
        self.assertIn("web.visibility = View.GONE", chat)

        console = method("showConsoleRoute")
        self.assertIn("consoleVisible = true", console)
        self.assertIn("chatView.visibility = View.GONE", console)
        self.assertIn("web.visibility = View.VISIBLE", console)

    def test_cold_start_defers_console_until_runtime_and_guards_early_lifecycle(self):
        render = method("renderRuntime")
        init = render.index("createConsoleWebView()")
        self.assertIn("if (!::web.isInitialized)", render[:init])
        self.assertIn("HermesRuntime.Phase.RUNNING", render[:init])
        self.assertIn("webCookie.isEmpty()", render[:init])
        # Never authenticate with the snapshot from before provider initialization.
        self.assertLess(init, render.index("val s = HermesRuntime.snapshot", init))
        self.assertLess(render.index("val s = HermesRuntime.snapshot", init), render.index("installNativeBridge("))
        for name in ("showChatRoute", "onResume", "onPause", "onDestroy", "handleConsoleBack"):
            self.assertIn("::web.isInitialized", method(name), name)

    def test_issue_111_model_binding_remains_outside_this_launcher_wiring(self):
        self.assertNotIn("NativeModelControlBinding", ACTIVITY)
        self.assertNotIn("NativeModelActions", ACTIVITY)

    def test_chat_handlers_share_a_scoped_dispatcher_with_a_background_fallback(self):
        self.assertIn(
            "private val chatBackOwner = object : OnBackPressedDispatcherOwner { "
            "override val lifecycle get() = this@MainActivity.lifecycle "
            "override val onBackPressedDispatcher = OnBackPressedDispatcher { moveTaskToBack(true) }",
            " ".join(ACTIVITY.split()),
        )
        self.assertEqual(ACTIVITY.count("moveTaskToBack("), 1)
        self.assertIn(
            "chatView = ComposeView(this).apply { setViewTreeOnBackPressedDispatcherOwner(chatBackOwner) "
            "setContent { HermesTheme { HermesConnectedChatHost(",
            method("onCreate"),
        )

    def test_issue_111_production_host_uses_live_connection_lifecycle(self):
        self.assertIn("NativeChatConnection.bind().also { it.start() }", ACTIVITY)
        self.assertIn("HermesConnectedChatHost(", ACTIVITY)
        self.assertIn("connectionHost = connection", ACTIVITY)
        self.assertNotIn("DeferredHermesChatHost", ACTIVITY)
        self.assertNotIn("HermesChatHost(", ACTIVITY)
        destroy = method("onDestroy")
        self.assertIn("chatConnection?.close()", destroy)
        self.assertLess(destroy.index("chatConnection?.close()"), destroy.index("super.onDestroy()"))

    def test_font_scale_is_handled_in_place_by_the_chat_activity(self):
        android = "{http://schemas.android.com/apk/res/android}"
        manifest = ET.parse(APP / "src/main/AndroidManifest.xml")
        activity, = manifest.findall(f"./application/activity[@{android}name='.MainActivity']")
        self.assertIn("fontScale", activity.get(android + "configChanges", "").split("|"))
        # The platform label needs a fresh sp conversion, not a new chat connection.
        self.assertIn(
            "addOnConfigurationChangedListener { statusLabel.textSize = STATUS_TEXT_SIZE_SP }",
            method("onCreate"),
        )
        self.assertNotRegex(ACTIVITY, r"\brecreate\s*\(")

    def test_activity_routes_back_exclusively_to_the_visible_surface(self):
        self.assertNotRegex(ACTIVITY, r"override\s+fun\s+onBackPressed\s*\(")
        self.assertIn("consoleVisible = false chatView.visibility = View.VISIBLE", method("showChatRoute"))
        self.assertIn("consoleVisible = true chatView.visibility = View.GONE", method("showConsoleRoute"))
        self.assertIn(
            "onBackPressedDispatcher.addCallback(this) { if (consoleVisible) { handleConsoleBack() } "
            "else { chatBackOwner.onBackPressedDispatcher.onBackPressed() } }",
            method("onCreate"),
        )

    def test_console_tries_shell_then_history_then_chat(self):
        console = method("handleConsoleBack")
        self.assertIn(
            'web.evaluateJavascript("(window.hermesBack && window.hermesBack()) ? \'handled\' : \'\'") { result -> '
            'if (!consoleVisible || isFinishing || isDestroyed) return@evaluateJavascript '
            'if (result?.contains("handled") == true) return@evaluateJavascript '
            'if (web.canGoBack()) { web.goBack() } else { showChatRoute() }',
            console,
        )
        self.assertNotIn("chatBackOwner", console)


if __name__ == "__main__":
    unittest.main()
