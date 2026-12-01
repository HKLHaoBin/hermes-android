"""Source/static seam contracts; these do not execute Android or Kotlin."""
from pathlib import Path
import re
import unittest

try:
    from scripts.kotlin_source_contract import require_body
except ModuleNotFoundError:
    from kotlin_source_contract import require_body

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"


def method(source: str, name: str) -> str:
    source = source.replace("\r\n", "\n")
    start = re.search(r"(?m)^    (?:(?:private|override) )?fun " + re.escape(name) + r"\(", source)
    if start is None:
        raise AssertionError(f"missing method {name}")
    following = re.search(r"(?m)^    (?:private )?fun \w+\(", source[start.end():])
    end = start.end() + following.start() if following else len(source)
    return source[start.start():end]


# Complete production bodies, not an executable Python copy of the rewrite.
# Keeping UTF-8 conversion, byte matching, replacement dataflow, no-follow IO,
# fsync/mode preservation and rename in this one contract makes a Kotlin-only
# regression fail the permitted static gate. Native/Kotlin execution is pending.
LEGACY_REWRITE_BODIES = {
    "replaceByteSequence": '''
        if (old.isEmpty()) return source
        val output = ByteArrayOutputStream(source.size)
        var index = 0
        while (index < source.size) {
            val matches = index + old.size <= source.size && old.indices.all { source[index + it] == old[it] }
            if (matches) {
                output.write(replacement)
                index += old.size
            } else {
                output.write(source[index].toInt())
                index += 1
            }
        }
        return output.toByteArray()
    ''',
    "rewriteBytes": '''
        var result = source
        for ((old, replacement) in replacements) {
            if (old.isNotEmpty()) {
                result = replaceByteSequence(
                    result,
                    old.toByteArray(Charsets.UTF_8),
                    replacement.toByteArray(Charsets.UTF_8),
                )
            }
        }
        return result
    ''',
    "readNoFollowBytes": '''
        val file = safeChild(root, relative)
        if (!FileTools.exists(file)) return null
        if (!isRegularNonSymlinkFile(file)) throw IOException("payload metadata is not a regular file")
        return file.readBytes()
    ''',
    "writeAtomicNoFollowBytes": '''
        val file = safeChild(root, relative)
        if (FileTools.isSymlink(file)) throw IOException("refusing to replace symlink metadata")
        if (FileTools.exists(file) && !isRegularNonSymlinkFile(file)) {
            throw IOException("refusing to replace special metadata")
        }
        val parent = file.parentFile ?: throw IOException("metadata path has no parent")
        parent.mkdirs()
        val existingMode = if (FileTools.exists(file)) Os.lstat(file.absolutePath).st_mode and MODE_MASK else null
        val temp = File(parent, ".${file.name}.tmp-${UUID.randomUUID()}")
        if (FileTools.exists(temp)) throw IOException("metadata temp path already exists")
        FileOutputStream(temp).use { output ->
            output.write(content)
            output.fd.sync()
        }
        existingMode?.let {
            try {
                Os.chmod(temp.absolutePath, it)
            } catch (error: ErrnoException) {
                throw IOException("无法保留 payload metadata mode", error)
            }
        }
        if (FileTools.isSymlink(temp)) throw IOException("metadata temp path became symlink")
        if (FileTools.isSymlink(file)) throw IOException("metadata path became symlink")
        if (!temp.renameTo(file)) throw IOException("无法原子写入 payload metadata")
    ''',
    "rewriteLegacyPaths": '''
        ensureCanonicalInside(filesDir, destination)
        val placeholders = manifest.getJSONObject("placeholders")
        val rootPh = placeholders.optString("root")
        val prefixPh = placeholders.optString("prefix")
        val prefixDir = "$destination/" + placeholders.optString("prefix_dir", "prefix")
        fun resolve(value: String): String {
            var result = value.replace(legacyPath, destination.absolutePath)
            if (rootPh.isNotEmpty()) result = result.replace(rootPh, destination.absolutePath)
            if (prefixPh.isNotEmpty()) result = result.replace(prefixPh, prefixDir)
            return result
        }
        val rewrite = manifest.optJSONArray("rewrite")
        if (rewrite != null) {
            for (i in 0 until rewrite.length()) {
                val relative = rewrite.getString(i)
                val oldBytes = readNoFollowBytes(destination, relative) ?: continue
                val fixedBytes = rewriteBytes(
                    oldBytes,
                    listOf(
                        legacyPath to destination.absolutePath,
                        rootPh to destination.absolutePath,
                        prefixPh to prefixDir,
                    ),
                )
                if (!fixedBytes.contentEquals(oldBytes)) {
                    writeAtomicNoFollowBytes(destination, relative, fixedBytes)
                }
            }
        }
        val links = manifest.optJSONArray("symlinks")
        if (links != null) {
            for (i in 0 until links.length()) {
                val pair = links.getJSONArray(i)
                val link = safeLink(destination, pair.getString(0))
                val expected = resolve(pair.getString(1))
                val current = try {
                    Os.readlink(link.absolutePath)
                } catch (error: ErrnoException) {
                    if (error.errno == OsConstants.ENOENT) null
                    else throw IOException("无法读取旧运行环境 symlink", error)
                } catch (error: SecurityException) {
                    throw IOException("无法读取旧运行环境 symlink", error)
                }
                if (current != expected) {
                    if (!validateSymlinkTarget(destination, pair.getString(0), expected)) {
                        throw IOException("legacy symlink target escapes payload destination")
                    }
                    if (FileTools.exists(link)) FileTools.deleteTree(link)
                    link.parentFile?.mkdirs()
                    ensureCanonicalInside(filesDir, link.parentFile ?: destination)
                    Os.symlink(expected, link.absolutePath)
                }
            }
        }
    ''',
}


class SecurityRepairContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = (JAVA / "HermesService.kt").read_text(encoding="utf-8")
        cls.installer = (JAVA / "PayloadInstaller.kt").read_text(encoding="utf-8")
        cls.procutil = (JAVA / "ProcUtil.kt").read_text(encoding="utf-8")
        cls.runtime_env = (JAVA / "RuntimeEnv.kt").read_text(encoding="utf-8")
        cls.workflow = (ROOT / ".github/workflows/build-apk.yml").read_text(encoding="utf-8")
        cls.kotlin_build = (ROOT / "android/build.gradle.kts").read_text(encoding="utf-8")

    def test_parent_surfaces_and_gates_are_restored(self):
        for relative in (
            "scripts/test_capabilities.py",
            "android/app/src/main/java/io/github/hermesandroid/JobLedger.kt",
            "scripts/test_job_ledger_contract.py",
            "scripts/test_job_ledger_source.py",
            "docs/job-ledger.md",
        ):
            self.assertTrue((ROOT / relative).is_file(), relative)
        for needle in (
            "scripts.test_capabilities",
            "scripts.test_job_ledger_contract",
            "scripts.test_job_ledger_source",
            "python3 scripts/issue7_integration_gate.py",
        ):
            self.assertIn(needle, self.workflow)
        runtime = (JAVA / "HermesRuntime.kt").read_text(encoding="utf-8")
        ui = (ROOT / "android/app/src/main/assets/ui/index.html").read_text(encoding="utf-8")
        app = (ROOT / "android/app/src/main/assets/ui/app.js").read_text(encoding="utf-8")
        self.assertIn('put("capabilities", capabilitiesJson())', runtime)
        self.assertIn('id="capabilities"', ui)
        self.assertIn("renderCapabilities", app)

    def test_service_serializes_commands_and_fences_teardown(self):
        start = method(self.service, "onStartCommand")
        self.assertIn("synchronized(lifecycleLock)", start)
        self.assertIn("commandGeneration += 1L", start)
        self.assertIn("pendingStart = true", start)
        self.assertIn("else if (worker?.isAlive != true)", start)
        self.assertIn("requestTeardownLocked(startId, restart = false)", start)
        self.assertIn("requestTeardownLocked(startId, restart = true)", start)
        self.assertIn("processWideTeardownRequested", self.service)
        self.assertIn("processWideCommandGeneration", self.service)
        self.assertIn("processWideCommandLock", self.service)
        self.assertIn("processWideTeardownOwner", self.service)
        self.assertIn("CountDownLatch", self.service)
        self.assertIn("EXTRA_TEARDOWN_HANDOFF", self.service)
        self.assertIn("!processWideTeardownFence.isHeldByCurrentThread))) {", start)
        teardown = method(self.service, "teardownLoop")
        self.assertIn("var generationMatched = false", teardown)
        self.assertNotIn("if (generation != activeTeardownGeneration) continue", teardown)
        self.assertIn("continue", teardown)
        self.assertIn("launchLocked()", teardown)
        self.assertIn("stopSelfResult(teardownStartId)", teardown)
        stop = method(self.service, "stopRuntime")
        self.assertIn("generation: Long", stop)
        self.assertIn("stopSelfWhenDone: Boolean", stop)
        self.assertIn("processWideTeardownFence.lock()", stop)
        self.assertIn("quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)", stop)
        self.assertIn("releaseProcessWideTeardown(teardownLease.epoch, success, stopSelfWhenDone", stop)
        self.assertLess(stop.index("ownerIsCurrentLocked(owner)"), stop.index("ProcUtil.stopTree"))
        self.assertNotIn("stopSelf()", self.service)
        self.assertIn("worker?.join()", stop)
        self.assertIn("ProcessOwner", self.service)
        self.assertIn("ownerIsCurrentLocked", self.service)
        self.assertIn("proc?.isAliveCompat() == true", stop)
        self.assertNotIn("if (target > 0) ProcUtil.stopTree", stop)
        auto = method(self.service, "scheduleAutoRestart")
        self.assertIn("failedWorker.join()", auto)
        self.assertIn("autoRestartOwnerGeneration", auto)
        self.assertIn("latestCommand == Command.START", auto)
        self.assertIn("worker === failedWorker", auto)
        self.assertNotIn("pendingStart = true", auto)
        self.assertIn('id("org.jetbrains.kotlin.android") version "2.0.21"', self.kotlin_build)

    def test_process_owner_pid_and_each_kill_phase_are_identity_fenced(self):
        self.assertNotIn("findChild(", self.service)
        self.assertIn("findOwnedChild(ownerToken)", self.service)
        self.assertIn("startTime", self.service)
        self.assertIn("ownerToken", self.service)
        self.assertIn("ProcUtil.isCurrent(", self.service)
        self.assertIn("expectedStartTime = owner.startTime", self.service)
        self.assertIn("ownerToken = owner.ownerToken", self.service)
        self.assertIn("rootPath = owner.root", self.service)
        self.assertIn("expectedStartTime: Long?", self.procutil)
        self.assertIn("while (permit() && still(root)", self.procutil)
        self.assertIn("for (child in tree) if (permit() && still(child))", self.procutil)
        self.assertIn("rootPath = rootPath.takeIf { ownerToken == null }", self.procutil)

    def test_invalid_delayed_handoff_cannot_remove_newer_foreground_state(self):
        start = self.service[self.service.index("override fun onStartCommand") : self.service.index("override fun onDestroy")]
        rejected = start[start.index("if (syntheticHandoff && !acceptTeardownHandoff(intent))"):]
        rejected_body = rejected.split("return START_NOT_STICKY", 1)[0]
        self.assertIn("startForeground(NOTIFICATION_ID, notification())", start)
        self.assertLess(start.index("startForeground(NOTIFICATION_ID, notification())"), start.index("acceptTeardownHandoff(intent)"))
        self.assertIn("canStopRejectedHandoff", rejected_body)
        self.assertIn("stopForegroundCompat", rejected_body)
        self.assertIn("stopSelfResult(startId)", rejected_body)
        self.assertIn("ignoreDestroyForRejectedHandoff = true", rejected_body)
        destroy = method(self.service, "onDestroy")
        self.assertIn("ignoreDestroyForRejectedHandoff", destroy)
        self.assertIn("serviceProcessCommandGeneration", destroy)
        self.assertIn("processWideTeardownOwner", destroy)
        self.assertIn("processWideStartHandoffClaimedByThisService()", self.service)
        self.assertNotIn("processWideStartHandoffClaimed()", self.service)

    def test_stop_removes_foreground_only_after_stop_self_result(self):
        teardown = method(self.service, "teardownLoop")
        await_handoff = method(self.service, "awaitTeardownHandoff")
        self.assertIn("if (stopSelfResult(teardownStartId))", teardown)
        self.assertIn("if (stopSelfResult(startId))", await_handoff)
        self.assertLess(teardown.index("stopSelfResult(teardownStartId)"), teardown.index("stopForegroundCompat()"))
        self.assertLess(await_handoff.index("stopSelfResult(startId)"), await_handoff.index("stopForegroundCompat()"))
        self.assertNotIn("if (command == Command.STOP) stopForegroundCompat()", method(self.service, "onStartCommand"))

    def test_teardown_failure_preserves_newer_start_with_generation_cas(self):
        self.assertIn("commandGeneration: Long", self.service)
        self.assertIn("capturePendingStart", self.service)
        self.assertIn("consumePendingStart", self.service)
        self.assertIn("compareAndSet", self.service)
        self.assertIn("preservePendingStart", self.service)
        teardown = method(self.service, "teardownLoop")
        await_handoff = method(self.service, "awaitTeardownHandoff")
        self.assertIn("preservePendingStart", teardown)
        self.assertIn("preservePendingStart", await_handoff)
        self.assertNotIn("pendingStart = false\n                    pendingRestart = false\n                    stopping = true\n                    teardownInProgress = false", teardown)

    def test_replacement_waits_for_old_worker_exit_and_cleanup(self):
        self.assertIn("scheduleLaunchAfterWorkerExit", self.service)
        self.assertIn("retiredWorker.join()", self.service)
        finish = method(self.service, "finishRuntimeWorker")
        self.assertNotIn("launchLocked()", finish)
        release = method(self.service, "releaseProcessWideTeardown")
        self.assertIn("workerToWait.join()", release)
        self.assertIn("finalizeProcessWideTeardown(epoch, success, stopSelfWhenDone)", release)

    def test_running_cookie_publication_is_one_lifecycle_cas(self):
        run = method(self.service, "runRuntime")
        publish = method(self.service, "publishRunningIfCurrent")
        self.assertIn("publishRunningIfCurrent", run)
        self.assertIn("synchronized(lifecycleLock)", publish)
        self.assertIn("isProcessCommandCurrent(processCommandGeneration)", publish)
        self.assertIn("ownerIsCurrentLocked(owner)", publish)
        self.assertLess(publish.index("installer.markHealthy"), publish.index("HermesRuntime.update"))
        self.assertIn("expectedPendingGeneration", publish)

    def test_cancellation_rollback_is_fenced_to_its_pending_generation(self):
        rollback = method(self.installer, "rollbackWithCommit")
        self.assertIn("expectedPendingGeneration: Long?", rollback)
        self.assertIn("expectedPendingGeneration", rollback)
        self.assertIn("expectedGeneration", self.installer)
        self.assertIn("expectedPendingGeneration", self.service)
        self.assertIn("InstallCancelledException", self.installer)
        self.assertIn("expectedPendingGeneration = cancellation.expectedPendingGeneration", self.service)
        self.assertIn("expectedPendingGeneration = expectedPendingGeneration", self.service)

    def test_teardown_fence_blocks_replacement_until_root_sweep_finishes(self):
        self.assertIn("private val processWideTeardownFence = ReentrantLock(true)", self.service)
        self.assertIn("markProcessWideTeardownRequested()", self.service)
        self.assertIn("finishRuntimeWorker()", self.service)
        stop = method(self.service, "stopRuntime")
        self.assertLess(stop.index("worker?.join()"), stop.index("quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)"))
        self.assertLess(stop.index("quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)"), stop.index("phase = HermesRuntime.Phase.STOPPED"))
        self.assertIn("payload-stop-failed", self.service)

    def test_teardown_handoff_is_atomic_and_failed_cleanup_can_be_retried(self):
        self.assertIn("TeardownLease", self.service)
        self.assertIn("attachToTeardownLocked", self.service)
        self.assertIn("awaitTeardownHandoff", self.service)
        self.assertIn("if (!restart && stopSelfWhenDone) attachToTeardownLocked", self.service)
        self.assertIn("claimAutoRestart", self.service)
        self.assertIn("processWideTeardownFailed", self.service)
        self.assertIn("scheduleFailedTeardownRetry", self.service)
        teardown = method(self.service, "teardownLoop")
        self.assertIn("teardownInProgress = false", teardown)
        self.assertIn("return teardownLease.result.get() == true", self.service)

    def test_repeated_activity_start_is_idempotent_for_live_worker(self):
        start = method(self.service, "onStartCommand")
        self.assertIn("val liveWorkerStart = command == Command.START", start)
        self.assertIn("if (!syntheticHandoff && !liveWorkerStart)", start)
        self.assertIn("recordProcessCommand(command)", start)
        self.assertIn("else if (worker?.isAlive != true)", start)
        self.assertIn("acceptTeardownHandoff", self.service)

    def test_manifest_matches_all_links_and_requires_existing_regular_launcher(self):
        validate = method(self.installer, "validateManifestEntries")
        target = method(self.installer, "validateSymlinkTarget")
        self.assertIn("val actualSymlinkPaths = actualSymlinkPaths(slot)", validate)
        self.assertIn("if (actualSymlinkPaths != symlinkPaths) return false", validate)
        self.assertIn("if (launcher in symlinkPaths) return false", validate)
        self.assertIn("isRegularNonSymlinkFile(launcherFile)", validate)
        self.assertIn("if (FileTools.stat(targetFile) == null) return false", target)
        self.assertIn("logicalRoot: File = root", target)
        self.assertIn("OsConstants.S_ISREG(targetMode)", target)
        self.assertIn("OsConstants.S_ISLNK(targetMode)", target)
        self.assertIn("private fun isRegularNonSymlinkFile", self.installer)
        self.assertIn("requireSlotEntrypoint(root, pythonRelative, executable = true)", self.runtime_env)
        self.assertIn("requireSlotEntrypoint(root, \"webui/android_webui.py\", executable = false)", self.runtime_env)
        self.assertIn("runtime entrypoint escapes slot", self.runtime_env)

    def test_extraction_validates_internal_links_against_staging_before_promotion(self):
        install = method(self.installer, "install")
        self.assertIn("fun resolve(value: String, root: File)", install)
        self.assertIn("val target = resolve(pair.getString(1), candidate)", install)
        self.assertIn("val stagedTarget = resolve(pair.getString(1), staging)", install)
        self.assertIn("validateSymlinkTarget(staging, pair.getString(0), stagedTarget)", install)
        self.assertLess(install.index("validateSymlinkTarget(staging, pair.getString(0), stagedTarget)"),
                        install.index("Os.symlink(target, link.absolutePath)"))
        self.assertIn("if (!validateSlot(candidate, manifest))", install)
        self.assertIn("child.name == INTEGRITY_FILE", self.installer)
        self.assertIn("payload metadata is not a regular file", self.installer)
        self.assertIn("payload path traverses special file", self.installer)
        self.assertIn("拒绝写入特殊 state metadata", self.installer)

    def test_legacy_migration_retry_uses_persisted_migrated_manifest(self):
        finish = method(self.installer, "finishLegacyMigration")
        self.assertIn('put("legacy_migrated", true)', finish)
        self.assertIn("validateSlot(destination, migratedManifest)", finish)
        self.assertLess(finish.index("val migratedManifest"), finish.index("if (stateActive != null)"))
        self.assertLess(finish.index("writeState(id, null, pending = false"), finish.rindex("deleteLegacyMarkerOrRecord(id)"))
        self.assertIn("deleteLegacyMarkerOrRecord", finish)
        self.assertIn("migration-marker-pending-delete", self.installer)

    def test_legacy_rewrite_uses_the_production_byte_and_file_seams(self):
        # This checks the complete Android implementation and its file-write
        # path, not the portable smoke installer or a Python byte-replace copy.
        for name, expected in LEGACY_REWRITE_BODIES.items():
            with self.subTest(seam=name):
                require_body(self.installer, name, expected)

    def test_legacy_rewrite_contract_rejects_kotlin_only_regressions(self):
        mutations = (
            ("replaceByteSequence", "output.write(replacement)", "output.write(old)"),
            ("replaceByteSequence", "index += old.size", "index += 1"),
            ("replaceByteSequence", "output.write(source[index].toInt())", "output.write(0)"),
            ("rewriteBytes", "old.toByteArray(Charsets.UTF_8)", "old.toByteArray(Charsets.ISO_8859_1)"),
            ("rewriteBytes", "replacement.toByteArray(Charsets.UTF_8)", "replacement.toByteArray(Charsets.ISO_8859_1)"),
            ("rewriteBytes", "result = replaceByteSequence(", "replaceByteSequence("),
            ("readNoFollowBytes", "return file.readBytes()", "return file.readText().toByteArray()"),
            ("readNoFollowBytes", "safeChild(root, relative)", "File(root, relative)"),
            ("rewriteLegacyPaths", "rootPh to destination.absolutePath", "rootPh to legacyPath"),
            ("rewriteLegacyPaths", "prefixPh to prefixDir", "prefixPh to legacyPath"),
            ("rewriteLegacyPaths", "writeAtomicNoFollowBytes(destination, relative, fixedBytes)",
             "writeAtomicNoFollowBytes(destination, relative, oldBytes)"),
            ("rewriteLegacyPaths", "writeAtomicNoFollowBytes(destination, relative, fixedBytes)",
             "File(destination, relative).writeBytes(fixedBytes)"),
            ("writeAtomicNoFollowBytes", "output.write(content)", "output.write(content.toString().toByteArray())"),
            ("writeAtomicNoFollowBytes", "output.fd.sync()", ""),
            ("writeAtomicNoFollowBytes", "Os.chmod(temp.absolutePath, it)", ""),
            ("writeAtomicNoFollowBytes", "if (!temp.renameTo(file))", "if (temp.renameTo(file))"),
        )
        for name, before, after in mutations:
            with self.subTest(seam=name, mutation=before):
                actual = method(self.installer, name)
                self.assertIn(before, actual)
                with self.assertRaisesRegex(AssertionError, "production token contract changed"):
                    require_body(actual.replace(before, after, 1), name, LEGACY_REWRITE_BODIES[name])

    def test_full_body_contract_ignores_only_whitespace_and_comments(self):
        fixture = 'fun bytes() { val x = "内容-π } // not a comment"; emit(x) }'
        require_body(fixture, "bytes", 'val x = "内容-π } // not a comment"; emit(x)')
        require_body(fixture.replace("emit(x)", "/* ignored } */ emit( x ) // ignored\n"),
                     "bytes", 'val x = "内容-π } // not a comment"; emit(x)')
        with self.assertRaisesRegex(AssertionError, "production token contract changed"):
            require_body(fixture.replace("内容-π", "内容-?"), "bytes",
                         'val x = "内容-π } // not a comment"; emit(x)')

    def test_workflow_keeps_contract_command_continuation_intact(self):
        continuation = "scripts.test_issue7_smoke_contract " + "\\" + "\n" + "            scripts.test_issue7_parent_gate"
        self.assertIn(
            continuation,
            self.workflow,
        )

    def test_retained_slots_have_complete_integrity_validation(self):
        reuse = method(self.installer, "canReuseSlot")
        self.assertIn("validateSlot(candidate, manifest)", reuse)
        self.assertIn(".payload_integrity.json", self.installer)
        self.assertIn("slotContentDigest", self.installer)
        self.assertIn("manifest_sha256", self.installer)
        self.assertIn("content_sha256", self.installer)
        self.assertIn("validateManifestEntries", self.installer)
        self.assertIn("MODE_MASK", self.installer)
        self.assertIn("EXECUTE_BITS", self.installer)
        self.assertIn("entry.mode.toString(8)", self.installer)
        self.assertIn("out += ContentEntry(relative, 'D', current, mode = mode)", self.installer)
        self.assertIn("hasExecuteBit", self.installer)
        self.assertIn("validateSymlinkTarget", self.installer)
        self.assertIn('arrayOf("python", "repo", "site")', self.installer)
        self.assertNotIn("candidate.exists()", self.installer)

    def test_corrupt_active_payload_is_quarantined_before_staging(self):
        install = method(self.installer, "install")
        self.assertIn("quarantineInvalidActive", install)
        self.assertIn("beforeDiscard", install)

    def test_legacy_migration_uses_no_follow_metadata_and_proven_manifest(self):
        migration = method(self.installer, "migrateLegacy")
        finish = method(self.installer, "finishLegacyMigration")
        rewrite = method(self.installer, "rewriteLegacyPaths")
        self.assertIn("legacyManifestOrNull", migration + finish)
        self.assertIn("readNoFollowText", self.installer)
        self.assertIn("readNoFollowBytes", rewrite)
        self.assertIn("writeAtomicNoFollow", self.installer)
        self.assertIn("existingMode", self.installer)
        self.assertIn("Os.chmod(temp.absolutePath, it)", self.installer)
        self.assertIn("FileTools.isSymlink", self.installer)
        self.assertNotIn(".writeText(", rewrite)
        self.assertNotIn(".writeBytes(", rewrite)
        self.assertNotIn(".readBytes(", rewrite)
        self.assertNotIn("JSONObject(manifest.toString()).apply", finish)
        self.assertIn("if (legacyManifest == null) {", migration)
        self.assertIn("app/payload-manifest.json", self.installer)
        self.assertIn("app/payload_manifest.json", self.installer)
        self.assertIn("payload_manifest", self.installer)
        self.assertIn("NO_TRUSTED_MANIFEST", self.installer)
        self.assertIn("legacy-status", self.installer)
        runtime = (JAVA / "HermesRuntime.kt").read_text(encoding="utf-8")
        self.assertIn("legacyMigrationStatus", runtime)
        self.assertIn('put("legacyMigrationStatus", s.legacyMigrationStatus)', runtime)
        self.assertIn('"legacy-no-fallback"', self.service)

    def test_activation_validates_current_active_and_candidate_again(self):
        install = method(self.installer, "install")
        activate = method(self.installer, "activateExisting")
        self.assertIn("val activeId = current", install)
        self.assertIn("quarantineInvalidActive(activeId", install)
        self.assertIn("!validateSlot(candidate, manifest)", install)
        self.assertIn("activateExisting(", install)
        self.assertIn("activationLock = activationLock", install)
        self.assertIn("refusing to activate unverified candidate", activate)
        self.assertIn("refusing to retain unverified active slot", activate)
        prune = method(self.installer, "pruneSlots")
        self.assertIn("val validActive", prune)
        self.assertIn("val validPrevious", prune)
        self.assertIn("quiescence callback required", prune)

    def test_orphan_cleanup_uses_durable_owner_identity_in_addition_to_cmdline(self):
        self.assertIn("ownerToken: String?", self.procutil)
        self.assertIn("readOwnerToken(pid)", self.procutil)
        self.assertIn("ownerToken: String?", self.procutil[self.procutil.index("fun sweep"):])
        self.assertIn("ownerToken", self.service)
        self.assertIn("processOwnerRecord", self.service)
        self.assertIn("writeProcessOwnerRecord", self.service)
        self.assertIn("readProcessOwnerRecord", self.service)
        self.assertIn("ProcUtil.sweep(root, ownerToken = ownerToken", self.service)
        self.assertIn("current.ownerToken != ownerToken", self.procutil)
        self.assertIn("ownerToken = ownerToken", self.service)


if __name__ == "__main__":
    unittest.main()
