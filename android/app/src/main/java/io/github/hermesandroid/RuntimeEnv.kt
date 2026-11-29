package io.github.hermesandroid

import android.content.Context
import android.system.Os
import android.system.OsConstants
import org.json.JSONObject
import java.io.File
import java.io.IOException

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
        val env = linkedMapOf(
            "HOME" to home.absolutePath,
            "HERMES_HOME" to hermesHome(context).absolutePath,
            "PREFIX" to prefix,
            "TMPDIR" to tmp.absolutePath,
            "PATH" to (dirs("path") + listOf("/system/bin", "/system/xbin", "/vendor/bin")).joinToString(":"),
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
            "HERMES_DASHBOARD_SESSION_TOKEN" to token,
            "HERMES_ANDROID_APP" to BuildConfig.VERSION_NAME,
            // Android keeps its CA store in OpenSSL hashed-directory format.
            "SSL_CERT_DIR" to "/system/etc/security/cacerts",
        )
        // Bundled ELF files carry $ORIGIN RUNPATHs. On real arm64 devices we also export
        // LD_LIBRARY_PATH (what upstream's launcher does); on x86 devices running the
        // payload through ARM translation it would leak into the x86 translator itself.
        if (android.os.Build.SUPPORTED_ABIS.firstOrNull() == "arm64-v8a") {
            env["LD_LIBRARY_PATH"] = dirs("ld_library_path").joinToString(":")
        }
        manifest.optString("node").takeIf { it.isNotEmpty() && it != "null" }?.let { env["HERMES_NODE"] = "$r/$it" }
        manifest.optString("web_dist").takeIf { it.isNotEmpty() && it != "null" }?.let { env["HERMES_WEB_DIST"] = "$r/$it" }
        manifest.optString("cert_file").takeIf { it.isNotEmpty() && it != "null" }?.let {
            env["SSL_CERT_FILE"] = "$r/$it"
            env["REQUESTS_CA_BUNDLE"] = "$r/$it"
        }
        return env
    }

    /** Same bootstrap the upstream `bin/hermes` launcher runs, minus the shell wrapper. */
    fun command(root: File, manifest: JSONObject, port: Int): List<String> {
        val pythonRelative = manifest.getJSONObject("launcher").getString("python")
        val python = requireSlotEntrypoint(root, pythonRelative, executable = true)
        val webui = requireSlotEntrypoint(root, "webui/android_webui.py", executable = false)
        return listOf(python.absolutePath, "-P", webui.absolutePath)
    }

    private fun requireSlotEntrypoint(root: File, relative: String, executable: Boolean): File {
        if (relative.isBlank() || relative.startsWith('/') || relative.contains('\\') ||
            relative.split('/').any { it == ".." }) throw IOException("unsafe runtime entrypoint")
        if (FileTools.isSymlink(root)) throw IOException("runtime root is symlink")
        val file = File(root, relative)
        var cursor: File? = file.parentFile
        while (cursor != null && cursor != root) {
            if (FileTools.isSymlink(cursor)) throw IOException("runtime entrypoint traverses symlink")
            cursor = cursor.parentFile
        }
        val rootCanonical = root.canonicalFile
        val fileCanonical = file.canonicalFile
        val rootPath = rootCanonical.path.trimEnd(File.separatorChar) + File.separator
        if (fileCanonical.path != rootCanonical.path && !fileCanonical.path.startsWith(rootPath)) {
            throw IOException("runtime entrypoint escapes slot")
        }
        val mode = try { Os.lstat(file.absolutePath).st_mode } catch (error: Throwable) {
            throw IOException("runtime entrypoint missing", error)
        }
        if (!OsConstants.S_ISREG(mode) || OsConstants.S_ISLNK(mode) ||
            (executable && (mode and 0x49) == 0)) throw IOException("runtime entrypoint is not executable regular file")
        return file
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
