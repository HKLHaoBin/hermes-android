"""Focused source contracts for the reviewed Android rollback operations.

These inspect production ordering without compiling/executing Kotlin. The
portable state tests complement them; neither is an Android runtime result.
"""
from pathlib import Path
import re
import unittest

try:
    from scripts.kotlin_source_contract import block_after, body, launch_gate, position, require_body, require_order, require_tokens, tokens
except ModuleNotFoundError:
    from kotlin_source_contract import block_after, body, launch_gate, position, require_body, require_order, require_tokens, tokens

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"


def method(source: str, name: str) -> str:
    source = source.replace("\r\n", "\n")
    start = re.search(r"(?m)^    (?:private )?fun " + re.escape(name) + r"\(", source)
    if start is None:
        raise AssertionError(f"missing production method {name}")
    following = re.search(r"(?m)^    (?:private )?fun \w+\(", source[start.end():])
    end = start.end() + following.start() if following else len(source)
    return source[start.start():end]


class ReviewedSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = (JAVA / "HermesService.kt").read_text(encoding="utf-8")
        cls.installer = (JAVA / "PayloadInstaller.kt").read_text(encoding="utf-8")
        cls.procutil = (JAVA / "ProcUtil.kt").read_text(encoding="utf-8")

    def test_unrecorded_legacy_root_is_not_reported_quiescent(self):
        candidates = body(self.procutil, "ownedCandidates")
        expected = '''
            if (lineage?.identities?.isNotEmpty() == true) {
                throw IOException("process owner token is missing")
            }
            if (snapshot.any { referencesRoot(it, rootPath) }) {
                throw IOException("unrecorded payload process may still be running; refusing legacy mutation")
            }
            return emptyList()
        '''
        require_tokens(block_after(candidates, "if (ownerToken.isNullOrBlank())"), expected,
                       "legacy owner absence is not quiescence")
        require_body(self.procutil, "referencesRoot", '''
            val root = rootPath.trimEnd('/')
            if (root.isBlank()) throw IOException("payload root is blank")
            return proc.cmdline.split(Regex("[\\\\u0000\\\\s]+" )).any { argument ->
                val value = when {
                    argument.startsWith("--payload-root=") -> argument.removePrefix("--payload-root=")
                    else -> argument
                }
                value == root || value.startsWith("$root/")
            }
        '''.replace('Regex("[\\\\u0000\\\\s]+" )', 'Regex("[\\\\u0000\\\\s]+" )'))
        # Reinstate the real old branch in a source-only mutation control.
        guard = '''            if (snapshot.any { referencesRoot(it, rootPath) }) {
                throw IOException("unrecorded payload process may still be running; refusing legacy mutation")
            }
'''
        self.assertIn(guard, self.procutil)
        mutant = body(self.procutil.replace(guard, "", 1), "ownedCandidates")
        with self.assertRaisesRegex(AssertionError, "legacy owner absence"):
            require_tokens(block_after(mutant, "if (ownerToken.isNullOrBlank())"), expected,
                           "legacy owner absence is not quiescence")

    def test_every_legacy_migration_entry_requires_quiescence_at_the_mutation_seam(self):
        finish = body(self.installer, "finishLegacyMigration")
        require_order(finish,
                      'val quiesce = beforeMigrate ?: throw IOException("quiescence callback required before legacy migration")',
                      "quiesce(legacyPath)", "quiesce(destination.absolutePath)",
                      "legacyRoot.renameTo(destination)", "rewriteLegacyPaths(destination, legacyPath, legacyManifest)",
                      "writeState(id, null, pending = false")
        migration = body(self.installer, "migrateLegacy")
        self.assertEqual(migration.count("finishLegacyMigration"), 2)
        for index, item in enumerate(migration):
            if item == "finishLegacyMigration":
                require_tokens(migration[index:index + 6], "finishLegacyMigration(cancelled, beforeMigrate)", "legacy retry callback")
        position(body(self.installer, "install"), "migrateLegacy(cancelled, beforeDiscard)")
        run = body(self.service, "runRuntime")
        position(run, "installer.migrateLegacy({")
        self.assertIn("isProcessCommandCurrent", run)
        self.assertIn("processWideTeardownRequested", run)

    def test_runtime_cannot_execute_before_its_launch_identity_is_durable(self):
        run = body(self.service, "runRuntime")
        position(run, "ProcessBuilder(ProcUtil.gatedCommand(cmd))")
        # No durable, empty owner record may precede the actual launch.
        self.assertGreater(position(run, "writeProcessOwnerRecord("), position(run, "pb.start()"))
        require_order(run, "pb.start()", "launchedProcess = proc",
                      "pendingProcessLaunch = PendingProcessLaunch(proc, launchRoot, ownerToken, generation)",
                      "ProcUtil.findOwnedChild(ownerToken)",
                      "if (launchedLineage.unresolved)",
                      "writeProcessOwnerRecord(launchRoot, ownerToken, launchedLineage.identities, launchedLineage.unresolved)",
                      "processOwner = ProcessOwner(", "pendingProcessLaunch = null",
                      'gate.write((ownerToken + "\\n").toByteArray(Charsets.UTF_8))')
        persist = method(self.service, "writeProcessOwnerRecord")
        self.assertNotIn("= emptyMap()", persist)
        position(body(self.service, "writeProcessOwnerRecord"), "lineage.isEmpty()")
        require_body(self.procutil, "gatedCommand", '''
            if (command.isEmpty()) throw IOException("runtime command is empty")
            return listOf("/system/bin/sh", "-c", LAUNCH_GATE, "hermes-launch-gate") + command
        ''')

    def test_launch_acknowledgement_and_cleanup_are_fenced_as_one_publication(self):
        run = body(self.service, "runRuntime")
        position(run, "synchronized(lifecycleLock) { synchronized(processWidePublicationLock) {")
        require_tokens(block_after(run, "synchronized(processWidePublicationLock)"), r'''
            val pending = pendingProcessLaunch
            if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration) ||
                pending == null || !pendingLaunchIsCurrentLocked(pending) || pending.ownerToken != ownerToken) {
                throw PayloadInstaller.InstallCancelledException()
            }
            if (!ProcUtil.isCurrent(childPid, childStartTime, ownerToken, launchRoot)) {
                throw IOException("pending process identity changed before launch publication")
            }
            if (launchedLineage.unresolved) {
                throw IOException("Hermes runtime owner lineage is unresolved before launch publication")
            }
            writeProcessOwnerRecord(launchRoot, ownerToken, launchedLineage.identities, launchedLineage.unresolved)
            pid = childPid
            processOwner = ProcessOwner(proc, childPid, childStartTime, launchRoot, ownerToken, launchedLineage, generation,)
            pendingProcessLaunch = null
            proc.outputStream.use { gate ->
                gate.write((ownerToken + "\n").toByteArray(Charsets.UTF_8))
                gate.flush()
            }
        ''', "durable launch publication")
        script = launch_gate(self.procutil)
        self.assertEqual(script, 'IFS= read -r owner || exit 125; '
                         '[ "$owner" = "$HERMES_ANDROID_PROCESS_OWNER" ] || exit 125; exec "$@"')
        # Parent EOF, a bad acknowledgement or unquoted argv must not turn into
        # an unconditional exec. These are static script-contract controls.
        for before, after in (("read -r owner || exit 125", "read -r owner"),
                              ('exec \\"\\$@\\"', 'exec \\$@')):
            with self.subTest(mutation=before):
                self.assertIn(before, self.procutil)
                self.assertNotEqual(launch_gate(self.procutil.replace(before, after, 1)), script)

    def test_pre_owner_launch_cleanup_uses_only_the_exact_blocked_handle(self):
        require_body(self.service, "pendingLaunchIsCurrentLocked", '''
            return pendingProcessLaunch === launch && process === launch.process && processOwner == null &&
                processRoot == launch.root && processGeneration == launch.generation
        ''')
        require_body(self.service, "cancelPendingLaunch", '''
            synchronized(lifecycleLock) {
                if (!pendingLaunchIsCurrentLocked(launch)) {
                    throw IOException("pending process launch changed during cleanup")
                }
                launch.process.destroy()
            }
            var interrupted = false
            while (true) {
                try {
                    launch.process.waitFor()
                    break
                } catch (_: InterruptedException) {
                    interrupted = true
                }
            }
            if (interrupted) Thread.currentThread().interrupt()
        ''')
        cleanup = body(self.service, "stopOwnedProcess")
        require_order(cleanup, "if (!ownerMatches)", "if (owner == null && pending != null)",
                      "cancelPendingLaunch(pending)", "quiescePayload(it, { true }, owner)", "process = null",
                      "pendingProcessLaunch = null")
        teardown = body(self.service, "stopRuntime")
        position(teardown, "pendingLaunchIsCurrentLocked(pending)")
        position(teardown, "if (processAlive && !ownerVerified && !pendingVerified)")
        require_order(teardown, "proc.destroy()", "worker?.join()", "quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)",
                      "pendingProcessLaunch = null")

    def test_recovery_requires_quiescence_before_state_change(self):
        recovery = method(self.installer, "recoverPending")
        rollback = method(self.installer, "rollbackWithCommit")
        self.assertIn("beforeDiscard: (String) -> Unit", recovery)
        self.assertIn("rollbackWithCommit(", recovery)
        self.assertIn("expectedPendingGeneration = expectedGeneration", recovery)
        self.assertLess(rollback.index("beforeDiscard("), rollback.index("writeState("))
        service = method(self.service, "runRuntime")
        self.assertIn("recoverPendingIfTeardownFree(installer, generation, processCommandGeneration)", service)

    def test_manifest_selection_persists_quarantine_and_never_installs_old_manifest_from_new_zip(self):
        selection = method(self.installer, "selectedManifest")
        self.assertIn("rejectedPayloadId()", selection)
        self.assertIn("installedManifest()", selection)
        self.assertIn("needsInstall(restored)", selection)
        self.assertIn("throw IOException", selection)
        healthy = method(self.installer, "markHealthy")
        self.assertNotIn('|| state.optStringOrNull("rejected")', healthy)
        service = method(self.service, "runRuntime")
        self.assertIn("installer.selectedManifest(includedManifest)", service)

    def test_all_activation_failures_cleanup_before_rollback_and_restart_fallback(self):
        service = method(self.service, "runRuntime")
        failure = service[service.index("} catch (t: Throwable)"):]
        self.assertLess(failure.index("stopOwnedProcess(attemptedRoot, generation"), failure.index("rollbackIfTeardownFree("))
        self.assertIn("rollbackIfTeardownFree(", failure)
        self.assertIn("queueRollbackRestart(generation, processCommandGeneration)", failure)
        self.assertNotIn("return runRuntime(generation, processCommandGeneration)", failure)
        self.assertIn("rollback.committed", failure)
        self.assertIn("publishManifestIdentityIfCurrent", failure)
        cleanup = method(self.service, "stopOwnedProcess")
        self.assertLess(cleanup.index("quiescePayload("), cleanup.index("proc?.waitFor()"))
        self.assertLess(cleanup.index("proc?.waitFor()"), cleanup.index("process = null"))
        self.assertNotIn("stopping = true", cleanup)
        self.assertNotIn("installer.rollback", cleanup)

    def test_healthy_state_durable_before_running_publication(self):
        publish = method(self.service, "publishRunningIfCurrent")
        self.assertLess(publish.index("installer.markHealthy("), publish.index("phase = HermesRuntime.Phase.RUNNING"))
        service = method(self.service, "runRuntime")
        self.assertIn('publishManifestIdentityIfCurrent', service)

    def test_legacy_migration_materializes_a_relocatable_fallback(self):
        migration = method(self.installer, "migrateLegacy")
        self.assertIn("legacyMarker", migration)
        finish = method(self.installer, "finishLegacyMigration")
        self.assertIn("legacyRoot.renameTo(destination)", finish)
        self.assertIn('MANIFEST_FILE', finish)
        self.assertIn('writeState(id, null, pending = false', finish)
        self.assertIn("if (!FileTools.exists(destination) && !legacyRoot.renameTo(destination))", finish)
        self.assertLess(finish.index("writeState(id, null, pending = false"), finish.rindex("deleteLegacyMarkerOrRecord(id)"))
        rewrite = method(self.installer, "rewriteLegacyPaths")
        self.assertIn("legacyPath", rewrite)
        self.assertIn("destination.absolutePath", rewrite)
        self.assertIn("Os.readlink", rewrite)
        self.assertIn("val expected = resolve(pair.getString(1))", rewrite)
        self.assertIn("rootPh.isNotEmpty()", rewrite)
        self.assertIn("Os.symlink(expected, link.absolutePath)", rewrite)
        service = method(self.service, "runRuntime")
        migration_call = "installer.migrateLegacy({"
        self.assertLess(service.index("quiescePayload(installer.root.absolutePath)"),
                        service.index(migration_call))
        self.assertLess(service.index(migration_call),
                        service.index("installer.selectedManifest(includedManifest)"))

    def test_legacy_manifest_read_only_classifies_json_corruption_as_missing(self):
        manifest = method(self.installer, "legacyManifestOrNull")
        self.assertIn("JSONException", self.installer)
        self.assertRegex(manifest, r"catch \([^)]*:\s*JSONException\)")
        self.assertNotIn("catch (_: Throwable)", manifest)
        self.assertNotIn("catch (_: IOException)", manifest)
        self.assertNotIn("catch (error: IOException)", manifest)
        self.assertIn("readNoFollowText(legacyRoot", manifest)
        lstat = method(self.installer, "lstat")
        self.assertIn("if (error.errno == OsConstants.ENOENT) null", lstat)
        self.assertIn("else throw IOException", lstat)
        self.assertNotIn("catch (_: Exception)", lstat)
        migration = method(self.installer, "migrateLegacy")
        self.assertIn("val legacyManifest = legacyManifestOrNull()", migration)
        self.assertIn("val legacyRootStat = FileTools.lstat(legacyRoot)", migration)
        self.assertNotIn("legacyRoot.isDirectory", migration)
        self.assertIn("OsConstants.S_ISDIR(legacyRootStat.st_mode)", migration)
        self.assertIn("recordLegacyNoFallback()", migration)

    def test_legacy_symlink_probe_only_treats_enoent_as_missing(self):
        rewrite = method(self.installer, "rewriteLegacyPaths")
        self.assertIn("Os.readlink", rewrite)
        self.assertRegex(rewrite, r"catch \([^)]*:\s*ErrnoException\)")
        self.assertIn("error.errno == OsConstants.ENOENT", rewrite)
        self.assertIn("throw IOException", rewrite)
        self.assertIn("catch (error: SecurityException)", rewrite)
        self.assertNotIn("catch (_: IOException)", rewrite)
        self.assertNotIn("catch (_: Throwable)", rewrite)

    def test_install_cancellation_cannot_commit_a_candidate_after_stop(self):
        install = method(self.installer, "install")
        self.assertIn("cancelled: () -> Boolean", install)
        self.assertIn("checkCancelled(cancelled)", install)
        self.assertIn("if (cancelled())", install)
        self.assertIn("FileTools.deleteTree(candidate)", install)
        self.assertIn("class InstallCancelledException", self.installer)
        service = method(self.service, "runRuntime")
        self.assertIn("t is PayloadInstaller.InstallCancelledException", service)
        self.assertIn("rollbackIfTeardownFree(", service)
        self.assertIn("rejectFailed = false", service)
        install_end = service.index("installer.install(")
        cancel_guard = service.index("if (!isGenerationCurrent(generation))", install_end)
        self.assertLess(install_end, cancel_guard)
        self.assertLess(service.index("installer.activationPending()", cancel_guard),
                        service.index("rollbackIfTeardownFree(", cancel_guard))
        stop = method(self.service, "stopRuntime")
        self.assertIn("worker?.join()", stop)
        self.assertNotIn("worker?.join(5000)", stop)

    def test_reuse_rollback_keeps_the_original_previous_good_slot(self):
        rollback = method(self.installer, "rollbackWithCommit")
        self.assertIn('state.optBoolean("reused_previous_good", false)', rollback)
        self.assertIn("val retained", rollback)
        self.assertIn("it != retained", rollback)
        activate = method(self.installer, "activateExisting")
        self.assertIn("reusedPreviousGood", activate)
        self.assertIn('"reused_previous_good"', self.installer)

    def test_state_backup_uses_the_first_valid_copy(self):
        read = method(self.installer, "readState")
        parse = method(self.installer, "parseState")
        write = method(self.installer, "writeState")
        self.assertIn("val parsed = parseState(file)", read)
        self.assertIn("reused_previous_good", parse)
        self.assertIn("prior = parseState(file)", write)
        self.assertNotIn("stateFile.copyTo(stateBackup", write)

    def test_state_fallback_only_accepts_known_corruption(self):
        read = method(self.installer, "readState")
        parse = method(self.installer, "parseState")
        write = method(self.installer, "writeState")
        self.assertIn("class StateCorruptionException", self.installer)
        self.assertRegex(read, r"catch \([^)]*:\s*StateCorruptionException\)")
        self.assertIn("catch (error: IOException)", read)
        self.assertIn("throw error", read)
        self.assertNotIn("catch (_: Throwable)", read)
        self.assertIn("val raw = readNoFollowText", parse)
        self.assertLess(parse.index("val raw = readNoFollowText"), parse.index("return try"))
        self.assertIn("strictStateStringOrNull(value, \"active\")", parse)
        self.assertIn("strictStateStringOrNull(value, \"previous_good\")", parse)
        self.assertIn("strictStateStringOrNull(value, \"rejected\")", parse)
        self.assertIn("state field $name is not a string", self.installer)
        self.assertRegex(write, r"catch \([^)]*:\s*StateCorruptionException\)")
        self.assertNotIn("catch (_: Throwable)", write)
        self.assertNotIn("catch (_: IOException)", write)
        self.assertIn("FileOutputStream(temp).use", write)
        self.assertIn("output.fd.sync()", write)
        self.assertIn("if (!temp.renameTo(stateFile)) throw IOException", write)

    def test_python_prune_deletes_files_without_rmtree_masking_rollback(self):
        installer = (ROOT / "scripts/install_payload.py").read_text(encoding="utf-8")
        remove = installer[installer.index("def remove_tree") : installer.index("def replace_staged")]
        self.assertIn("path.lstat()", remove)
        self.assertIn("stat.S_ISREG(mode)", remove)
        self.assertIn("path.unlink()", remove)
        self.assertIn("stat.S_ISDIR(mode)", remove)
        self.assertIn("shutil.rmtree(path)", remove)
        self.assertIn("refusing special-file cleanup", remove)

    def test_state_parser_and_fallback_are_bound_to_production_source(self):
        read = method(self.installer, "readState")
        parse = method(self.installer, "parseState")
        strict = method(self.installer, "strictStateStringOrNull")
        prune = method(self.installer, "pruneSlots")
        self.assertIn("val candidates = listOf(stateFile, stateBackup)", read)
        self.assertIn("for (file in candidates)", read)
        self.assertIn("val parsed = parseState(file)", read)
        self.assertIn("catch (_: StateCorruptionException)", read)
        self.assertIn("Try the backup state before declaring no active slot", read)
        self.assertIn("catch (error: IOException)", read)
        self.assertIn("throw error", read)
        self.assertIn("if (candidates.any { FileTools.exists(it) })", read)
        self.assertLess(read.index("val candidates = listOf(stateFile, stateBackup)"), read.index("val parsed = parseState(file)"))
        self.assertLess(read.index("val parsed = parseState(file)"), read.index("catch (_: StateCorruptionException)"))
        self.assertIn('value.get("pending") !is Boolean', parse)
        self.assertIn('strictStateStringOrNull(value, "active")', parse)
        self.assertIn('strictStateStringOrNull(value, "previous_good")', parse)
        self.assertIn('strictStateStringOrNull(value, "rejected")', parse)
        self.assertIn("val raw = value.get(name)", strict)
        self.assertIn("if (raw !is String)", strict)
        self.assertIn("if (raw.isBlank())", strict)
        self.assertIn('return null', strict)
        self.assertIn("val state = readState()", prune)
        self.assertIn("val validActive", prune)
        self.assertIn("val validPrevious", prune)
        self.assertIn("val discardedChildren", prune)
        self.assertIn("it.name !in setOfNotNull(newActive, newPrevious)", prune)
        self.assertLess(prune.index("val state = readState()"), prune.index("val discardedChildren"))

    def test_reuse_of_retained_previous_good_skips_extraction_space_reservation(self):
        reuse = method(self.installer, "canReuseSlot")
        self.assertIn('previousGoodSlotId() == id', reuse)
        service = method(self.service, "runRuntime")
        self.assertLess(service.index("val canReuse = installer.canReuseSlot(manifest)"),
                        service.index("if (needsInstall && !canReuse)"))
        self.assertLess(service.index("if (needsInstall && !canReuse)"),
                        service.index("filesDir.usableSpace"))

    def test_gc_runs_before_space_check_and_after_every_health_check(self):
        service = method(self.service, "runRuntime")
        self.assertLess(service.index("installer.pruneStaleSlots(::quiescePayload)"), service.index("if (needsInstall"))
        healthy = method(self.installer, "markHealthy")
        self.assertIn("pruneSlots(beforeDiscard)", healthy)
        self.assertIn("expectedPendingGeneration", healthy)
        prune = method(self.installer, "pruneSlots")
        self.assertIn('state.optStringOrNull("active")', prune)
        self.assertIn('state.optStringOrNull("previous_good")', prune)
        self.assertIn("FileTools.exists(child)", prune)

    def test_failed_teardown_keeps_the_process_gate_until_cleanup_is_proven(self):
        release = method(self.service, "releaseProcessWideTeardown")
        finalize = method(self.service, "finalizeProcessWideTeardown")
        self.assertIn("processWideTeardownFailed", self.service)
        self.assertIn("if (!success)", finalize)
        failure = finalize[finalize.index("if (!success)"):finalize.index("} else {", finalize.index("if (!success)"))]
        self.assertIn("processWideTeardownRequested.set(true)", failure)
        self.assertNotIn("processWideTeardownOwner = null", failure)
        self.assertIn("scheduleFailedTeardownRetry", self.service)
        stop_owned = method(self.service, "stopOwnedProcess")
        self.assertIn("retainFailedTeardownForRetry(generation)", stop_owned)

    def test_teardown_followers_cannot_clear_a_newer_lease(self):
        await_handoff = method(self.service, "awaitTeardownHandoff")
        self.assertIn("isCurrentTeardownLease", self.service)
        self.assertLess(await_handoff.index("isCurrentTeardownLease"), await_handoff.index("teardownInProgress = false"))
        self.assertIn("activeTeardownLeaseEpoch", self.service)
        self.assertIn("activeTeardownLeaseCommandGeneration", self.service)

    def test_marker_retry_can_finish_after_a_different_active_slot_wins(self):
        finish = method(self.installer, "finishLegacyMigration")
        different_active = finish[finish.index("if (stateActive != null)"):]
        different = different_active.index("if (stateActive != id")
        self.assertIn("validateSlot(destination, migratedManifest)", different_active[different:])
        self.assertIn("deleteLegacyMarkerOrRecord(id)", different_active[different:])

    def test_pending_start_preservation_revalidates_the_process_generation(self):
        preserve = method(self.service, "preservePendingStart")
        self.assertIn("capturePendingStart", self.service)
        self.assertIn("expectedCommandGeneration", preserve)
        self.assertIn("consumePendingStart", self.service)
        self.assertIn("processWideCommandGeneration", self.service)

    def test_restart_handoff_claims_teardown_before_publishing_pending_start(self):
        start = self.service[self.service.index("override fun onStartCommand") : self.service.index("override fun onDestroy")]
        self.assertIn("val processWideOwnerHandoff = processWideHandoff?.owner == true", start)
        self.assertIn("pendingStart = !processWideOwnerHandoff", start)
        owner_branch = start[start.index("if (processWideOwnerHandoff)"):start.index("} else if (processWideHandoff != null)")]
        self.assertIn("requestTeardownLocked", owner_branch)
        self.assertNotIn("pendingStart = true", owner_branch)

    def test_teardown_owner_release_waits_for_retiring_worker(self):
        release = method(self.service, "releaseProcessWideTeardown")
        self.assertIn("workerToWait === Thread.currentThread()", release)
        self.assertIn("workerToWait.join()", release)
        self.assertIn("finalizeProcessWideTeardown(epoch, success, stopSelfWhenDone)", release)
        self.assertNotIn("processWideTeardownOwner = null", release)
        finalize = method(self.service, "finalizeProcessWideTeardown")
        self.assertIn("processWideTeardownOwner = null", finalize)
        self.assertIn("processWideTeardownCompletion?.countDown()", finalize)

    def test_spawn_and_non_owner_cleanup_share_the_teardown_fence(self):
        run = method(self.service, "runRuntime")
        self.assertLess(run.index("processWideTeardownFence.lock()"), run.index("proc = pb.start()"))
        self.assertIn("processWideTeardownRequested.get()", run[run.index("proc = pb.start()"):run.index("val child =")])
        self.assertIn("pendingProcessLaunch = PendingProcessLaunch", run)
        self.assertIn("processWideTeardownFence.unlock()", run[run.index("proc = pb.start()"):run.index("val child =")])
        stop = method(self.service, "stopOwnedProcess")
        self.assertIn("if (!teardownLease.owner)", stop)
        follower = stop[stop.index("if (!teardownLease.owner)"):stop.index("processWideTeardownFence.lock()")]
        self.assertIn("pendingFollower", follower)
        self.assertIn("cancelPendingLaunch(pendingFollower)", follower)
        self.assertIn("awaitTeardownHandoff(teardownLease", stop)
        self.assertIn("val handoffCompleted = teardownLease.result.get() == true", stop)
        self.assertIn("if (handoffCompleted && stillOwned)", follower)
        self.assertIn("clearExitedFollowerState(requestedProcess, generation)", follower)
        self.assertNotIn("stopOwnedProcess(root, generation, requestedProcess)", follower)
        self.assertNotIn("quiescePayload", follower)
        clear = method(self.service, "clearExitedFollowerState")
        self.assertIn("requestedProcess.isAliveCompat()", clear)
        self.assertIn("process !== requestedProcess", clear)
        finish = method(self.service, "finishRuntimeWorker")
        replacement = method(self.service, "scheduleLaunchAfterWorkerExit")
        self.assertIn("!processWideTeardownRequested.get()", finish)
        self.assertIn("!processWideTeardownRequested.get()", replacement)

    def test_cancelled_worker_only_publishes_identity_after_rollback_cas(self):
        run = method(self.service, "runRuntime")
        cancelled_start = run.index("if (cancelled)")
        cancelled = run[cancelled_start:run.index("                    return", cancelled_start)]
        self.assertIn("rollbackIfTeardownFree", run)
        self.assertIn("rollback.committed", run)
        self.assertIn("publishManifestIdentityIfCurrent", run)
        self.assertLess(run.index("rollback.committed"), run.index("publishManifestIdentityIfCurrent"))
        publish = method(self.service, "publishManifestIdentityIfCurrent")
        current = method(self.service, "runtimePublicationIsCurrentLocked")
        self.assertIn("synchronized(lifecycleLock)", publish)
        self.assertIn("synchronized(processWidePublicationLock)", publish)
        self.assertLess(publish.index("runtimePublicationIsCurrentLocked"), publish.index("applyManifestIdentity"))
        self.assertIn("generation != commandGeneration", current)
        self.assertIn("!isProcessCommandCurrent(processCommandGeneration)", current)
        self.assertIn("processWideTeardownFence.isLocked", current)
        self.assertIn("processWideTeardownFence.isHeldByCurrentThread", current)
        self.assertIn("expectedOwnerToken", current)
        failure = method(self.service, "failIfCurrent")
        self.assertIn("synchronized(lifecycleLock)", failure)
        self.assertIn("synchronized(processWidePublicationLock)", failure)
        self.assertLess(failure.index("runtimePublicationIsCurrentLocked"), failure.index("fail(message"))
        rollback = method(self.service, "rollbackIfTeardownFree")
        self.assertIn("installer.rollbackWithCommit", rollback)

    def test_post_install_cancellation_requires_rollback_commit_before_publication(self):
        run = method(self.service, "runRuntime")
        marker = "if (!isGenerationCurrent(generation)) {\n                if (installer.activationPending()"
        start = run.index(marker)
        post_install = run[start:run.index("            }\n\n            try {", start)]
        self.assertIn("rollbackIfTeardownFree", post_install)
        self.assertIn("if (rollback.committed)", post_install)
        self.assertIn("publishManifestIdentityIfCurrent", post_install)
        self.assertNotIn("installer.rollback(", post_install)
        self.assertLess(post_install.index("rollback.committed"), post_install.index("publishManifestIdentityIfCurrent"))

    def test_outer_teardown_owns_cancellation_rollback_and_durable_owner_cleanup(self):
        run = method(self.service, "runRuntime")
        catch_start = run.index("} catch (t: Throwable)")
        mark = run.index("markWorkerRetiring()", catch_start)
        failure = run[mark:run.index("val cancelled", mark)]
        self.assertIn("stopOwnedProcess", failure)
        self.assertNotIn("rollbackWithCommit", failure)
        stop = method(self.service, "stopOwnedProcess")
        self.assertLess(stop.index("if (stopping && teardownInProgress)"), stop.index("processOwner = null"))
        teardown = method(self.service, "stopRuntime")
        self.assertLess(teardown.index("readDurableProcessOwnerRoot()"), teardown.index("quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)"))
        self.assertLess(teardown.index("quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)"), teardown.index("releaseProcessWideTeardown(teardownLease.epoch, success"))
        rollback_guard = method(self.service, "rollbackIfTeardownFree")
        self.assertIn("synchronized(lifecycleLock)", rollback_guard)
        self.assertIn("synchronized(processWidePublicationLock)", rollback_guard)
        self.assertIn("synchronized(processWideCommandLock)", rollback_guard)
        self.assertIn("rollbackAdmissionCurrentLocked", rollback_guard)
        self.assertLess(rollback_guard.index("rollbackAdmissionCurrentLocked"), rollback_guard.index("installer.rollbackWithCommit"))
        admission = method(self.service, "rollbackAdmissionCurrentLocked")
        self.assertIn("runtimePublicationIsCurrentLocked", admission)
        self.assertIn("worker !== Thread.currentThread()", admission)
        mark = method(self.service, "markProcessWideTeardownRequested")
        self.assertLess(mark.index("synchronized(processWidePublicationLock)"), mark.index("synchronized(processWideCommandLock)"))

    def test_rollback_queues_a_fenced_successor_instead_of_recursing_worker(self):
        run = method(self.service, "runRuntime")
        rollback = run[run.index("payload-activation-rollback"):run.index("} else {", run.index("payload-activation-rollback"))]
        self.assertIn("queueRollbackRestart(generation, processCommandGeneration)", rollback)
        self.assertNotIn("return runRuntime", rollback)
        queue = method(self.service, "queueRollbackRestart")
        self.assertIn("pendingStart = true", queue)
        self.assertIn("pendingRestart = true", queue)
        self.assertIn("pendingRestartGeneration = commandGeneration", queue)
        self.assertIn("queueProcessWideStart()", queue)

    def test_candidate_identity_waits_for_durable_activation(self):
        run = method(self.service, "runRuntime")
        install = run.index("installer.install(")
        self.assertNotIn("publishManifestIdentityIfCurrent", run[:install])
        self.assertNotIn("applyManifestIdentity(installer, manifest", run[:install])
        self.assertGreater(run.index("publishManifestIdentityIfCurrent", install), install)
        publish = method(self.service, "publishRunningIfCurrent")
        self.assertLess(publish.index("installer.markHealthy("), publish.index("applyManifestIdentity"))

    def test_retiring_worker_admits_teardown_with_process_generation_owner_and_worker_fences(self):
        stop = method(self.service, "stopOwnedProcess")
        self.assertIn("expectedProcessCommandGeneration: Long?", stop)
        self.assertIn("expectedOwnerToken: String?", stop)
        self.assertIn("serviceProcessCommandGeneration", stop)
        self.assertIn("currentProcessCommandGeneration()", stop)
        self.assertIn("readProcessOwnerRecord(ownerRoot)", stop)
        self.assertIn("worker === Thread.currentThread()", stop)
        self.assertLess(stop.index("commandAdmission"), stop.index("markProcessWideTeardownRequested"))
        self.assertLess(stop.index("durableOwnerAdmission"), stop.index("markProcessWideTeardownRequested"))
        self.assertIn("expectedOwnerToken", stop[stop.index("processWideTeardownFence.lock()"):])
        run = method(self.service, "runRuntime")
        self.assertIn("stopOwnedProcess(attemptedRoot, generation, proc, processCommandGeneration, ownerToken)", run)
        self.assertIn("stopOwnedProcess(attemptedRoot, generation, launchedProcess, processCommandGeneration, launchedOwnerToken)", run)

    def test_pending_recovery_uses_the_same_teardown_and_quiescence_guard(self):
        run = method(self.service, "runRuntime")
        self.assertIn("recoverPendingIfTeardownFree(installer, generation, processCommandGeneration)", run)
        recover = method(self.service, "recoverPendingIfTeardownFree")
        self.assertIn("runtimePublicationIsCurrentLocked", recover)
        self.assertIn("quiescePayload(root)", recover)
        self.assertIn("pending rollback admission changed before quiescence", recover)
        self.assertIn("pending rollback admission changed during quiescence", recover)
        installer_recovery = method(self.installer, "recoverPending")
        self.assertIn("expectedPendingGeneration = expectedGeneration", installer_recovery)
        self.assertIn("rollback.committed", installer_recovery)

    def test_install_cancellation_fences_process_wide_stop_before_activation(self):
        run = method(self.service, "runRuntime")
        install_start = run.index("installer.install(")
        install_end = run.index("log(\"运行环境已安装", install_start)
        install = run[install_start:install_end]
        self.assertIn("isProcessCommandCurrent(processCommandGeneration)", install)
        self.assertIn("processWideTeardownRequested.get()", install)
        installer_install = method(self.installer, "install")
        self.assertIn("withActivationFence(activationLock)", installer_install)
        self.assertIn("if (!staging.renameTo(candidate))", installer_install)
        self.assertIn("if (cancelled())", installer_install)
        self.assertIn("cancelled candidate is already active", installer_install)
        activate = method(self.installer, "activateExisting")
        self.assertIn("checkCancelled(cancelled)", activate)
        self.assertIn("activationLock = activationLock", installer_install)
        healthy = method(self.installer, "markHealthy")
        self.assertIn("activationLock: Any?", healthy)
        self.assertIn("withActivationFence(activationLock)", healthy)

    def test_rollback_checks_expected_generation_before_and_after_quiescence(self):
        rollback = method(self.installer, "rollbackWithCommit")
        self.assertIn("val admittedState = readState()", rollback)
        self.assertIn("failed?.let { beforeDiscard(slotDir(it).absolutePath) }", rollback)
        self.assertIn("val postQuiesceState = readState()", rollback)
        self.assertLess(rollback.index("val admittedState = readState()"), rollback.index("beforeDiscard("))
        self.assertLess(rollback.index("postQuiesceState"), rollback.index("val committed = writeState"))
        self.assertIn("committed = false", rollback)

    def test_uncommitted_pending_state_never_publishes_installed_manifest(self):
        run = method(self.service, "runRuntime")
        catch = run[run.index("} catch (t: Throwable)"):]
        unresolved = catch[catch.index("val activationPending = installer.activationPending()"):]
        unresolved = unresolved[:unresolved.index("if (activationPending) {")]
        self.assertIn("expectedPendingGeneration == null", unresolved)
        self.assertIn("payload-recovery-pending", unresolved)
        self.assertNotIn("installedManifest()", unresolved)

    def test_failed_teardown_retry_is_rearmed_after_deferred_finalization(self):
        finalize = method(self.service, "finalizeProcessWideTeardown")
        retry = method(self.service, "scheduleFailedTeardownRetry")
        self.assertIn("retryNeeded", finalize)
        self.assertIn("scheduleFailedTeardownRetry(stopSelfWhenDone = retryStopSelfWhenDone)", finalize)
        self.assertIn("failedTeardownRetryScheduled", retry)
        self.assertIn("failedTeardownRetryScheduled = false", retry)
        self.assertIn("finally", retry)

    def test_install_mutations_share_activation_fence_before_candidate_delete(self):
        install = method(self.installer, "install")
        self.assertGreaterEqual(install.count("withActivationFence(activationLock)"), 4)
        self.assertIn("candidate became active during install admission", install)
        self.assertIn("candidate became active during candidate cleanup", install)
        self.assertIn("activationLock: Any?", install)

    def test_teardown_cancellation_is_retryable_without_rejecting_previous_good(self):
        recover = method(self.installer, "recoverPending")
        mark = method(self.installer, "markPendingActivationCancelled")
        run = method(self.service, "runRuntime")
        self.assertIn('state.optBoolean("activation_cancelled", false)', recover)
        self.assertIn("rejectFailed = !cancelledByTeardown", recover)
        self.assertIn("activationCancelled = true", mark)
        self.assertIn("expectedGeneration", mark)
        self.assertIn("markPendingActivationCancelled", run)
        self.assertLess(run.index("markPendingActivationCancelled"), run.index("rollbackIfTeardownFree"))

    def test_teardown_retry_of_retry_rearms_and_preserves_stop_ack(self):
        retry = method(self.service, "scheduleFailedTeardownRetry")
        finalize = method(self.service, "finalizeProcessWideTeardown")
        stop = method(self.service, "stopRuntime")
        self.assertIn("failedTeardownRetryScheduled = false", retry)
        self.assertIn("teardownLoop(stopSelfWhenDone)", retry)
        self.assertIn("scheduleFailedTeardownRetry(stopSelfWhenDone)", retry)
        self.assertIn("retryStopSelfWhenDone", finalize)
        self.assertIn("processWideTeardownStopSelfWhenDone", finalize)
        self.assertIn("stopSelfWhenDone: Boolean", stop)

    def test_duplicate_start_during_launch_coalesces_and_exact_handle_cleanup_survives_generation_change(self):
        start = self.service[self.service.index("override fun onStartCommand"):self.service.index("override fun onDestroy")]
        stop = method(self.service, "stopOwnedProcess")
        self.assertNotIn("!processWideTeardownFence.isLocked", start)
        self.assertIn("if (!liveWorkerStart &&", start)
        self.assertIn("exactProcessHandleMatchesLocked", stop)
        self.assertIn("val exactHandleAdmission", stop)
        self.assertIn("!exactHandleStillOwned", stop)

    def test_process_owner_record_survives_exit_until_teardown_consumes_it(self):
        run = method(self.service, "runRuntime")
        wait = method(self.service, "waitForProcessExit")
        persist = method(self.service, "persistProcessOwnerLineage")
        quiesce_start = self.service.index("private fun quiescePayload(\n        root: String,\n        permit")
        quiesce_end = self.service.index("    /** Capture lineage", quiesce_start)
        quiesce = self.service[quiesce_start:quiesce_end]
        self.assertLess(run.index("waitForProcessExit(proc, launchRoot, ownerToken, launchedLineage)"),
                        run.index("stopOwnedProcess(attemptedRoot, generation, proc, processCommandGeneration, ownerToken)"))
        self.assertIn("refreshOwnedLineage(root, ownerToken, lineage)", wait)
        self.assertIn("return", persist[persist.index("if (lineage.identities.isEmpty())"):])
        self.assertNotIn("clearProcessOwnerRecord", persist)
        self.assertIn("clearProcessOwnerRecord(root, ownerToken)", quiesce)

    def test_cancelled_state_snapshot_marks_primary_and_backup_for_fallback_recovery(self):
        write = method(self.installer, "writeState")
        recover = method(self.installer, "recoverPending")
        self.assertIn('put("activation_cancelled", activationCancelled)', write)
        self.assertIn("if (activationCancelled || backupCurrent)", write)
        self.assertIn("writeAtomicNoFollow(filesDir, stateBackup.name, value.toString())", write)
        self.assertLess(write.index("if (activationCancelled || backupCurrent)"), write.index("temp.renameTo(stateFile)"))
        self.assertIn('state.optBoolean("activation_cancelled", false)', recover)
        self.assertIn("rejectFailed = !cancelledByTeardown", recover)

    def test_cancellation_provenance_precedes_cleanup_that_can_throw(self):
        run = method(self.service, "runRuntime")
        catch_start = run.index("} catch (t: Throwable)")
        cleanup = run[catch_start:run.index("val cancelled", catch_start)]
        self.assertIn("markPendingActivationCancelled", cleanup)
        self.assertLess(cleanup.index("markPendingActivationCancelled"), cleanup.index("markWorkerRetiring()"))
        self.assertLess(cleanup.index("markWorkerRetiring()"), cleanup.index("stopOwnedProcess("))
        self.assertLess(cleanup.index("stopOwnedProcess("), cleanup.index("pump?.join(2000)"))
        recovery = run[run.index("catch (recoveryFailure: Throwable)"):]
        self.assertIn("取消 provenance 重试写入失败", recovery)

    def test_backup_marked_cancellation_wins_only_when_it_matches_primary_pending_snapshot(self):
        read = method(self.installer, "readState")
        self.assertIn("val markedBackupMatchesPrimary", read)
        self.assertIn("if (markedBackupMatchesPrimary) return backup!!", read)
        self.assertIn("primary?.let { return it }", read)
        self.assertIn("backup?.let { return it }", read)

    def test_missing_owner_record_is_failure_or_exact_captured_owner_cleanup(self):
        stop = method(self.service, "stopOwnedProcess")
        quiesce = self.service[self.service.index("private fun quiescePayload(\n        root: String,\n        permit"):self.service.index("    /** Capture lineage")]
        self.assertIn("durableToken == null || durableToken == expectedOwnerToken", stop)
        self.assertIn("无法读取 process owner record during cleanup", stop)
        self.assertIn("process owner record changed during cleanup", stop)
        self.assertIn("quiescePayload(it, { true }, owner)", stop)
        self.assertIn("capturedOwner?.lineage", quiesce)

    def test_rejected_handoff_can_stop_only_an_unowned_fresh_service(self):
        start = self.service[self.service.index("override fun onStartCommand"):self.service.index("override fun onDestroy")]
        rejected = start[start.index("if (syntheticHandoff && !acceptTeardownHandoff(intent))"):start.index("val liveWorkerStart")]
        self.assertIn("val localState", rejected)
        self.assertIn("!localState", rejected)
        self.assertIn("processWideHandoffClaimedOwner.get() !== serviceOwnerToken", rejected)
        self.assertIn("if (canStopRejectedHandoff && stopSelfResult(startId)) stopForegroundCompat()", rejected)

    def test_clean_startup_quiescence_accepts_confirmed_no_owner_state(self):
        quiesce = self.service[self.service.index("private fun quiescePayload(\n        root: String,\n        permit"):self.service.index("    /** Capture lineage")]
        self.assertIn("durableOwnerToken == null && capturedOwner == null", quiesce)
        self.assertIn("ProcUtil.ownedCandidates(root, null, ProcUtil.list())", quiesce)
        self.assertIn("return", quiesce[quiesce.index("durableOwnerToken == null"):])

    def test_owner_publication_failure_cancels_the_exact_pending_launch_handle(self):
        run = method(self.service, "runRuntime")
        self.assertLess(run.index("pb.start()"), run.index("pendingProcessLaunch = PendingProcessLaunch"))
        self.assertLess(run.index("pendingProcessLaunch = PendingProcessLaunch"), run.index("writeProcessOwnerRecord("))
        self.assertLess(run.index("writeProcessOwnerRecord("), run.index("processOwner = ProcessOwner("))
        stop = method(self.service, "stopOwnedProcess")
        self.assertIn("processOwner?.root ?: pendingProcessLaunch?.root", stop)
        self.assertIn("if (owner == null && pending != null)", stop)
        self.assertIn("cancelPendingLaunch(pending)", stop)

    def test_prelease_cleanup_failure_keeps_preserved_start_behind_failed_teardown(self):
        run = method(self.service, "runRuntime")
        recovery = run[run.index("} catch (recoveryFailure"):run.rindex("        } finally {")]
        retain = method(self.service, "retainFailedTeardownForRetry")
        self.assertIn("stopping = true", recovery)
        self.assertIn("teardownInProgress = true", recovery)
        self.assertIn("retainFailedTeardownForRetry(generation)", recovery)
        self.assertIn("markProcessWideTeardownRequested", retain)
        self.assertIn("processWideTeardownFailed = true", retain)

    def test_lineage_finally_repersists_unresolved_provenance_until_explicit_clear(self):
        quiesce = self.service[self.service.index("private fun quiescePayload(\n        root: String,\n        permit"):self.service.index("    /** Capture lineage")]
        self.assertIn("var ownerRecordCleared = false", quiesce)
        self.assertIn("ownerRecordCleared = true", quiesce)
        self.assertIn("!ownerRecordCleared", quiesce)
        self.assertIn("persistProcessOwnerLineage(root, ownerToken, lineage, allowMissingRecord)", quiesce)

    def test_pid_reuse_with_unknown_root_replacement_stays_unresolved(self):
        candidates = self.procutil[self.procutil.index("fun ownedCandidates"):]
        reused = candidates[candidates.index("if (current.startTime != expectedStartTime)"):]
        self.assertIn("current.ownerTokenKnown && current.ownerToken == ownerToken", reused)
        self.assertIn("if (referencesRoot(current, rootPath))", reused)
        self.assertIn("lineage.unresolvedIdentities += pid", reused)
        self.assertIn("PID reuse left an unknown payload-root process", reused)
        self.assertLess(reused.index("if (referencesRoot(current, rootPath))"), reused.index("lineage?.identities?.remove(pid)"))

    def test_non_owner_teardown_follower_never_unlocks_or_releases_the_shared_fence(self):
        stop = method(self.service, "stopOwnedProcess")
        follower = stop[stop.index("if (!teardownLease.owner)"):stop.index("processWideTeardownFence.lock()")]
        self.assertIn("awaitTeardownHandoff(teardownLease", follower)
        self.assertIn("return", follower)
        self.assertIn("if (fenceAcquired && processWideTeardownFence.isHeldByCurrentThread)", stop)
        self.assertIn("} else if (teardownLease.owner)", stop)
        self.assertNotIn("processWideTeardownFence.unlock()\n                } else {", stop)

    def test_reparented_unknown_root_reference_blocks_lineage_cleanup(self):
        source = self.procutil[self.procutil.index("fun ownedCandidates"):]
        self.assertIn("val unknownRootReferences = snapshot.filter", source)
        self.assertIn("referencesRoot(proc, rootPath)", source)
        self.assertIn("proc.pid !in currentLineage", source)
        self.assertIn("lineage.unresolvedIdentities += proc.pid", source)
        self.assertIn("unknown process still references payload root", source)
        self.assertLess(source.index("unknownRootReferences"), source.index("val currentCandidates"))

    def test_state_image_loss_with_retained_slots_fails_closed(self):
        read = method(self.installer, "readState")
        self.assertIn("if (FileTools.exists(slotsDir))", read)
        self.assertIn("val retainedSlots = slotsDir.listFiles()", read)
        self.assertIn("if (retainedSlots.isNotEmpty())", read)
        self.assertIn("拒绝合成空状态", read)
        self.assertLess(read.index("retainedSlots.isNotEmpty()"), read.index('put("format", 1)'))

    def test_running_publication_holds_a_command_publication_fence(self):
        publish = method(self.service, "publishRunningIfCurrent")
        record = method(self.service, "recordProcessCommand")
        self.assertIn("processWidePublicationLock", self.service)
        self.assertIn("synchronized(processWidePublicationLock)", publish)
        self.assertIn("synchronized(processWidePublicationLock)", record)
        self.assertLess(publish.index("synchronized(processWidePublicationLock)"), publish.index("installer.markHealthy"))

    def test_synthetic_handoff_is_validated_before_foreground_admission(self):
        start = self.service[self.service.index("override fun onStartCommand") : self.service.index("override fun onDestroy")]
        self.assertLess(
            start.index("startForeground(NOTIFICATION_ID, notification())"),
            start.index("if (syntheticHandoff && !acceptTeardownHandoff(intent))"),
        )
        rejected = start[start.index("if (syntheticHandoff && !acceptTeardownHandoff(intent))") : start.index("val liveWorkerStart")]
        self.assertIn("canStopRejectedHandoff", rejected)
        self.assertIn("stopSelfResult(startId)", rejected)
        self.assertIn("stopForegroundCompat()", rejected)
        self.assertIn("processWideTeardownOwner !== serviceOwnerToken", rejected)

    def test_method_extraction_is_bounded_and_newline_independent(self):
        fixture = '    private fun a() { wanted() }\n\n    fun b() { forbidden() }\n'
        for text in (fixture, fixture.replace('\n', '\r\n')):
            self.assertNotIn('forbidden', method(text, 'a'))
        with self.assertRaisesRegex(AssertionError, 'missing production method'):
            method(fixture, 'missing')

    def test_auto_restart_lease_survives_retired_worker_slot_clear(self):
        auto = method(self.service, "scheduleAutoRestart")
        delayed = auto[auto.index("failedWorker.join()"):]
        self.assertIn("AutoRestartLease", self.service)
        self.assertIn("autoRestartLease", auto)
        self.assertIn("failedWorker.join()", auto)
        self.assertIn("failedWorkerTerminated", delayed)
        self.assertIn("autoRestartLease === lease", delayed)
        self.assertNotIn("worker === failedWorker", delayed)

    def test_explicit_restart_has_a_distinct_pending_intent_generation(self):
        request = method(self.service, "requestTeardownLocked")
        preserve = method(self.service, "preservePendingStart")
        self.assertIn("pendingRestartGeneration", self.service)
        self.assertIn("val teardownCommandGeneration = commandGeneration", request)
        self.assertIn("markProcessWideTeardownRequested(teardownCommandGeneration)", request)
        self.assertIn("pendingRestartGeneration = commandGeneration", request)
        self.assertIn("pendingRestartGeneration", preserve)
        self.assertIn("restartPreserved", preserve)
        self.assertIn("pendingRestartGeneration == commandGeneration", preserve)
        self.assertIn("pendingRestartGeneration = null", self.service)

    def test_teardown_rechecks_process_command_before_launching_a_replacement(self):
        teardown = method(self.service, "teardownLoop")
        launch = method(self.service, "launchLocked")
        self.assertIn("isProcessCommandCurrent(currentProcessCommandGeneration())", teardown)
        self.assertIn("pendingStart = false", teardown)
        self.assertIn("pendingRestart = false", teardown)
        self.assertIn("pendingRestartGeneration = null", teardown)
        self.assertLess(teardown.index("isProcessCommandCurrent(currentProcessCommandGeneration())"),
                        teardown.index("launchLocked()"))
        self.assertIn("isProcessCommandCurrent(processCommandGeneration)", launch)
        self.assertIn("pendingStart = false", launch)
        self.assertIn("pendingRestart = false", launch)

    def test_launched_owner_lineage_is_durable_before_process_publication(self):
        run = method(self.service, "runRuntime")
        lineage = method(self.service, "readProcessOwnerLineage")
        persist = "writeProcessOwnerRecord(launchRoot, ownerToken, launchedLineage.identities, launchedLineage.unresolved)"
        self.assertIn(persist, run)
        self.assertIn("ProcUtil.captureOwnedLineage(launchRoot, ownerToken, ProcUtil.list())", run)
        self.assertLess(run.index(persist), run.index("processOwner = ProcessOwner("))
        # A failed pb.start now creates no record at all. A successful launch
        # cannot execute before the complete identity is durable.
        self.assertNotIn("writeProcessOwnerRecord(launchRoot, ownerToken)", run)
        self.assertLess(run.index(persist), run.index("gate.write("))
        wait = method(self.service, "waitForProcessExit")
        self.assertIn("refreshOwnedLineage(root, ownerToken, lineage)", wait)
        self.assertIn("return proc.waitFor()", wait)
        self.assertIn("process owner lineage is unavailable", lineage)

    def test_unexpected_running_publication_failure_is_not_command_cancellation(self):
        run = method(self.service, "runRuntime")
        publish = method(self.service, "publishRunningIfCurrent")
        self.assertIn("RunningPublicationResult", self.service)
        self.assertIn("COMMAND_CANCELLED", publish)
        self.assertIn("UnexpectedRunningPublicationException", publish)
        self.assertIn("!proc.isAliveCompat()", publish)
        self.assertIn("!installer.markHealthy", publish)
        self.assertIn("when (publishRunningIfCurrent(", run)
        self.assertIn("RunningPublicationResult.COMMAND_CANCELLED", run)
        self.assertIn("throw PayloadInstaller.InstallCancelledException", run)
        self.assertNotIn("throw PayloadInstaller.InstallCancelledException", publish)

    def test_child_discovery_timeout_cannot_publish_an_unverified_owner(self):
        run = method(self.service, "runRuntime")
        publish = method(self.service, "publishRunningIfCurrent")
        self.assertIn("ProcUtil.findOwnedChild(ownerToken)", run)
        self.assertIn("?: throw IOException", run)
        self.assertNotIn("child?.pid ?: 0", run)
        self.assertNotIn("child?.startTime ?: 0L", run)
        self.assertIn("if (!ownerIsCurrentLocked(owner))", publish)

    def test_unresolved_owner_identity_is_scoped_to_the_durable_owner_lineage(self):
        self.assertIn("ownerTokenKnown", self.procutil)
        self.assertIn("OwnerTokenRead", self.procutil)
        self.assertIn("ownerTokenKnown = false", self.procutil)
        self.assertIn("ownerTokenKnown = token != null", self.procutil)
        candidates = method(self.procutil, "ownedCandidates")
        sweep = method(self.procutil, "sweep")
        self.assertIn("referencesRoot(proc, rootPath)", self.procutil)
        self.assertIn("proc.pid in currentLineage", candidates)
        self.assertIn("if (!candidate)", candidates)
        self.assertIn("ownerTokenKnown", candidates)
        self.assertIn("throw IOException", candidates)
        self.assertIn("ownedCandidates(rootPath, ownerToken, snapshot)", sweep)
        self.assertIn("if (ownerToken.isNullOrBlank())", candidates)
        self.assertIn("return emptyList()", candidates)
        self.assertIn("filter { it.ownerTokenKnown && it.ownerToken == ownerToken }", candidates)
        self.assertIn("Ambient tokenless processes", self.procutil)
        quiesce = self.service[self.service.index("private fun quiescePayload(\n        root: String,\n        permit"):self.service.index("    private fun waitHealthy")]
        self.assertIn("val durableOwnerToken = readProcessOwnerRecord(root)", quiesce)
        self.assertIn("val ownerToken = durableOwnerToken ?: capturedOwner?.ownerToken", quiesce)
        self.assertIn("ProcUtil.ownedCandidates(root, ownerToken", quiesce)
        self.assertNotIn("ownerToken != null && (!p.ownerTokenKnown", quiesce)

    def test_invalid_owner_metadata_cannot_be_cleared_as_unowned(self):
        metadata = method(self.service, "readProcessOwnerMetadata")
        clear = method(self.service, "clearProcessOwnerRecord")
        self.assertIn('if (value.optInt("format", -1) != 1)', metadata)
        self.assertIn('throw IOException("process owner record format is invalid")', metadata)
        self.assertIn("val metadata = readProcessOwnerMetadata(root) ?: return", clear)
        self.assertIn("if (ownerToken == null || metadata.ownerToken != ownerToken) return", clear)

    def test_owner_record_unlink_requires_confirmed_absence(self):
        require_body(self.service, "clearProcessOwnerRecord", '''
            synchronized(processWidePublicationLock) {
                val metadata = readProcessOwnerMetadata(root) ?: return
                if (ownerToken == null || metadata.ownerToken != ownerToken) return
                processOwnerRecord.delete()
                if (FileTools.exists(processOwnerRecord)) {
                    throw IOException("无法清理 process owner record")
                }
            }
        ''')
        tools = self.installer[self.installer.index("object FileTools"):]
        require_body(tools, "exists", "return lstat(file) != null")

    def test_post_sweep_cleanup_reuses_persisted_process_lineage(self):
        proc_lineage = method(self.procutil, "captureOwnedLineage")
        candidates = method(self.procutil, "ownedCandidates")
        quiesce = self.service[self.service.index("private fun quiescePayload(\n        root: String,\n        permit"):self.service.index("    private fun waitHealthy")]
        self.assertIn("data class OwnedLineage", self.procutil)
        self.assertIn("lineage?.identities", candidates)
        self.assertIn("if (!procEntryGone(pid))", candidates)
        self.assertIn("tracked process identity is unresolved", candidates)
        self.assertIn("val lineage = persistedLineage ?: capturedOwner?.lineage ?: ProcUtil.OwnedLineage(root, ownerToken)", quiesce)
        self.assertIn("captureOwnedLineage(root, ownerToken, initialSnapshot, lineage)", quiesce)
        self.assertIn("persistProcessOwnerLineage(root, ownerToken, lineage)", quiesce)
        self.assertIn("ProcUtil.sweep(root, ownerToken = ownerToken, lineage = lineage", quiesce)
        self.assertIn("ProcUtil.ownedCandidates(root, ownerToken, lineage = lineage)", quiesce)
        self.assertIn("ownedCandidates(rootPath, ownerToken, procs, lineage)", proc_lineage)

    def test_teardown_refuses_to_destroy_an_unverified_live_owner(self):
        stop = method(self.service, "stopRuntime")
        self.assertIn("val ownerVerified", stop)
        self.assertIn("if (processAlive && !ownerVerified && !pendingVerified)", stop)
        self.assertIn("pendingLaunchIsCurrentLocked(pending)", stop)
        self.assertIn('throw IOException("owned process identity unresolved during teardown")', stop)
        destroy = stop[stop.index("if (proc?.isAliveCompat() == true)"):]
        self.assertIn("ownerIsCurrentLocked(owner)", destroy)
        self.assertIn("teardownGenerationOwns(generation)", destroy)
        self.assertNotIn("else if (teardownGenerationOwns(generation)) {\n                    proc?.destroy()", stop)

    def test_stop_owned_cleanup_rechecks_teardown_without_joining_under_the_fence(self):
        stop_owned = method(self.service, "stopOwnedProcess")
        stop_runtime = method(self.service, "stopRuntime")
        self.assertNotIn("val skipForTeardown", stop_owned)
        self.assertIn("stopping && teardownInProgress", stop_owned)
        self.assertIn("processWideTeardownFence.lock()", stop_owned)
        self.assertIn("processWideTeardownFence.unlock()", stop_runtime)
        self.assertLess(stop_runtime.index("processWideTeardownFence.unlock()"), stop_runtime.index("worker?.join()"))
        self.assertLess(stop_runtime.index("worker?.join()"), stop_runtime.rindex("processWideTeardownFence.lock()"))

    def test_auto_restart_handoff_admission_matches_dispatch(self):
        accept = method(self.service, "acceptTeardownHandoff")
        dispatch = method(self.service, "dispatchTeardownStartIfCurrent")
        self.assertIn("Command.AUTO_RESTART", accept)
        self.assertIn("Command.AUTO_RESTART", dispatch)

    def test_stale_worker_cannot_destroy_or_clear_a_successor_process(self):
        stop = method(self.service, "stopOwnedProcess")
        self.assertIn("ownerMatches", stop)
        self.assertIn("if (!ownerMatches)", stop)
        self.assertLess(stop.index("if (ownerMatches)"), stop.index("proc.destroy()"))
        self.assertIn("processOwner === owner", stop)
        self.assertIn("process === proc", stop)
        self.assertIn("generation", stop)

    def test_stop_follower_acknowledges_its_start_id_after_owner_finishes(self):
        await_handoff = method(self.service, "awaitTeardownHandoff")
        stale = await_handoff[await_handoff.rfind("if (!currentLease)"):await_handoff.index("if (launchAfterHandoff)")]
        self.assertIn("success", stale)
        self.assertIn("stopSelfResult(startId)", stale)
        self.assertLess(stale.index("success"), stale.index("stopSelfResult(startId)"))
        self.assertIn("stopForegroundCompat()", stale)

    def test_recovery_failure_reconciles_a_preserved_pending_start(self):
        run = method(self.service, "runRuntime")
        recovery = run[run.index("} catch (recoveryFailure"):run.rindex("        } finally {")]
        self.assertIn("stopping = true", recovery)
        self.assertIn("teardownInProgress = true", recovery)
        self.assertIn("retainFailedTeardownForRetry(generation)", recovery)
        start = self.service[self.service.index("override fun onStartCommand") : self.service.index("override fun onDestroy")]
        self.assertIn("worker?.isAlive != true", start)
        self.assertIn("launchLocked()", start)

    def test_legacy_migration_failure_preserves_marker_and_candidate_for_retry(self):
        finish = method(self.installer, "finishLegacyMigration")
        catch_start = finish.index("} catch", finish.index("legacy slot integrity validation failed"))
        catch_end = finish.index("        checkCancelled(cancelled)", catch_start)
        failure = finish[catch_start:catch_end]
        self.assertIn("throw t", failure)
        self.assertNotIn("legacy-unusable", failure)
        self.assertNotIn("deleteLegacyMarkerOrRecord(id)", failure)
        self.assertNotIn("return", failure)

    def test_legacy_marker_without_manifest_fails_closed(self):
        finish = method(self.installer, "finishLegacyMigration")
        self.assertIn('throw IOException("迁移标记缺少 manifest")', finish)
        self.assertNotIn("legacyManifest = marker.optJSONObject(\"manifest\") ?: return", finish)

    def test_successful_marker_retry_clears_the_legacy_status_record(self):
        delete = method(self.installer, "deleteLegacyMarkerOrRecord")
        clear = method(self.installer, "clearLegacyStatus")
        self.assertIn("clearLegacyStatus()", delete)
        self.assertIn("LEGACY_STATUS_FILE", clear)
        self.assertLess(delete.index("legacyMarker.delete()"), delete.index("clearLegacyStatus()"))

    def test_legacy_status_cleanup_retries_after_marker_unlink_without_marker_gate(self):
        migration = method(self.installer, "migrateLegacy")
        retry = method(self.installer, "retryPendingLegacyStatusCleanup")
        delete = method(self.installer, "deleteLegacyMarkerOrRecord")
        self.assertLess(migration.index("retryPendingLegacyStatusCleanup()"), migration.index("if (activeSlotId() != null"))
        self.assertIn("migration-marker-pending-delete", retry)
        self.assertIn("migration-status-pending-clear", retry)
        self.assertIn("if (FileTools.exists(legacyMarker)) return", retry)
        self.assertLess(delete.index('put("status", "migration-status-pending-clear")'), delete.index("legacyMarker.delete()"))
        self.assertLess(delete.index("legacyMarker.delete()"), delete.index("clearLegacyStatus()"))

    def test_prune_quiesces_every_slot_before_discard_and_health_paths_pass_it(self):
        prune = method(self.installer, "pruneSlots")
        rollback = method(self.installer, "rollbackWithCommit")
        healthy = method(self.installer, "markHealthy")
        publish = method(self.service, "publishRunningIfCurrent")
        install = method(self.installer, "install")
        self.assertIn("val children = slotsDir.listFiles()", prune)
        self.assertIn("quiescence callback required", prune)
        self.assertIn("discardedRoots.forEach { beforeDiscard?.invoke(it) }", prune)
        self.assertIn("pruneSlots(beforeDiscard)", rollback)
        self.assertIn("pruneSlots(beforeDiscard)", healthy)
        self.assertIn("beforeDiscard: ((String) -> Unit)? = null", install)

    def test_launch_persists_a_forked_reparented_lineage_before_gate_release(self):
        run = body(self.service, "runRuntime")
        require_order(
            run,
            "ProcUtil.findOwnedChild(ownerToken)",
            "val launchedLineage = ProcUtil.captureOwnedLineage(launchRoot, ownerToken, ProcUtil.list())",
            "if (launchedLineage.unresolved)",
            "writeProcessOwnerRecord(launchRoot, ownerToken, launchedLineage.identities, launchedLineage.unresolved)",
            "processOwner = ProcessOwner(",
            'gate.write((ownerToken + "\\n").toByteArray(Charsets.UTF_8))',
        )
        self.assertNotIn("mapOf", run)
        position(run, "launchedLineage.identities.isEmpty()")

    def test_owned_candidates_retain_exact_token_descendants_after_reparenting(self):
        candidates = body(self.procutil, "ownedCandidates")
        for fragment in (
            "filter { it.ownerTokenKnown && it.ownerToken == ownerToken }",
            "listOf(owner.pid) + descendants(owner.pid, snapshot)",
            "lineage?.identities?.toMap()?.forEach",
            "lineage?.identities?.put(proc.pid, proc.startTime)",
            "val tokenMatch = proc.ownerTokenKnown && proc.ownerToken == ownerToken",
        ):
            position(candidates, fragment)
        mutant = self.procutil.replace(
            "listOf(owner.pid) + descendants(owner.pid, snapshot)",
            "listOf(owner.pid)",
            1,
        )
        with self.assertRaisesRegex(AssertionError, "missing production tokens"):
            mutated = body(mutant, "ownedCandidates")
            position(mutated, "listOf(owner.pid) + descendants(owner.pid, snapshot)")

    def test_orphan_lineage_fixture_keeps_identity_after_parent_exit(self):
        # Source-only fixture: the child was observed under the exact owner,
        # then reparented and lost both root argv and readable token metadata.
        # The persisted PID/start-time pair is the only safe identity left.
        observed = {"pid": 4102, "ppid": 4101, "start_time": 77}
        orphaned = {"pid": 4102, "ppid": 1, "start_time": 77,
                    "cmdline": "/system/bin/orphan", "owner_token_known": False}
        self.assertEqual(observed["pid"], orphaned["pid"])
        self.assertEqual(observed["start_time"], orphaned["start_time"])
        self.assertNotEqual(observed["ppid"], orphaned["ppid"])
        self.assertNotIn("/files/hermes-agent-slots/payload-a", orphaned["cmdline"])

        candidates = body(self.procutil, "ownedCandidates")
        require_order(
            candidates,
            "lineage?.identities?.toMap()?.forEach",
            "if (current.startTime != expectedStartTime)",
            "if (expectedStartTime <= 0L || !current.ownerTokenKnown || current.ownerToken != ownerToken)",
            "throw IOException(\"tracked process owner identity is unresolved\")",
        )
        self.assertNotIn("current.ppid", candidates)
        self.assertNotIn("referencesRoot(current", candidates)

        mutant = self.procutil.replace("lineage?.identities?.toMap()?.forEach", "emptyList<Int>().forEach", 1)
        with self.assertRaisesRegex(AssertionError, "missing production tokens"):
            mutated = body(mutant, "ownedCandidates")
            position(mutated, "lineage?.identities?.toMap()?.forEach")

    def test_proc_discovery_failures_are_unresolved_instead_of_absent(self):
        listing = body(self.procutil, "list")
        position(listing, 'File("/proc").list() ?: throw IOException')
        position(listing, 'readProcBytes(pid, "stat")')
        position(listing, 'readProcBytes(pid, "cmdline")')
        self.assertNotIn("readBytes", listing)
        self.assertNotIn('""', listing)
        require_body(self.procutil, "readProcBytes", '''
            return try {
                File("/proc/$pid/$name").readBytes()
            } catch (error: Throwable) {
                if (procEntryGone(pid)) null
                else throw IOException("无法读取 /proc/$pid/$name", error)
            }
        ''')
        require_body(self.procutil, "procEntryGone", '''
            return
            try {
                Os.stat("/proc/$pid")
                false
            } catch (error: ErrnoException) {
                if (error.errno == OsConstants.ENOENT || error.errno == OsConstants.ESRCH) true
                else throw IOException("无法确认 /proc/$pid 是否仍存在", error)
            }
        ''')

    def test_embedded_payload_root_references_use_safe_argument_boundaries(self):
        require_body(self.procutil, "referencesRoot", '''
            val root = rootPath.trimEnd('/')
            if (root.isBlank()) throw IOException("payload root is blank")
            return proc.cmdline.split(Regex("[\\\\u0000\\\\s]+")) .any { argument ->
                val value = when {
                    argument.startsWith("--payload-root=") -> argument.removePrefix("--payload-root=")
                    else -> argument
                }
                value == root || value.startsWith("$root/")
            }
        '''.replace(") .any", ").any"))
        matches = body(self.procutil, "matches")
        position(matches, "referencesRoot(proc, rootPath)")
        mutant = self.procutil.replace('argument.startsWith("--payload-root=")', 'false', 1)
        with self.assertRaisesRegex(AssertionError, "referencesRoot"):
            require_body(mutant, "referencesRoot", '''
                val root = rootPath.trimEnd('/')
                if (root.isBlank()) throw IOException("payload root is blank")
                return proc.cmdline.split(Regex("[\\\\u0000\\\\s]+")) .any { argument ->
                    val value = when {
                        argument.startsWith("--payload-root=") -> argument.removePrefix("--payload-root=")
                        else -> argument
                    }
                    value == root || value.startsWith("$root/")
                }
            '''.replace(") .any", ").any"))

    def test_no_trusted_manifest_migration_quiesces_before_status_or_install(self):
        migration = body(self.installer, "migrateLegacy")
        no_manifest = block_after(migration, "if (legacyManifest == null)")
        invalid_id = block_after(migration, "if (id == null)")
        require_order(no_manifest, "quiesceLegacyRoot(beforeMigrate)", "checkCancelled(cancelled)",
                      "recordLegacyNoFallback()")
        require_order(invalid_id, "quiesceLegacyRoot(beforeMigrate)", "checkCancelled(cancelled)",
                      "recordLegacyNoFallback()")
        require_body(self.installer, "quiesceLegacyRoot", '''
            val quiesce = beforeMigrate ?: throw IOException("quiescence callback required before legacy migration")
            quiesce(legacyRoot.absolutePath)
        ''')
        install = body(self.installer, "install")
        position(install, "migrateLegacy(cancelled, beforeDiscard)")
        self.assertLess(position(install, "migrateLegacy(cancelled, beforeDiscard)"),
                        position(install, "slotsDir.mkdirs()"))

    def test_start_during_natural_exit_is_queued_until_the_retiring_worker_is_gone(self):
        start = body(self.service, "onStartCommand")
        live_start = start[position(start, "val liveWorkerStart"):position(start, "if (!syntheticHandoff && !liveWorkerStart)")]
        position(live_start, "!workerRetiring")
        position(live_start, "process?.isAliveCompat() != false")
        retiring = start[position(start, "else if (worker?.isAlive == true") :]
        require_order(
            retiring,
            "process?.isAliveCompat() == false",
            "pendingStart = true",
            "activeTeardownGeneration = commandGeneration",
            "activeTeardownProcessGeneration = currentProcessCommandGeneration()",
        )
        run = body(self.service, "runRuntime")
        require_order(run, "waitForProcessExit(proc, launchRoot, ownerToken, launchedLineage)",
                      "markWorkerRetiring()", "stopOwnedProcess(attemptedRoot, generation, proc, processCommandGeneration, ownerToken)")
        finish = body(self.service, "finishRuntimeWorker")
        for fragment in (
            "latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)",
        ):
            position(finish, fragment)
        replacement = body(self.service, "scheduleLaunchAfterWorkerExit")
        position(replacement, "latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)")

    def test_prune_refreshes_the_authoritative_launch_root(self):
        run = body(self.service, "runRuntime")
        post_prune = run[position(run, "installer.pruneStaleSlots(::quiescePayload)"):]
        require_order(
            post_prune,
            "installer.pruneStaleSlots(::quiescePayload)",
            "attemptedRoot = installer.root.absolutePath",
            'val launchRoot = attemptedRoot ?: throw IOException("payload root unavailable before launch")',
            "RuntimeEnv.command(File(launchRoot), manifest, port)",
            "RuntimeEnv.environment(this, File(launchRoot), manifest, token)",
            "ProcUtil.isCurrent(childPid, childStartTime, ownerToken, launchRoot)",
            "writeProcessOwnerRecord(launchRoot, ownerToken, launchedLineage.identities, launchedLineage.unresolved)",
        )
        self.assertNotIn("RuntimeEnv.command(installer.root", self.service)
        self.assertNotIn("RuntimeEnv.environment(this, installer.root", self.service)

    def test_lineage_refreshes_after_parent_exit_and_retains_unresolved_metadata(self):
        wait = method(self.service, "waitForProcessExit")
        refresh = "refreshOwnedLineage(root, ownerToken, lineage)"
        self.assertGreaterEqual(wait.count(refresh), 2)
        self.assertLess(wait.rfind(refresh), wait.index("return proc.waitFor()"))

        candidates = method(self.procutil, "ownedCandidates")
        self.assertIn("lineage?.unresolved", candidates)
        self.assertIn("lineage.unresolved = true", candidates)
        self.assertIn("referencesRoot(it, rootPath)", candidates)

        write = method(self.service, "writeProcessOwnerRecord")
        metadata = method(self.service, "readProcessOwnerMetadata")
        read_lineage = method(self.service, "readProcessOwnerLineage")
        persist = method(self.service, "persistProcessOwnerLineage")
        self.assertIn('put("lineage_unresolved",', write)
        self.assertIn("lineageUnresolved", metadata)
        self.assertIn("record.lineageUnresolved", read_lineage)
        self.assertIn("lineage.unresolved", persist)

    def test_unresolved_lineage_reconciles_persisted_identities_before_fail_closed(self):
        candidates = body(self.procutil, "ownedCandidates")
        require_order(
            candidates,
            "lineage?.identities?.toMap()?.forEach",
            "if (current == null)",
            "if (!procEntryGone(pid))",
            "if (current.startTime != expectedStartTime)",
            "if (lineage?.unresolved == true)",
            "lineage.unresolved = false",
        )
        self.assertIn("lineage.unresolved = true", self.procutil)
        self.assertIn("tracked process identity is unresolved", self.procutil)

    def test_unreadable_descendant_is_persisted_before_cleanup_is_blocked(self):
        candidates = body(self.procutil, "ownedCandidates")
        current = candidates[position(candidates, "val currentCandidates = snapshot.filter") :]
        require_order(
            current,
            "if (lineage != null)",
            "lineage.identities[proc.pid] = proc.startTime",
            "lineage.unresolved = true",
            'throw IOException("process owner identity is unresolved")',
        )

    def test_quiesce_persists_lineage_even_when_late_scan_throws(self):
        start = self.service.index("private fun quiescePayload(\n        root: String,\n        permit")
        end = self.service.index("    /** Capture lineage", start)
        quiesce_source = self.service[start:end]
        quiesce = tokens(quiesce_source)
        require_order(
            quiesce,
            "val lineage = persistedLineage ?: capturedOwner?.lineage ?: ProcUtil.OwnedLineage(root, ownerToken)",
            "try",
            "ProcUtil.captureOwnedLineage(root, ownerToken, initialSnapshot, lineage)",
            "val owners = ProcUtil.ownedCandidates(root, ownerToken, initialSnapshot, lineage)",
            "ProcUtil.sweep(root, ownerToken = ownerToken, lineage = lineage, permit = permit)",
            "val remaining = ProcUtil.ownedCandidates(root, ownerToken, lineage = lineage)",
            "clearProcessOwnerRecord(root, ownerToken)",
            "} finally {",
        )
        finally_pos = position(quiesce, "} finally {")
        persist_tokens = tokens("persistProcessOwnerLineage(root, ownerToken, lineage")
        persist_positions = [
            index for index in range(len(quiesce) - len(persist_tokens) + 1)
            if quiesce[index:index + len(persist_tokens)] == persist_tokens
        ]
        self.assertTrue(persist_positions)
        self.assertGreater(persist_positions[-1], finally_pos)
        self.assertIn("if (ownerToken != null && !ownerRecordCleared && permit())", quiesce_source)

    def test_unresolved_lineage_allows_verified_owner_cleanup_after_unknown_exit(self):
        candidates = method(self.procutil, "ownedCandidates")
        self.assertIn("unresolvedIdentities", candidates)
        self.assertNotIn("unresolvedProcessPresent", candidates)
        self.assertIn("lineage.unresolvedIdentities += pid", candidates)
        self.assertIn("lineage?.unresolvedIdentities?.remove(pid)", candidates)
        self.assertIn("lineage.unresolvedIdentities.isNotEmpty()", candidates)
        self.assertIn("lineage.unresolved = false", candidates)

        write = method(self.service, "writeProcessOwnerRecord")
        metadata = method(self.service, "readProcessOwnerMetadata")
        lineage = method(self.service, "readProcessOwnerLineage")
        persist = method(self.service, "persistProcessOwnerLineage")
        self.assertIn('put("unresolved_pids"', write)
        self.assertIn('optJSONArray("unresolved_pids")', metadata)
        self.assertIn("record.unresolvedIdentities", lineage)
        self.assertIn("lineage.unresolvedIdentities", persist)

    def test_teardown_requires_the_durable_owner_root_when_memory_owner_is_lost(self):
        stop = method(self.service, "stopRuntime")
        self.assertIn("val processRootSnapshot: String?", stop)
        self.assertIn("val durableRoot = readDurableProcessOwnerRoot()", stop)
        self.assertIn("durable process owner root changed during teardown", stop)
        self.assertIn("durableRoot ?: owner?.root ?: pending?.root", stop)
        self.assertNotIn("PayloadInstaller(this).root", stop)
        require_order(
            tokens(stop),
            "val durableRoot = readDurableProcessOwnerRoot()",
            "if (owner != null && durableRoot != null && durableRoot != owner.root)",
            "val cleanupRoot = durableRoot ?: owner?.root ?: pending?.root",
            "if (cleanupRoot == null",
            "quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)",
        )

    def test_prune_fails_closed_when_slot_enumeration_is_unavailable(self):
        prune = method(self.installer, "pruneSlots")
        self.assertIn("val children = slotsDir.listFiles()?.toList()", prune)
        self.assertIn('?: throw IOException("无法读取 payload slots")', prune)
        self.assertNotIn("listFiles()?.toList().orEmpty()", prune)

    def test_stale_synthetic_handoff_acknowledges_its_start_id(self):
        start = self.service[self.service.index("override fun onStartCommand"):self.service.index("override fun onDestroy")]
        rejected = start[start.index("if (syntheticHandoff && !acceptTeardownHandoff(intent))"):]
        rejected_body = rejected.split("return START_NOT_STICKY", 1)[0]
        self.assertIn("stopSelfResult(startId)", rejected_body)
        self.assertIn("startForeground", start)
        self.assertIn("stopForegroundCompat()", rejected_body)

    def test_idempotent_start_does_not_cancel_startup_or_queue_healthy_replacement(self):
        start = self.service[self.service.index("override fun onStartCommand"):self.service.index("override fun onDestroy")]
        self.assertIn("process?.isAliveCompat() != false", start)
        self.assertIn("process?.isAliveCompat() == false", start)
        self.assertNotIn("process?.isAliveCompat() != true", start)
        # A duplicate START while the worker is still installing/starting
        # (null process) or already healthy must be a no-op. Only the explicit
        # worker-retiring/dead-process race may queue a replacement.
        self.assertNotIn("// Preserve a repeated START after the liveness check.", start)
        race = start[start.index("else if (worker?.isAlive == true &&"):]
        self.assertIn("pendingStart = true", race)
        finish = method(self.service, "finishRuntimeWorker")
        self.assertIn("autoRestartLease == null", finish)

    def test_terminal_failure_fences_pending_start_before_worker_replacement(self):
        fence = method(self.service, "fenceTerminalFailure")
        self.assertIn("if (commandGeneration == generation)", fence)
        self.assertIn("terminalFailureGeneration = generation", fence)
        self.assertIn("if (worker === Thread.currentThread()) workerRetiring = true", fence)
        self.assertIn("pendingStart = false", fence)
        finish = method(self.service, "finishRuntimeWorker")
        self.assertIn("val terminalFailure = terminalFailureGeneration == commandGeneration", finish)
        self.assertIn("!terminalFailure", finish)
        run = method(self.service, "runRuntime")
        self.assertGreaterEqual(run.count("fenceTerminalFailure(generation)"), 3)
        budget = run[run.index("if (crashTimes.size <= MAX_AUTO_RESTARTS"):]
        self.assertIn("fenceTerminalFailure(generation)", budget)
        self.assertLess(budget.index("fenceTerminalFailure(generation)"), budget.index("failIfCurrent("))

    def test_first_install_pruning_creates_a_missing_slots_root(self):
        ensure = method(self.installer, "ensureSlotsRoot")
        prune = method(self.installer, "pruneSlots")
        self.assertIn("slotsDir.mkdirs()", ensure)
        self.assertIn("slotsDir.isDirectory", ensure)
        self.assertLess(ensure.index("ensureCanonicalInside(filesDir, slotsDir)"), ensure.index("slotsDir.mkdirs()"))
        self.assertLess(prune.index("ensureSlotsRoot()"), prune.index("slotsDir.listFiles()"))

    def test_stop_with_no_process_is_a_terminal_stopped_transition(self):
        stop = method(self.service, "stopRuntime")
        self.assertIn("val noProcessToClean", stop)
        self.assertIn("proc == null", stop)
        self.assertIn("owner == null", stop)
        self.assertIn("pending == null", stop)
        self.assertIn("processRootSnapshot == null", stop)
        self.assertIn("durableRoot == null", stop)
        self.assertIn("if (!noProcessToClean)", stop)
        self.assertLess(stop.index("val noProcessToClean"), stop.index("无法确定 durable payload root"))
        self.assertIn("HermesRuntime.Phase.STOPPED", stop)
        teardown = method(self.service, "teardownLoop")
        self.assertIn("if (stopSelfResult(teardownStartId)) stopForegroundCompat()", teardown)

    def test_unresolved_lineage_clears_after_every_persisted_identity_is_proven_gone(self):
        candidates = method(self.procutil, "ownedCandidates")
        unresolved = tokens(candidates[candidates.index("if (lineage?.unresolved == true)"):])
        self.assertNotIn("lineage.identities.isEmpty()", unresolved)
        require_order(
            unresolved,
            "if (lineage.unresolvedIdentities.isNotEmpty())",
            'throw IOException("process owner lineage is unresolved")',
            "lineage.unresolved = false",
        )

    def test_empty_lineage_persists_until_quiesce_consumes_the_owner_record(self):
        persist = method(self.service, "persistProcessOwnerLineage")
        self.assertIn("if (lineage.identities.isEmpty())", persist)
        empty_branch = persist[persist.index("if (lineage.identities.isEmpty())"):]
        require_order(
            tokens(empty_branch),
            "if (lineage.identities.isEmpty())",
            "if (lineage.unresolved || lineage.unresolvedIdentities.isNotEmpty())",
            'throw IOException("process owner lineage is unresolved")',
            "return",
            "writeProcessOwnerRecord(",
        )
        self.assertNotIn("clearProcessOwnerRecord", persist)
        self.assertIn("lineage.identities.isEmpty()", persist)
        self.assertIn("lineage.unresolvedIdentities.isNotEmpty()", persist)

    def test_slot_validation_propagates_unreadable_io_instead_of_quarantining_the_slot(self):
        validate = method(self.installer, "validateSlot")
        catches = validate[validate.index("catch (error: IOException)"):]
        require_order(
            tokens(catches),
            "catch (error: IOException)",
            "throw error",
            "catch (error: ErrnoException)",
            "catch (error: SecurityException)",
            "catch (_: Throwable)",
            "false",
        )
        self.assertEqual(catches.count('throw IOException("无法读取 payload slot", error)'), 2)
        prune = method(self.installer, "pruneSlots")
        require_order(
            tokens(prune),
            "val validActive =",
            "val validPrevious =",
            "val invalidActive =",
        )

    def test_slot_validation_probes_classify_missing_separately_from_unknown_io(self):
        validate = method(self.installer, "validateSlot")
        self.assertIn("val slotMode = FileTools.lstat(slot)?.st_mode ?: return false", validate)
        self.assertIn("OsConstants.S_ISDIR(slotMode)", validate)
        self.assertNotIn("slot.isDirectory", validate)
        require_body(self.installer, "hasExecuteBit", '''
            val mode = FileTools.lstat(file)?.st_mode ?: return false
            return !OsConstants.S_ISLNK(mode) && (mode and EXECUTE_BITS) != 0
        ''')
        require_body(self.installer, "isRegularNonSymlinkFile", '''
            val mode = FileTools.lstat(file)?.st_mode ?: return false
            return OsConstants.S_ISREG(mode) && !OsConstants.S_ISLNK(mode)
        ''')
        target = method(self.installer, "validateSymlinkTarget")
        require_order(tokens(target),
                      "if (FileTools.stat(targetFile) == null) return false",
                      "val targetMode = FileTools.lstat(targetFile)?.st_mode ?: return false")
        self.assertNotIn("targetFile.exists()", target)
        self.assertNotIn("catch", target)
        tools = self.installer[self.installer.index("object FileTools"):]
        require_body(tools, "exists", "return lstat(file) != null")
        require_body(tools, "isSymlink", '''
            val mode = lstat(file)?.st_mode ?: return false
            return OsConstants.S_ISLNK(mode)
        ''')
        for name in ("lstat", "stat"):
            expected = '''
                return try {
                    Os.NATIVE(file.absolutePath)
                } catch (error: ErrnoException) {
                    if (error.errno == OsConstants.ENOENT) null
                    else throw IOException("无法读取文件状态", error)
                } catch (error: SecurityException) {
                    throw IOException("无法读取文件状态", error)
                }
            '''.replace("NATIVE", name)
            with self.subTest(probe=name):
                require_body(tools, name, expected)
                for before, after in (
                    ("error.errno == OsConstants.ENOENT", "true"),
                    ('throw IOException("无法读取文件状态", error)', "null"),
                ):
                    with self.subTest(mutation=before):
                        with self.assertRaisesRegex(AssertionError, "production token contract changed"):
                            require_body(tools.replace(before, after), name, expected)

    def test_prune_never_promotes_a_rejected_previous_good_slot(self):
        prune = method(self.installer, "pruneSlots")
        prune_tokens = tokens(prune)
        require_order(
            prune_tokens,
            'val rejected = state.optStringOrNull("rejected")',
            'val validPrevious = previous?.takeIf { it != validActive && it != rejected && validateSlot(slotDir(it), null) }',
            "val newActive = validActive ?: validPrevious",
        )
        self.assertIn('rejected = state.optStringOrNull("rejected")', prune)

    def test_reused_pid_is_reconciled_without_dropping_unknown_live_safety(self):
        candidates = method(self.procutil, "ownedCandidates")
        self.assertIn("if (current.startTime <= 0L)", candidates)
        self.assertIn("lineage?.unresolvedIdentities?.add(pid)", candidates)
        self.assertIn("lineage?.identities?.remove(pid)", candidates)
        self.assertIn("lineage?.unresolvedIdentities?.remove(pid)", candidates)
        self.assertNotIn('throw IOException("tracked process identity changed")', candidates)
        self.assertLess(candidates.index("if (current.startTime <= 0L)"),
                        candidates.index("if (current.startTime != expectedStartTime)"))


if __name__ == "__main__":
    unittest.main()
