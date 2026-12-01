package io.github.hermesandroid

import android.content.Context
import android.system.ErrnoException
import android.system.Os
import org.json.JSONObject
import java.io.File

/** Builds the environment and command line that start `hermes dashboard` on-device. */
object RuntimeEnv {

    fun home(context: Context): File = File(context.filesDir, "home").apply { mkdirs() }

    fun hermesHome(context: Context): File = File(home(context), ".hermes").apply { mkdirs() }

    fun logDir(context: Context): File = File(context.filesDir, "logs").apply { mkdirs() }

    fun environment(context: Context, root: File, manifest: JSONObject, token: String): Map<String, String> {
        val r = root.absolutePath
        val launcher = manifest.getJSONObject("launcher")
        val prefix = "$r/" + manifest.getJSONObject("placeholders").optString("prefix_dir", "prefix")
        val home = home(context)
        val tmp = File(context.cacheDir, "tmp").apply { mkdirs() }
        File(prefix, "tmp").mkdirs()

        fun dirs(key: String) = buildList {
            val arr = manifest.optJSONArray(key) ?: return@buildList
            for (i in 0 until arr.length()) add("$r/" + arr.getString(i))
        }

        val python = "$r/" + launcher.getString("python")
        val repo = "$r/" + launcher.getString("repo")
        val site = "$r/" + launcher.getString("site")
        val toolchain = ToolchainManager.environmentSnapshot(context)
        val toolchainPath = toolchain.pathEntries
        val toolchainLd = toolchain.ldLibraryPathEntries
        val basePath = dirs("path") + listOf("/system/bin", "/system/xbin", "/vendor/bin")
        val baseLd = dirs("ld_library_path")
        val env = linkedMapOf(
            "HOME" to home.absolutePath,
            "HERMES_HOME" to hermesHome(context).absolutePath,
            "PREFIX" to prefix,
            "TMPDIR" to tmp.absolutePath,
            "PATH" to (toolchainPath + basePath).joinToString(":"),
            "SHELL" to "/system/bin/sh",
            "TERM" to "xterm-256color",
            "COLORTERM" to "truecolor",
            "LANG" to "en_US.UTF-8",
            "PYTHONUTF8" to "1",
            "PYTHONIOENCODING" to "utf-8",
            "PYTHONUNBUFFERED" to "1",
            "PYTHONPATH" to "$repo:$site",
            "PYTHONPYCACHEPREFIX" to File(home, ".cache/hermes-pycache").absolutePath,
            "HERMES_SITE" to site,
            "HERMES_PYTHON" to python,
            "HERMES_PYTHON_SRC_ROOT" to repo,
            "HERMES_RUNTIME_DIR" to "$r/tools",
            "HERMES_ANDROID_TOOLCHAIN_ROOT" to ToolchainManager.root(context).absolutePath,
            "HERMES_ANDROID_TOOLCHAIN_ALIAS_FD" to "3",
            "HERMES_ANDROID_TOOLCHAIN_BASE_PATH" to basePath.joinToString(":"),
            "HERMES_ANDROID_TOOLCHAIN_BASE_LD_LIBRARY_PATH" to baseLd.joinToString(":"),
            "HERMES_DASHBOARD_SESSION_TOKEN" to token,
            "HERMES_ANDROID_APP" to BuildConfig.VERSION_NAME,
            // Android keeps its CA store in OpenSSL hashed-directory format.
            "SSL_CERT_DIR" to "/system/etc/security/cacerts",
        )
        // Bundled ELF files carry $ORIGIN RUNPATHs. On real arm64 devices we also export
        // LD_LIBRARY_PATH (what upstream's launcher does); on x86 devices running the
        // payload through ARM translation it would leak into the x86 translator itself.
        if (android.os.Build.SUPPORTED_ABIS.firstOrNull() == "arm64-v8a") {
            env["LD_LIBRARY_PATH"] = (toolchainLd + baseLd).joinToString(":")
        }
        manifest.optString("node").takeIf { it.isNotEmpty() && it != "null" }?.let { env["HERMES_NODE"] = "$r/$it" }
        manifest.optString("web_dist").takeIf { it.isNotEmpty() && it != "null" }?.let { env["HERMES_WEB_DIST"] = "$r/$it" }
        manifest.optString("cert_file").takeIf { it.isNotEmpty() && it != "null" }?.let {
            env["SSL_CERT_FILE"] = "$r/$it"
            env["REQUESTS_CA_BUNDLE"] = "$r/$it"
        }
        manifest.optString("toolchain_catalog").takeIf { it.isNotEmpty() && it != "null" }?.let {
            env["HERMES_ANDROID_TOOLCHAIN_CATALOG"] = "$r/$it"
        }
        manifest.optString("toolchain_script").takeIf { it.isNotEmpty() && it != "null" }?.let {
            env["HERMES_ANDROID_TOOLCHAIN_SCRIPT"] = "$r/$it"
        }
        return env
    }

    fun processIdentity(root: File): String = root.absolutePath + "/webui/android_webui.py"

    /**
     * Start the WebUI through Android's shell so fd 3 remains an inherited,
     * cwd-independent anchor for app-private package-resource aliases.
     */
    fun command(context: Context, root: File, manifest: JSONObject, port: Int): List<String> {
        val python = root.absolutePath + "/" + manifest.getJSONObject("launcher").getString("python")
        val script = processIdentity(root)
        val filesDir = try {
            context.filesDir.canonicalFile
        } catch (error: java.io.IOException) {
            throw IllegalStateException("cannot resolve filesDir for toolchain alias anchor", error)
        }
        val expected = try {
            Os.stat(filesDir.absolutePath)
        } catch (error: ErrnoException) {
            throw IllegalStateException("cannot inspect filesDir for toolchain alias anchor", error)
        }
        val anchor = filesDir.absolutePath
        val guard = "import os,sys; actual=os.fstat(3); expected=os.stat(sys.argv[1]); raise SystemExit(0 if (actual.st_dev,actual.st_ino)==(expected.st_dev,expected.st_ino)==(int(sys.argv[2]),int(sys.argv[3])) else 126)"
        val shell = "exec 3< \"$anchor\" || exit 126; \"$python\" -c '$guard' \"$anchor\" ${expected.st_dev} ${expected.st_ino} || exit 126; exec \"$python\" -P \"$script\""
        return listOf("/system/bin/sh", "-c", shell)
    }

    /**
     * Console (dashboard) themes matching the app's palettes. Rewritten on every start so
     * palette updates ship with the app; users customise by copying under another name.
     */
    fun installConsoleThemes(context: Context) {
        val dir = File(hermesHome(context), "dashboard-themes").apply { mkdirs() }
        val names = context.assets.list("dashboard-themes") ?: return
        for (name in names) {
            if (!name.endsWith(".yaml")) continue
            context.assets.open("dashboard-themes/$name").use { input ->
                File(dir, name).outputStream().use { input.copyTo(it) }
            }
        }
    }

    /** Environment variables inherited from the app process that must not leak into Hermes. */
    val SCRUB = listOf("PYTHONHOME", "PYTHONSTARTUP", "LD_PRELOAD", "CLASSPATH")
}
