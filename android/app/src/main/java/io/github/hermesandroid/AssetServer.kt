package io.github.hermesandroid

import android.content.Context
import android.net.Uri
import android.webkit.WebResourceResponse
import java.io.ByteArrayInputStream
import java.io.IOException

/**
 * Serves the privileged mobile shell (assets/ui) under http://hermes.localhost:<port>/__android/.
 * The dashboard uses the same loopback hostname on the runtime port, keeping cookie site
 * compatibility while preventing same-origin DOM access because the ports differ. Status JSON only
 * includes the runtime bearer token for requests whose Referer is the shell path. The native WebMessage listener
 * separately rejects all non-main-frame callers.
 * Everything outside /__android/ goes to the real server.
 */
object AssetServer {

    const val PREFIX = "/__android/"
    const val SHELL_HOST = "hermes.localhost"
    const val SHELL_PORT = 19123

    fun isLocal(uri: Uri?, port: Int): Boolean =
        uri != null && uri.scheme == "http" && uri.host == SHELL_HOST && uri.port == port

    fun handle(
        context: Context,
        uri: Uri,
        port: Int,
        requestHeaders: Map<String, String> = emptyMap(),
    ): WebResourceResponse? {
        if (!isLocal(uri, port)) return null
        val path = uri.path ?: return null
        if (!path.startsWith(PREFIX)) return null
        val rel = path.removePrefix(PREFIX).ifEmpty { "index.html" }
        return when (rel) {
            "status.json" -> if (shellReferer(requestHeaders)) {
                json(HermesRuntime.statusJson(includeToken = true).toString())
            } else forbidden()
            "log.json" -> {
                if (!shellReferer(requestHeaders)) return forbidden()
                val n = uri.getQueryParameter("n")?.toIntOrNull()?.coerceIn(1, 2000) ?: 400
                json(HermesRuntime.logJson(n).toString())
            }
            "jobs.json" -> {
                if (!shellReferer(requestHeaders)) return forbidden()
                val profile = uri.getQueryParameter("profile") ?: AgentJobCoordinator.AGENT_PROFILE
                if (profile != AgentJobCoordinator.AGENT_PROFILE) forbidden()
                else json(AgentJobCoordinator.jobsJson(profile))
            }
            "job-diagnostics.json" -> if (shellReferer(requestHeaders)) {
                json(AgentJobCoordinator.jobDiagnosticsJson())
            } else forbidden()
            else -> asset(context, rel)
        }
    }

    private fun shellReferer(headers: Map<String, String>): Boolean {
        val raw = headers["Referer"] ?: headers["referer"] ?: return false
        val referer = runCatching { Uri.parse(raw) }.getOrNull() ?: return false
        return referer.scheme == "http" && referer.host == SHELL_HOST && referer.port == SHELL_PORT &&
            (referer.path ?: "").startsWith(PREFIX)
    }

    private fun headers() = mapOf(
        "Cache-Control" to "no-store",
        "X-Content-Type-Options" to "nosniff",
        "Content-Security-Policy" to "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' http://hermes.localhost:* ws://hermes.localhost:*; frame-src http://hermes.localhost:*; img-src 'self' data: blob:; font-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        "Referrer-Policy" to "same-origin",
    )

    private fun json(body: String) = WebResourceResponse(
        "application/json", "utf-8", 200, "OK", headers(),
        ByteArrayInputStream(body.toByteArray(Charsets.UTF_8)),
    )

    private fun forbidden() = WebResourceResponse(
        "text/plain", "utf-8", 403, "Forbidden", headers(), ByteArrayInputStream(ByteArray(0)),
    )

    private fun asset(context: Context, rel: String): WebResourceResponse {
        if (rel.split('/').any { it == ".." }) return notFound()
        return try {
            val stream = context.assets.open("ui/$rel")
            WebResourceResponse(mime(rel), "utf-8", 200, "OK", headers(), stream)
        } catch (_: IOException) {
            notFound()
        }
    }

    private fun notFound() = WebResourceResponse(
        "text/plain", "utf-8", 404, "Not Found", headers(), ByteArrayInputStream(ByteArray(0)),
    )

    private fun mime(name: String): String = when (name.substringAfterLast('.', "").lowercase()) {
        "html" -> "text/html"
        "js", "mjs" -> "text/javascript"
        "css" -> "text/css"
        "json" -> "application/json"
        "svg" -> "image/svg+xml"
        "png" -> "image/png"
        "woff2" -> "font/woff2"
        else -> "application/octet-stream"
    }
}
