package io.github.hermesandroid

import android.os.Process
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import java.io.File
import java.io.IOException

/** Minimal /proc helpers to find and stop Hermes processes (the runtime and its children). */
object ProcUtil {

    private data class OwnerTokenRead(
        val token: String?,
        val ownerTokenKnown: Boolean,
    )

    /**
     * Process identities observed during one cleanup attempt. The map is kept
     * across fresh /proc snapshots so a descendant cannot disappear merely
     * because its parent exited or its token became unreadable.
     */
    data class OwnedLineage(
        val rootPath: String,
        val ownerToken: String?,
        val identities: MutableMap<Int, Long> = linkedMapOf(),
        var unresolved: Boolean = false,
        val unresolvedIdentities: MutableSet<Int> = linkedSetOf(),
    )

    data class Proc(
        val pid: Int,
        val ppid: Int,
        val cmdline: String,
        val startTime: Long,
        val ownerToken: String?,
        val ownerTokenKnown: Boolean,
    )

    fun list(): List<Proc> {
        val me = Process.myPid()
        val result = ArrayList<Proc>()
        val entries = File("/proc").list() ?: throw IOException("无法读取 /proc")
        for (name in entries) {
            val pid = name.toIntOrNull() ?: continue
            if (pid == me) continue
            val stat = readProcBytes(pid, "stat")?.toString(Charsets.UTF_8) ?: continue
            // The comm field may contain spaces/parens; ppid is the 2nd field after the last ')'.
            val tail = stat.substringAfterLast(')').trim().split(Regex("\\s+"))
            val ppid = tail.getOrNull(1)?.toIntOrNull()
                ?: throw IOException("/proc/$pid/stat 缺少有效的 parent pid")
            val startTime = tail.getOrNull(19)?.toLongOrNull()
                ?: throw IOException("/proc/$pid/stat 缺少有效的 start time")
            val cmdline = readProcBytes(pid, "cmdline")?.toString(Charsets.UTF_8)?.trimEnd('\u0000') ?: continue
            val owner = readOwnerToken(pid)
            result.add(Proc(pid, ppid, cmdline, startTime, owner.token, owner.ownerTokenKnown))
        }
        return result
    }

    private fun readProcBytes(pid: Int, name: String): ByteArray? {
        return try {
            File("/proc/$pid/$name").readBytes()
        } catch (error: Throwable) {
            if (procEntryGone(pid)) null
            else throw IOException("无法读取 /proc/$pid/$name", error)
        }
    }

    private fun procEntryGone(pid: Int): Boolean {
        return try {
            Os.stat("/proc/$pid")
            false
        } catch (error: ErrnoException) {
            if (error.errno == OsConstants.ENOENT || error.errno == OsConstants.ESRCH) true
            else throw IOException("无法确认 /proc/$pid 是否仍存在", error)
        }
    }

    fun descendants(root: Int, procs: List<Proc> = list()): List<Int> {
        val children = procs.groupBy { it.ppid }
        val out = ArrayList<Int>()
        val queue = ArrayDeque<Int>().apply { add(root) }
        while (queue.isNotEmpty()) {
            val pid = queue.removeFirst()
            for (child in children[pid].orEmpty()) {
                out.add(child.pid)
                queue.add(child.pid)
            }
        }
        return out
    }

    /**
     * The shell cannot spawn the runtime until its parent acknowledges a durable
     * PID/start-time record on stdin. Parent death closes the pipe: read fails
     * and the blocked shell exits without ever executing the payload.
     */
    fun gatedCommand(command: List<String>): List<String> {
        if (command.isEmpty()) throw IOException("runtime command is empty")
        return listOf("/system/bin/sh", "-c", LAUNCH_GATE, "hermes-launch-gate") + command
    }

    /** Find the direct child carrying the unique owner token assigned at launch. */
    fun findOwnedChild(ownerToken: String): Proc? {
        repeat(30) {
            list().firstOrNull {
                it.ppid == Process.myPid() && matches(it, ownerToken = ownerToken)
            }?.let { return it }
            Thread.sleep(100)
        }
        return null
    }

    fun isCurrent(
        pid: Int,
        expectedStartTime: Long,
        ownerToken: String? = null,
        rootPath: String? = null,
    ): Boolean = list().firstOrNull { it.pid == pid }?.let {
        matches(it, expectedStartTime, ownerToken, rootPath)
    } == true

    private fun matches(
        proc: Proc,
        expectedStartTime: Long? = null,
        ownerToken: String? = null,
        rootPath: String? = null,
    ): Boolean {
        if (proc.pid <= 0 || proc.startTime <= 0L) return false
        if (expectedStartTime != null && (expectedStartTime <= 0L || proc.startTime != expectedStartTime)) return false
        if (rootPath != null && !referencesRoot(proc, rootPath)) return false
        if (ownerToken != null && (ownerToken.isBlank() || !proc.ownerTokenKnown || proc.ownerToken != ownerToken)) return false
        return true
    }

    private fun readOwnerToken(pid: Int): OwnerTokenRead = try {
        val prefix = "$OWNER_ENV="
        val token = File("/proc/$pid/environ").readBytes().toString(Charsets.UTF_8)
            .split('\u0000')
            .firstOrNull { it.startsWith(prefix) }
            ?.removePrefix(prefix)
            ?.takeIf { it.isNotBlank() }
        OwnerTokenRead(token, ownerTokenKnown = token != null)
    } catch (_: Exception) {
        // An unreadable or tokenless environ is not proof that the process is
        // unrelated. Preserve an unresolved identity so cleanup fails closed.
        OwnerTokenRead(null, ownerTokenKnown = false)
    }

    fun alive(pid: Int): Boolean = pid > 0 && File("/proc/$pid").exists()

    fun signal(pid: Int, sig: Int) {
        if (pid <= 0 || pid == Process.myPid()) return
        try {
            Os.kill(pid, sig)
        } catch (_: ErrnoException) {
        }
    }

    /**
     * Stop [pid] and everything it spawned: SIGTERM first so Hermes can shut down
     * cleanly, SIGKILL whatever is still around after [graceMs].
     */
    fun stopTree(
        pid: Int,
        graceMs: Long = 8000,
        expectedStartTime: Long? = null,
        ownerToken: String? = null,
        rootPath: String? = null,
        permit: () -> Boolean = { true },
    ) {
        if (ownerToken.isNullOrBlank() && rootPath != null) return
        if (pid <= 0 || !permit()) return
        val snapshot = list()
        val root = snapshot.firstOrNull { it.pid == pid } ?: return
        if (!permit() || !matches(root, expectedStartTime ?: root.startTime, ownerToken, rootPath)) return
        val tree = descendants(pid, snapshot)
            .mapNotNull { child -> snapshot.firstOrNull { it.pid == child } }
            .asReversed()
        fun still(proc: Proc): Boolean = isCurrent(
            proc.pid,
            proc.startTime,
            ownerToken,
            rootPath.takeIf { proc.pid == root.pid },
        )
        if (permit() && still(root)) signal(pid, OsConstants.SIGTERM)
        val deadline = System.currentTimeMillis() + graceMs
        while (permit() && still(root) && System.currentTimeMillis() < deadline) Thread.sleep(100)
        for (child in tree) if (permit() && still(child)) signal(child.pid, OsConstants.SIGKILL)
        if (permit() && still(root)) signal(pid, OsConstants.SIGKILL)
    }

    fun captureOwnedLineage(
        rootPath: String,
        ownerToken: String?,
        procs: List<Proc> = list(),
        existing: OwnedLineage? = null,
    ): OwnedLineage {
        val lineage = existing ?: OwnedLineage(rootPath, ownerToken)
        if (lineage.rootPath != rootPath || lineage.ownerToken != ownerToken) {
            throw IOException("process owner lineage does not match owner record")
        }
        ownedCandidates(rootPath, ownerToken, procs, lineage)
        return lineage
    }

    private fun referencesRoot(proc: Proc, rootPath: String): Boolean {
        val root = rootPath.trimEnd('/')
        if (root.isBlank()) throw IOException("payload root is blank")
        return proc.cmdline.split(Regex("[\\u0000\\s]+")).any { argument ->
            val value = when {
                argument.startsWith("--payload-root=") -> argument.removePrefix("--payload-root=")
                else -> argument
            }
            value == root || value.startsWith("$root/")
        }
    }

    /**
     * Return only processes that can belong to [rootPath]/[ownerToken]. With a
     * durable owner token, descendants of an exact-token process are candidates
     * too: an unreadable token in that lineage remains fail-closed. Unrelated
     * tokenless processes are deliberately outside the candidate set.
     */
    fun ownedCandidates(
        rootPath: String,
        ownerToken: String?,
        procs: List<Proc> = list(),
        lineage: OwnedLineage? = null,
    ): List<Proc> {
        val snapshot = procs
        lineage?.let {
            if (it.rootPath != rootPath || it.ownerToken != ownerToken) {
                throw IOException("process owner lineage does not match owner record")
            }
            it.unresolvedIdentities.retainAll(it.identities.keys)
            if (it.unresolvedIdentities.isNotEmpty()) it.unresolved = true
        }
        if (ownerToken.isNullOrBlank()) {
            if (lineage?.identities?.isNotEmpty() == true) {
                throw IOException("process owner token is missing")
            }
            // Pre-slot runtimes have no token. Root argv alone is not authority
            // to kill them (or unrelated helpers). It is evidence that the root
            // is NOT quiescent: refuse migration/discard until they have exited.
            if (snapshot.any { referencesRoot(it, rootPath) }) {
                throw IOException("unrecorded payload process may still be running; refusing legacy mutation")
            }
            return emptyList()
        }
        val tracked = ArrayList<Proc>()
        lineage?.identities?.toMap()?.forEach { (pid, expectedStartTime) ->
            val current = snapshot.firstOrNull { it.pid == pid }
            if (current == null) {
                if (!procEntryGone(pid)) {
                    throw IOException("tracked process identity is unresolved")
                }
                lineage?.identities?.remove(pid)
                lineage?.unresolvedIdentities?.remove(pid)
                return@forEach
            }
            if (current.startTime <= 0L) {
                lineage?.unresolvedIdentities?.add(pid)
                lineage?.unresolved = true
                throw IOException("tracked process identity is unresolved")
            }
            if (current.startTime != expectedStartTime) {
                // A different start time proves only that this PID changed.
                // An exact-token replacement can be adopted, but a tokenless,
                // unreadable, or differently-owned process that still refers
                // to the payload root keeps cleanup unresolved.
                if (current.ownerTokenKnown && current.ownerToken == ownerToken) {
                    lineage?.identities?.set(pid, current.startTime)
                    lineage?.unresolvedIdentities?.remove(pid)
                    tracked += current
                    return@forEach
                }
                if (referencesRoot(current, rootPath)) {
                    if (lineage != null) {
                        lineage.identities[pid] = current.startTime
                        lineage.unresolvedIdentities += pid
                        lineage.unresolved = true
                    }
                    throw IOException("PID reuse left an unknown payload-root process")
                }
                lineage?.identities?.remove(pid)
                lineage?.unresolvedIdentities?.remove(pid)
                return@forEach
            }
            if (expectedStartTime <= 0L || !current.ownerTokenKnown || current.ownerToken != ownerToken) {
                if (lineage != null) {
                    lineage.unresolvedIdentities += pid
                    lineage.unresolved = true
                }
                throw IOException("tracked process owner identity is unresolved")
            }
            lineage?.unresolvedIdentities?.remove(pid)
            tracked += current
        }
        if (lineage?.unresolved == true) {
            if (lineage.unresolvedIdentities.isNotEmpty()) {
                throw IOException("process owner lineage is unresolved")
            }
            // Every previously unresolved identity was proven gone or reused;
            // do not keep a durable teardown gate once no unresolved identity remains.
            lineage.unresolved = false
        }
        val exactOwners = snapshot
            .filter { it.ownerTokenKnown && it.ownerToken == ownerToken }
        val currentLineage = exactOwners
            .flatMap { owner -> listOf(owner.pid) + descendants(owner.pid, snapshot) }
            .toSet()
        val unknownRootReferences = snapshot.filter { proc ->
            referencesRoot(proc, rootPath) &&
                !(proc.ownerTokenKnown && proc.ownerToken == ownerToken) &&
                proc.pid !in currentLineage
        }
        if (unknownRootReferences.isNotEmpty()) {
            if (lineage != null) {
                unknownRootReferences.forEach { proc ->
                    if (proc.pid <= 0 || proc.startTime <= 0L) {
                        throw IOException("unknown payload-root process identity is unresolved")
                    }
                    lineage.identities[proc.pid] = proc.startTime
                    lineage.unresolvedIdentities += proc.pid
                }
                lineage.unresolved = true
            }
            throw IOException("unknown process still references payload root")
        }
        val currentCandidates = snapshot.filter { proc ->
            // With a durable owner token, only an exact-token process or a
            // descendant of one is in scope. Ambient tokenless processes that
            // merely mention the same root are not kill authority; a tokenless
            // process inside this exact lineage remains unresolved and fails
            // closed below.
            val tokenMatch = proc.ownerTokenKnown && proc.ownerToken == ownerToken
            val candidate = tokenMatch || proc.pid in currentLineage
            if (!candidate) return@filter false
            if (proc.pid <= 0 || proc.startTime <= 0L || !proc.ownerTokenKnown || proc.ownerToken != ownerToken) {
                if (lineage != null) {
                    if (proc.pid > 0 && proc.startTime > 0L) {
                        lineage.identities[proc.pid] = proc.startTime
                        lineage.unresolvedIdentities += proc.pid
                    }
                    lineage.unresolved = true
                }
                throw IOException("process owner identity is unresolved")
            }
            lineage?.identities?.put(proc.pid, proc.startTime)
            lineage?.unresolvedIdentities?.remove(proc.pid)
            true
        }
        tracked += currentCandidates
        return tracked.distinctBy { it.pid }
    }

    /** Kill leftovers from an earlier run (e.g. after the app process was killed). */
    fun sweep(
        rootPath: String,
        ownerToken: String? = null,
        lineage: OwnedLineage? = null,
        permit: () -> Boolean = { true },
    ): Int {
        var killed = 0
        val snapshot = list()
        val candidates = if (lineage == null) {
            ownedCandidates(rootPath, ownerToken, snapshot)
        } else {
            ownedCandidates(rootPath, ownerToken, snapshot, lineage)
        }
        for (p in candidates) {
            if (permit() && isCurrent(
                    p.pid,
                    p.startTime,
                    ownerToken = ownerToken,
                    rootPath = rootPath.takeIf { ownerToken == null },
                )) {
                signal(p.pid, OsConstants.SIGKILL)
                killed++
            }
        }
        return killed
    }

    private const val LAUNCH_GATE = "IFS= read -r owner || exit 125; " +
        "[ \"\$owner\" = \"\$HERMES_ANDROID_PROCESS_OWNER\" ] || exit 125; exec \"\$@\""
    const val OWNER_ENV = "HERMES_ANDROID_PROCESS_OWNER"
}
