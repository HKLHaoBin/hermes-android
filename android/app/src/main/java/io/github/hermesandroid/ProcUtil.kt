package io.github.hermesandroid

import android.os.Process
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import java.io.File

/** Minimal /proc helpers to find and stop Hermes processes (the runtime and its children). */
object ProcUtil {

    data class Proc(val pid: Int, val ppid: Int, val cmdline: String, val startTime: String, val uid: Int?)
    data class ProcessSnapshot(val processes: List<Proc>, val complete: Boolean)
    data class SweepResult(val killed: Int, val complete: Boolean)

    fun snapshot(): ProcessSnapshot {
        val me = Process.myPid()
        val result = ArrayList<Proc>()
        val entries = File("/proc").list() ?: return ProcessSnapshot(result, false)
        var complete = true
        for (name in entries) {
            val pid = name.toIntOrNull() ?: continue
            if (pid == me) continue
            val stat = try {
                File("/proc/$pid/stat").readText()
            } catch (_: Exception) {
                if (File("/proc/$pid").exists()) complete = false
                continue
            }
            // The comm field may contain spaces/parens; ppid is the 2nd field after the last ')'.
            val tail = stat.substringAfterLast(')').trim().split(Regex("\\s+"))
            val ppid = tail.getOrNull(1)?.toIntOrNull()
            if (ppid == null) {
                if (File("/proc/$pid").exists()) complete = false
                continue
            }
            val startTime = tail.getOrNull(19)
            if (startTime == null) {
                if (File("/proc/$pid").exists()) complete = false
                continue
            }
            val status = try {
                File("/proc/$pid/status").readLines()
            } catch (_: Exception) {
                if (File("/proc/$pid").exists()) complete = false
                continue
            }
            val uid = status.firstOrNull { it.startsWith("Uid:") }
                ?.trim()
                ?.split(Regex("\\s+"))
                ?.getOrNull(1)
                ?.toIntOrNull()
            if (uid == null) {
                if (File("/proc/$pid").exists()) complete = false
                continue
            }
            val cmd = try {
                File("/proc/$pid/cmdline").readBytes().toString(Charsets.UTF_8).replace('\u0000', ' ').trim()
            } catch (_: Exception) {
                if (File("/proc/$pid").exists()) complete = false
                ""
            }
            result.add(Proc(pid, ppid, cmd, startTime, uid))
        }
        return ProcessSnapshot(result, complete)
    }

    fun list(): List<Proc> = snapshot().processes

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
     * The direct child of this app process running [exe]. Retries briefly: right after
     * fork the child's cmdline is still empty, and under ARM translation it is prefixed
     * by the translator, so match with contains().
     */
    private fun launchMarkerState(pid: Int, marker: String): Boolean? = try {
        File("/proc/$pid/environ").readBytes()
            .toString(Charsets.UTF_8)
            .contains("HERMES_ANDROID_LAUNCH_ID=$marker\u0000")
    } catch (_: Exception) {
        if (!File("/proc/$pid").exists()) false else null
    }

    private fun launchMarkerValue(pid: Int): String? = try {
        val fields = File("/proc/$pid/environ").readBytes()
            .toString(Charsets.UTF_8)
            .split('\u0000')
        fields.firstOrNull { it.startsWith("HERMES_ANDROID_LAUNCH_ID=") }
            ?.removePrefix("HERMES_ANDROID_LAUNCH_ID=")
            ?.takeIf { it.isNotEmpty() }
    } catch (_: Exception) {
        null
    }

    private fun hasLaunchMarker(pid: Int, marker: String): Boolean = launchMarkerState(pid, marker) == true

    fun findChild(exe: String, launchMarker: String? = null): Int? {
        repeat(30) {
            val observed = snapshot()
            if (!observed.complete) {
                Thread.sleep(100)
                return@repeat
            }
            observed.processes.firstOrNull {
                it.ppid == Process.myPid() &&
                    it.uid == Process.myUid() &&
                    it.cmdline.contains(exe) &&
                    (launchMarker == null || launchMarkerState(it.pid, launchMarker) == true)
            }?.let { return it.pid }
            Thread.sleep(100)
        }
        return null
    }

    fun isOwnedChild(pid: Int, exe: String, launchMarker: String): Boolean {
        val observed = snapshot()
        if (!observed.complete) return false
        return observed.processes.any {
            it.pid == pid &&
            it.ppid == Process.myPid() &&
                it.uid == Process.myUid() &&
                it.cmdline.contains(exe) &&
                launchMarkerState(it.pid, launchMarker) == true
        }
    }

    private fun launchProcesses(launchMarker: String, processIdentity: String? = null): ProcessSnapshot {
        val observed = snapshot()
        if (!observed.complete) return ProcessSnapshot(emptyList(), false)
        val matches = ArrayList<Proc>()
        for (proc in observed.processes) {
            if (proc.uid == null) {
                val markerState = launchMarkerState(proc.pid, launchMarker)
                if (markerState != false) return ProcessSnapshot(emptyList(), false)
                continue
            }
            if (proc.uid != Process.myUid()) continue
            if (processIdentity != null && !proc.cmdline.contains(processIdentity)) continue
            val markerState = launchMarkerState(proc.pid, launchMarker)
                ?: return ProcessSnapshot(emptyList(), false)
            if (markerState) matches.add(proc)
        }
        return ProcessSnapshot(matches, true)
    }

    fun hasLaunchProcesses(launchMarker: String, processIdentity: String? = null): Boolean {
        val observed = launchProcesses(launchMarker, processIdentity)
        return !observed.complete || observed.processes.isNotEmpty()
    }

    fun stopMatchingLaunch(launchMarker: String, processIdentity: String? = null): Boolean {
        val matches = launchProcesses(launchMarker, processIdentity)
        if (!matches.complete) return false
        if (matches.processes.isEmpty()) return true
        val stopped = matches.processes.firstOrNull()?.let { stopTree(it.pid, launchMarker) } == true
        val remaining = launchProcesses(launchMarker, processIdentity)
        return stopped && remaining.complete && remaining.processes.isEmpty()
    }

    fun stopMatchingChildren(exe: String, launchMarker: String): Int {
        val observed = snapshot()
        if (!observed.complete) return -1
        val matches = observed.processes.filter {
            it.ppid == Process.myPid() &&
                it.uid == Process.myUid() &&
                it.cmdline.contains(exe) &&
                launchMarkerState(it.pid, launchMarker) == true
        }
        matches.firstOrNull()?.let { stopTree(it.pid, launchMarker) }
        return matches.size
    }

    fun alive(pid: Int): Boolean = pid > 0 && File("/proc/$pid").exists()

    fun signal(pid: Int, sig: Int) {
        if (pid <= 0 || pid == Process.myPid()) return
        try {
            Os.kill(pid, sig)
        } catch (_: ErrnoException) {
        }
    }

    private fun signalVerified(proc: Proc, launchMarker: String, sig: Int, requireMarker: Boolean = true) {
        val observed = snapshot()
        if (!observed.complete) return
        val current = observed.processes.firstOrNull {
            it.pid == proc.pid &&
                it.uid == Process.myUid() &&
                it.startTime == proc.startTime &&
                (launchMarkerState(it.pid, launchMarker)?.let { markerState ->
                    markerState || !requireMarker
                } == true)
        } ?: return
        signal(current.pid, sig)
    }

    fun stopTree(pid: Int, launchMarker: String, graceMs: Long = 8000): Boolean {
        if (pid <= 0) return false
        val firstSnapshot = snapshot()
        if (!firstSnapshot.complete) return false
        val root = firstSnapshot.processes.firstOrNull {
            it.pid == pid &&
                it.uid == Process.myUid() &&
                launchMarkerState(it.pid, launchMarker) == true
        } ?: return false
        val expectedStarts = linkedMapOf(pid to root.startTime)
        fun currentOwned(): ProcessSnapshot {
            val current = snapshot()
            if (!current.complete) return ProcessSnapshot(emptyList(), false)
            val descendantPids = descendants(pid, current.processes).toSet()
            val owned = ArrayList<Proc>()
            for (proc in current.processes) {
                val isRoot = proc.pid == pid
                val isKnown = expectedStarts.containsKey(proc.pid)
                val isDescendant = descendantPids.contains(proc.pid)
                if (!isRoot && !isKnown && !isDescendant) continue
                if (proc.uid != Process.myUid()) return ProcessSnapshot(emptyList(), false)
                val markerState = launchMarkerState(proc.pid, launchMarker)
                    ?: return ProcessSnapshot(emptyList(), false)
                if (isRoot && !markerState) return ProcessSnapshot(emptyList(), false)
                val expected = expectedStarts[proc.pid]
                if (expected == null) {
                    expectedStarts[proc.pid] = proc.startTime
                    owned.add(proc)
                } else if (expected == proc.startTime) {
                    owned.add(proc)
                } else if (isDescendant) {
                    expectedStarts[proc.pid] = proc.startTime
                    owned.add(proc)
                }
            }
            return ProcessSnapshot(owned, true)
        }
        var owned = currentOwned()
        if (!owned.complete) return false
        owned.processes.forEach {
            signalVerified(it, launchMarker, OsConstants.SIGTERM, requireMarker = it.pid == root.pid)
        }
        val deadline = System.currentTimeMillis() + graceMs
        while (owned.processes.isNotEmpty() && System.currentTimeMillis() < deadline) {
            owned = currentOwned()
            if (!owned.complete) return false
            owned.processes.forEach {
                signalVerified(it, launchMarker, OsConstants.SIGTERM, requireMarker = it.pid == root.pid)
            }
            Thread.sleep(100)
        }
        repeat(3) {
            owned = currentOwned()
            if (!owned.complete) return false
            if (owned.processes.isEmpty()) return true
            owned.processes.forEach {
                signalVerified(it, launchMarker, OsConstants.SIGKILL, requireMarker = it.pid == root.pid)
            }
            Thread.sleep(100)
        }
        owned = currentOwned()
        return owned.complete && owned.processes.isEmpty()
    }

    /** Kill leftovers from an earlier run (e.g. after the app process was killed). */
    fun sweep(rootPath: String): SweepResult {
        fun candidates(): Pair<List<Pair<Proc, String>>, Boolean> {
            val observed = snapshot()
            if (!observed.complete) return emptyList<Pair<Proc, String>>() to false
            val result = ArrayList<Pair<Proc, String>>()
            for (proc in observed.processes.filter { it.cmdline.contains(rootPath) }) {
                if (proc.uid == null) return emptyList<Pair<Proc, String>>() to false
                if (proc.uid != Process.myUid()) continue
                val marker = launchMarkerValue(proc.pid) ?: return emptyList<Pair<Proc, String>>() to false
                result.add(proc to marker)
            }
            return result to true
        }

        fun signalVerified(proc: Proc, marker: String): Boolean {
            val observed = snapshot()
            if (!observed.complete) return false
            val current = observed.processes.firstOrNull {
                it.pid == proc.pid &&
                    it.uid == Process.myUid() &&
                    it.startTime == proc.startTime &&
                    it.cmdline.contains(rootPath)
            } ?: return true
            if (launchMarkerValue(current.pid) != marker) return false
            signal(current.pid, OsConstants.SIGKILL)
            return true
        }

        var killed = 0
        repeat(4) {
            val (observed, complete) = candidates()
            if (!complete) return SweepResult(killed, false)
            if (observed.isEmpty()) return SweepResult(killed, true)
            for ((proc, marker) in observed) {
                if (!signalVerified(proc, marker)) return SweepResult(killed, false)
                killed++
            }
            Thread.sleep(100)
        }
        val (remaining, complete) = candidates()
        return SweepResult(killed, complete && remaining.isEmpty())
    }
}
