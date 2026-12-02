"""Source-bound Android integration contracts for Issue #5."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from android_runtime_fixes import patch_agent_launcher

ROOT = Path(__file__).resolve().parents[1]
KOTLIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"


class AndroidToolchainSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = (KOTLIN / "HermesRuntime.kt").read_text(encoding="utf-8")
        cls.asset_server = (KOTLIN / "AssetServer.kt").read_text(encoding="utf-8")
        cls.runtime_env = (KOTLIN / "RuntimeEnv.kt").read_text(encoding="utf-8")
        cls.hermes_service = (KOTLIN / "HermesService.kt").read_text(encoding="utf-8")
        cls.proc_util = (KOTLIN / "ProcUtil.kt").read_text(encoding="utf-8")
        cls.toolchain_manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        cls.proc_policy = (KOTLIN / "ProcSweepPolicy.java").read_text(encoding="utf-8")
        cls.selection_policy = (KOTLIN / "ToolchainSelectionPolicy.java").read_text(encoding="utf-8")
        cls.proc_policy_test = (ROOT / "android/native-tests/ProcSweepPolicyTest.java").read_text(encoding="utf-8")
        cls.selection_policy_test = (ROOT / "android/native-tests/ToolchainSelectionPolicyTest.java").read_text(encoding="utf-8")
        cls.relocator = (ROOT / "scripts/relocate_payload.py").read_text(encoding="utf-8")
        cls.terminal_stage = (ROOT / "scripts/stage_android_terminal.py").read_text(encoding="utf-8")
        cls.runtime_fixes = (ROOT / "scripts/android_runtime_fixes.py").read_text(encoding="utf-8")
        cls.smoke_env = (ROOT / "scripts/smoke_env.py").read_text(encoding="utf-8")
        cls.smoke = (ROOT / "scripts/smoke.sh").read_text(encoding="utf-8")
        cls.smoke_webui = (ROOT / "scripts/smoke_webui.py").read_text(encoding="utf-8")
        cls.fetch_artifacts = (ROOT / "scripts/fetch_toolchain_artifacts.py").read_text(encoding="utf-8")
        cls.workflow = (ROOT / ".github/workflows/build-apk.yml").read_text(encoding="utf-8")
        cls.catalog = json.loads(
            (ROOT / "android/app/src/main/assets/toolchain/catalog.json").read_text(encoding="utf-8")
        )
        cls.lock = json.loads(
            (ROOT / "toolchain/termux-catalog.lock.json").read_text(encoding="utf-8")
        )

    def test_catalog_is_locked_for_termux_arm64_and_verified(self):
        self.assertEqual(self.catalog["schema_version"], 1)
        self.assertEqual(self.catalog["target"]["abi"], "arm64-v8a")
        self.assertEqual(self.catalog["target"]["triple"], "linux-arm64-bionic")
        self.assertEqual(self.catalog["repository"]["signature"]["status"], "verified")
        self.assertEqual(self.catalog["repository"]["signature"]["verified_by"], "gpgv")
        self.assertIn("keyring_artifact", self.catalog["repository"])
        self.assertTrue(all(item.get("source", {}).get("package") for item in self.catalog["packages"]))
        self.assertTrue(all(item.get("license") for item in self.catalog["packages"]))
        names = {item["name"] for item in self.catalog["packages"]}
        self.assertTrue({"bash", "git", "curl", "wget", "tar", "unzip"} <= names)

    def test_issue5_requested_tools_are_locked_with_declared_entrypoints(self):
        requested = {
            "ripgrep": "bin/rg",
            "ffmpeg": "bin/ffmpeg",
            "python": "bin/python",
            "nodejs": "bin/node",
            "npm": "bin/npm",
            "uv": "bin/uv",
        }
        catalog_by_name = {item["name"]: item for item in self.catalog["packages"]}
        self.assertTrue(set(requested) <= set(self.lock["roots"]))
        self.assertTrue(set(requested) <= set(catalog_by_name))
        for name, entrypoint in requested.items():
            package = catalog_by_name[name]
            self.assertEqual(package["entrypoints"], [entrypoint])
            self.assertRegex(package["artifact"]["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(package["artifact"]["size"] > 0)
            self.assertEqual(package["source"]["package"], name)

    def test_catalog_and_source_lock_have_one_repository_identity(self):
        catalog_repo = self.catalog["repository"]
        lock_repo = self.lock["repository"]
        for field in ("inrelease_sha256", "packages_index_sha256", "key_fingerprint"):
            self.assertEqual(catalog_repo[field].lower(), lock_repo[field].lower())
        self.assertEqual(
            catalog_repo["keyring_artifact"]["sha256"],
            lock_repo["keyring_artifact"]["sha256"],
        )

    def test_runtime_status_exposes_versioned_toolchain_inventory(self):
        self.assertIn("ToolchainManager.inventoryJson", self.runtime)
        self.assertIn('put("androidApi",', self.runtime)
        self.assertIn('put("abi",', self.runtime)
        self.assertIn('put("schemaVersion",', self.runtime)
        self.assertIn('put("toolchain",', self.runtime)
        self.assertIn('put("capabilitySchemaVersion",', self.runtime)
        self.assertIn('put("capabilities", capabilitiesJson())', self.runtime)
        self.assertIn('fun statusJson(includeToken: Boolean)', self.runtime)
        capability_ids = re.findall(r'capability\(this,\s*"([a-z_]+)"', self.runtime)
        self.assertEqual(len(capability_ids), 13)
        self.assertNotIn("toolchain", capability_ids)

    def test_asset_server_has_explicit_toolchain_query(self):
        self.assertIn('"toolchain.json"', self.asset_server)
        self.assertIn("ToolchainManager.inventoryJson", self.asset_server)
        self.assertIn("HermesRuntime.statusJson(context, includeToken = true)", self.asset_server)

    def test_runtime_environment_consumes_active_tool_exports(self):
        self.assertIn("ToolchainManager.environmentSnapshot", self.runtime_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_ROOT", self.runtime_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_CATALOG", self.runtime_env)
        self.assertIn('"LD_LIBRARY_PATH"', self.runtime_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_BASE_PATH", self.runtime_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_BASE_LD_LIBRARY_PATH", self.runtime_env)

    def test_runtime_environment_uses_one_atomic_toolchain_snapshot(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        self.assertIn("data class EnvironmentSnapshot", manager)
        self.assertIn("fun environmentSnapshot(context: Context)", manager)
        self.assertIn("private fun pathEntriesFromState", manager)
        self.assertIn("authoritativeState(toolchainRoot, catalog)", manager)

        start = self.runtime_env.index("    fun environment(")
        end = self.runtime_env.index("    /**\n     * Start the WebUI", start)
        environment = self.runtime_env[start:end]
        self.assertIn("ToolchainManager.environmentSnapshot(context)", environment)
        self.assertNotIn("ToolchainManager.pathEntries(context", environment)
        self.assertEqual(environment.count("environmentSnapshot(context)"), 1)

        snapshot_start = manager.index("    fun environmentSnapshot(context: Context)")
        snapshot_end = manager.index("    fun pathEntries(", snapshot_start)
        snapshot = manager[snapshot_start:snapshot_end]
        self.assertEqual(snapshot.count("authoritativeState(toolchainRoot, catalog)"), 1)
        self.assertIn('pathEntriesFromState(context, catalog, state, "path")', snapshot)
        self.assertIn('pathEntriesFromState(context, catalog, state, "ld_library_path")', snapshot)

    def test_runtime_wrapper_uses_post_exec_identity_and_stop_tree_pid(self):
        self.assertIn("RuntimeEnv.processIdentity(installer.root)", self.hermes_service)
        self.assertIn("fun processIdentity(root: File)", self.runtime_env)
        self.assertIn("val script = processIdentity(root)", self.runtime_env)
        self.assertIn("ProcUtil.findChild(ownership.identity, ownership.marker)", self.hermes_service)
        self.assertNotIn("ProcUtil.findChild(cmd[0])", self.hermes_service)
        self.assertIn("ProcUtil.stopTree(target, ownership.marker", self.hermes_service)
        self.assertIn("processPid(it)", self.hermes_service)
        self.assertIn("HERMES_ANDROID_LAUNCH_ID", self.hermes_service)
        self.assertIn("ProcUtil.isOwnedChild(ownership.pid, ownership.identity, ownership.marker)", self.hermes_service)
        self.assertIn("ProcUtil.findChild(ownership.identity, ownership.marker)", self.hermes_service)

        self.assertIn("teardownIncomplete", self.hermes_service)
        self.assertIn("val preserveActiveStart", self.hermes_service)
        self.assertIn("worker?.isAlive == true", self.hermes_service)
        self.assertIn("val commandGeneration = if (preserveActiveStart)", self.hermes_service)
        self.assertNotIn("@Synchronized\n    private fun stopRuntime", self.hermes_service)
        self.assertIn("private fun stopRuntime(expectedGeneration: Long?, cleanupToken: Any? = null): TeardownResult", self.hermes_service)
        self.assertIn("private fun stopRuntimeOwned(ownership: RuntimeOwnership): TeardownResult", self.hermes_service)
        self.assertIn("ownership = RuntimeOwnership(process, pid, processIdentity, launchMarker, worker)", self.hermes_service)
        self.assertIn("private fun sameRuntime(ownership: RuntimeOwnership)", self.hermes_service)
        self.assertIn("process == null && ownership.process != null && !ownership.process.isAliveCompat()", self.hermes_service)
        self.assertIn("HermesCleanupOwner.acquireTeardown", self.hermes_service)
        self.assertIn("HermesCleanupOwner.reserveTeardown(lifecycleGeneration.get())", self.hermes_service)
        self.assertIn("HermesCleanupOwner.cancelReservation", self.hermes_service)
        self.assertIn("val acquired: Any?", self.hermes_service)
        self.assertIn("HermesCleanupOwner.acquireTeardown(it, expectedGeneration)", self.hermes_service)
        self.assertIn("HermesCleanupOwner.isOwner", self.hermes_service)
        self.assertIn("HermesCleanupOwner.admitStart", self.hermes_service)
        self.assertIn("TeardownResult.STALE", self.hermes_service)
        self.assertIn("stopRuntime(commandGeneration, teardownToken)", self.hermes_service)
        self.assertIn("admitRestart(commandGeneration, startId)", self.hermes_service)
        self.assertIn("latestStartId = startId", self.hermes_service)
        self.assertIn("latestStartId != startId", self.hermes_service)
        self.assertIn("AtomicLong", self.hermes_service)
        self.assertIn("lifecycleGeneration.incrementAndGet()", self.hermes_service)
        self.assertIn("@Synchronized\n    override fun onStartCommand", self.hermes_service)
        self.assertIn("stopSelfResult(startId)", self.hermes_service)
        self.assertNotIn("stopSelf()", self.hermes_service)
        self.assertIn("pendingStart", self.hermes_service)
        self.assertIn("handoffToQueuedStart", self.hermes_service)
        self.assertIn("if (handoffToQueuedStart) stopping = false", self.hermes_service)
        self.assertIn("queuePendingStart", self.hermes_service)
        self.assertIn("ensurePendingStartRetryLocked", self.hermes_service)
        self.assertIn("pendingStartRetryActive", self.hermes_service)
        self.assertIn("val replacement = pendingStart", self.hermes_service)
        self.assertIn("if (HermesCleanupOwner.isActive())", self.hermes_service)
        self.assertIn("launch(request.generation, request.startId)", self.hermes_service)
        self.assertNotIn("stopRuntime(request.generation)", self.hermes_service)
        self.assertIn("private fun beginTeardown(): Any?", self.hermes_service)
        self.assertIn("teardownIncomplete = true", self.hermes_service)
        self.assertIn("HermesCleanupOwner.submit", self.hermes_service)
        self.assertIn("submit(cleanup: (Any) -> Boolean)", self.hermes_service)
        self.assertIn("acquireTeardown(existing: Any?, generation: Long?)", self.hermes_service)
        self.assertIn("fun release(token: Any, generation: Long?)", self.hermes_service)
        self.assertIn("activeGeneration", self.hermes_service)
        self.assertIn("activeToken === token && activeGeneration == generation", self.hermes_service)
        self.assertIn("activeThread === Thread.currentThread()", self.hermes_service)
        self.assertIn("while (true)", self.hermes_service)
        self.assertIn("firstError", self.hermes_service)
        self.assertIn("primaryError", self.hermes_service)
        self.assertIn("private fun waitForExit", self.hermes_service)
        self.assertNotIn("proc?.waitFor()", self.hermes_service)
        self.assertIn("if (!ProcUtil.stopTree(target, ownership.marker ?: \"\"))", self.hermes_service)
        self.assertIn("stopping = false", self.hermes_service[self.hermes_service.index("private fun admitRestart"):])
        self.assertIn("private fun runRuntime(generation: Long)", self.hermes_service)
        self.assertIn("val proc = synchronized(this)", self.hermes_service)
        self.assertIn("if (stopping || lifecycleGeneration.get() != generation) return", self.hermes_service)
        self.assertIn("pb.start().also", self.hermes_service)
        self.assertIn("process = it", self.hermes_service)
        self.assertIn("process === proc", self.hermes_service)
        self.assertIn("val failedWorker = Thread.currentThread()", self.hermes_service)
        self.assertIn("val restartBudget = crashTimes.size", self.hermes_service)
        self.assertIn("worker === failedWorker", self.hermes_service)
        self.assertIn("crashTimes.size == restartBudget", self.hermes_service)
        self.assertIn("workerRef?.isAlive == true", self.hermes_service)
        self.assertIn("ProcUtil.hasLaunchProcesses(marker)", self.hermes_service)
        self.assertIn("ProcUtil.stopMatchingLaunch(ownership.marker)", self.hermes_service)
        self.assertNotIn('phase = HermesRuntime.Phase.STOPPED, message = "已停止", exitCode = code', self.hermes_service)
        self.assertIn("fun isOwnedChild(pid: Int", self.proc_util)
        self.assertIn("fun stopMatchingChildren(exe: String", self.proc_util)
        self.assertIn("val startTime", self.proc_util)
        self.assertIn("fun snapshot(): ProcessSnapshot", self.proc_util)
        self.assertIn("data class SweepResult", self.proc_util)
        self.assertIn("val uid: Int?", self.proc_util)
        self.assertIn("if (uid == null)", self.proc_util)
        self.assertIn("if (proc.uid == null)", self.proc_util)
        self.assertIn("if (proc.uid != Process.myUid()) return ProcessSnapshot(emptyList(), false)", self.proc_util)
        self.assertIn("it.uid == Process.myUid()", self.proc_util)
        self.assertIn("fun hasLaunchProcesses", self.proc_util)
        self.assertIn("fun stopMatchingLaunch", self.proc_util)
        self.assertIn("fun signalVerified", self.proc_util)
        self.assertIn("repeat(3)", self.proc_util)
        self.assertIn("it.startTime == proc.startTime", self.proc_util)
        self.assertIn("fun stopTree(pid: Int, launchMarker: String, graceMs: Long = 8000): Boolean", self.proc_util)
        self.assertIn("owned.complete && owned.processes.isEmpty()", self.proc_util)
        self.assertIn("data class ProcessSnapshot", self.proc_util)
        self.assertIn("if (!current.complete) return ProcessSnapshot(emptyList(), false)", self.proc_util)
        self.assertIn("return !observed.complete || observed.processes.isNotEmpty()", self.proc_util)
        self.assertIn("data class LaunchEnvironment", self.proc_util)
        self.assertIn("data class SweepSeed", self.proc_util)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_ROOT=", self.proc_util)
        self.assertIn("private fun launchEnvironment", self.proc_util)
        self.assertIn("val discovered = ArrayList<SweepSeed>()", self.proc_util)
        self.assertIn("val seeds = discovered", self.proc_util)
        self.assertIn("legacyRootPath: String? = null", self.proc_util)
        self.assertIn("legacyIdentity: String? = null", self.proc_util)
        self.assertIn("hasLegacyIdentity", self.proc_util)
        self.assertIn("token == legacyIdentity", self.proc_util)
        self.assertNotIn("proc.cmdline.contains(legacyRootPath)", self.proc_util)
        self.assertIn("val legacyEvidence", self.proc_util)
        self.assertIn("val evidencePids = HashSet<Int>()", self.proc_util)
        self.assertIn("else if (expected != proc.startTime) {", self.proc_util)
        self.assertIn("return emptyList<Proc>() to false", self.proc_util)
        self.assertIn("private fun launchMarkerValue", self.proc_util)
        self.assertIn("val expectedStarts = linkedMapOf<Int, String>()", self.proc_util)
        self.assertIn("descendants(seed.proc.pid, initial.processes)", self.proc_util)
        self.assertIn("val seedByPid", self.proc_util)
        self.assertIn("val ownedMarkers", self.proc_util)
        self.assertIn("it.startTime == proc.startTime", self.proc_util)
        self.assertIn("requireMarker: Boolean = true", self.proc_util)
        self.assertIn("isDescendant", self.proc_util)
        self.assertIn("repeat(4)", self.proc_util)
        self.assertIn("var emptyPasses = 0", self.proc_util)
        self.assertIn("emptyPasses >= 3", self.proc_util)

        self.assertIn("if (!swept.complete)", self.hermes_service)
        self.assertIn("RuntimeEnv.processIdentity(installer.root)", self.hermes_service)
        self.assertIn("ProcUtil.sweep(", self.hermes_service)
        self.assertIn("stopTree(target, ownership.marker", self.hermes_service)
        stop_start = self.hermes_service.index("private fun stopRuntime(expectedGeneration")
        self.assertLess(
            self.hermes_service.index("if (expectedGeneration != null", stop_start),
            self.hermes_service.index("stopping = true", stop_start),
        )
        self.assertLess(
            self.hermes_service.index("stopRuntime(commandGeneration, teardownToken)", self.hermes_service.index("ACTION_STOP")),
            self.hermes_service.index("stopSelfResult(startId)"),
        )
        stop_command = self.hermes_service.index("ACTION_STOP")
        self.assertLess(
            self.hermes_service.index("val teardownToken = beginTeardown()", stop_command),
            self.hermes_service.index('thread(name = "hermes-stop")', stop_command),
        )
        restart_command = self.hermes_service.index("ACTION_RESTART")
        self.assertLess(
            self.hermes_service.index("val teardownToken = beginTeardown()", restart_command),
            self.hermes_service.index('thread(name = "hermes-restart")', restart_command),
        )
        handoff = self.hermes_service.index("if (pendingStart?.generation != request.generation")
        self.assertLess(
            self.hermes_service.index("val replacement = pendingStart", handoff),
            self.hermes_service.index("ensurePendingStartRetryLocked()", handoff),
        )
        relaunch_start = self.hermes_service.index('thread(name = "hermes-relaunch")')
        self.assertLess(
            self.hermes_service.index("failedWorker.join()", relaunch_start),
            self.hermes_service.index("launchNow(generation)", relaunch_start),
        )

    def test_legacy_sweep_policy_is_seed_and_start_bound(self):
        self.assertIn("legacySeedEvidence", self.proc_util)
        self.assertIn("seedByPid[proc.pid]?.legacy == true", self.proc_util)
        self.assertIn("expectedStarts[proc.pid]", self.proc_util)
        self.assertIn("seededLegacy", self.proc_policy)
        self.assertIn("expectedStart.equals(observedStart)", self.proc_policy)
        self.assertIn("!ProcSweepPolicy.legacySeedEvidence", self.proc_policy_test)

    def test_native_selection_policy_rejects_coerced_json_values(self):
        self.assertIn("selected.opt(\"version\")", self.toolchain_manager)
        self.assertIn("selected.opt(\"entry\")", self.toolchain_manager)
        self.assertIn("hashes.opt(hashKey)", self.toolchain_manager)
        self.assertIn("isSchemaVersion", self.toolchain_manager)
        self.assertIn("isCanonicalText", self.selection_policy)
        self.assertIn("Character.isWhitespace", self.selection_policy)
        self.assertIn("isSha256", self.selection_policy)
        self.assertIn("Integer.valueOf(30)", self.selection_policy_test)
        self.assertIn("Boolean.TRUE", self.selection_policy_test)
        self.assertIn("isSha256(Integer.valueOf(1))", self.selection_policy_test)

    def test_terminal_staging_preserves_approved_toolchain_environment(self):
        for key in ("PATH", "LD_LIBRARY_PATH", "HERMES_ANDROID_LAUNCH_ID", "HERMES_ANDROID_TOOLCHAIN_ROOT", "HERMES_ANDROID_TOOLCHAIN_CATALOG", "HERMES_ANDROID_TOOLCHAIN_SCRIPT", "HERMES_ANDROID_TOOLCHAIN_ALIAS_FD"):
            self.assertIn(f'"{key}"', self.terminal_stage)
        self.assertIn("_toolchain_script", self.terminal_stage)
        self.assertIn("_launch_marker = _base_env.get(\"HERMES_ANDROID_LAUNCH_ID\")", self.terminal_stage)
        self.assertIn('_child_env["HERMES_ANDROID_LAUNCH_ID"] = _launch_marker', self.terminal_stage)
        self.assertIn("_toolchain_anchor_fd = 3", self.terminal_stage)
        self.assertIn("_toolchain_anchor_reserved", self.terminal_stage)
        self.assertIn("_toolchain_anchor_owned", self.terminal_stage)
        self.assertIn("Reserve fd 3 only when it is free", self.terminal_stage)
        self.assertIn("_expected_identity", self.terminal_stage)
        self.assertIn("_toolchain_anchor_guard", self.terminal_stage)
        self.assertIn("_HERMES_ANDROID_TOOLCHAIN_ANCHOR_LOCK = threading.Lock()", self.terminal_stage)
        self.assertIn("with _HERMES_ANDROID_TOOLCHAIN_ANCHOR_LOCK", self.terminal_stage)
        self.assertIn("Embedded terminal spawn boundary changed", self.terminal_stage)
        self.assertIn("fd is occupied by another resource", self.terminal_stage)
        self.assertIn("fd was reused before repair", self.terminal_stage)
        self.assertLess(
            self.terminal_stage.index("Reserve fd 3 only when it is free"),
            self.terminal_stage.index("master_fd, slave_fd = os.openpty()", self.terminal_stage.index("Reserve fd 3 only when it is free")),
        )
        self.assertIn("if _anchor_root and _toolchain_anchor_reserved", self.terminal_stage)
        self.assertIn('"pass_fds": (3,) if _toolchain_anchor_ready else ()', self.terminal_stage)
        self.assertIn('"env"', self.terminal_stage)
        self.assertIn("_base_env = dict(os.environ)", self.terminal_stage)
        self.assertIn("_child_env = dict(_base_env)", self.terminal_stage)
        self.assertIn("env=_base_env", self.terminal_stage)
        self.assertNotIn('os.environ["PATH"]', self.terminal_stage)
        self.assertNotIn('os.environ["LD_LIBRARY_PATH"]', self.terminal_stage)
        self.assertNotIn("+ anchor)", self.terminal_stage)

    def test_direct_agent_launcher_propagates_resource_alias_fd(self):
        self.assertIn("tools/environments/local.py", self.runtime_fixes)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_ALIAS_FD", self.runtime_fixes)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_ROOT", self.runtime_fixes)
        self.assertIn("_toolchain_alias_pass_fds", self.runtime_fixes)
        self.assertIn("os.stat", self.runtime_fixes)
        self.assertIn("os.fstat(3)", self.runtime_fixes)
        self.assertIn("st_dev", self.runtime_fixes)
        self.assertIn("st_ino", self.runtime_fixes)
        self.assertIn("os.set_inheritable(3, True)", self.runtime_fixes)
        self.assertIn("pass_fds=_toolchain_alias_pass_fds", self.runtime_fixes)
        self.assertIn('run_env.get("HERMES_ANDROID_TOOLCHAIN_ALIAS_FD")', self.runtime_fixes)
        self.assertNotIn('os.environ.get("HERMES_ANDROID_TOOLCHAIN_ALIAS_FD")', self.runtime_fixes)

    def test_direct_agent_launcher_patch_applies_to_pinned_popen_contract(self):
        source = '''import os
import subprocess
_IS_WINDOWS = False

class LocalEnvironment:
    def _spawn_cwd(self):
        return "."

    def _run_bash(self, args, run_env, stdin_data=None):
        proc = subprocess.Popen(
            args, text=True, env=run_env, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            # detached-spawn: ok — owned via own_process_groups right below
            start_new_session=True, cwd=self._spawn_cwd(),
            **({"creationflags": windows_hide_flags()} if _IS_WINDOWS else {}))
'''
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            stage = Path(temp)
            target = stage / "app/tools/environments/local.py"
            target.parent.mkdir(parents=True)
            target.write_text(source, encoding="utf-8")
            patch_agent_launcher(stage)
            patched = target.read_text(encoding="utf-8")
            self.assertIn("pass_fds=_toolchain_alias_pass_fds", patched)
            self.assertIn("HERMES_ANDROID_TOOLCHAIN_ALIAS_FD", patched)

    def test_direct_agent_launcher_reads_alias_fd_from_run_env(self):
        source = '''import os
import subprocess
_IS_WINDOWS = False

class LocalEnvironment:
    def _spawn_cwd(self):
        return "."

    def _run_bash(self, args, run_env, stdin_data=None):
        proc = subprocess.Popen(
            args, text=True, env=run_env, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            # detached-spawn: ok — owned via own_process_groups right below
            start_new_session=True, cwd=self._spawn_cwd(),
            **({"creationflags": windows_hide_flags()} if _IS_WINDOWS else {}))
'''
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            stage = Path(temp)
            (stage / "files/tools").mkdir(parents=True)
            target = stage / "app/tools/environments/local.py"
            target.parent.mkdir(parents=True)
            target.write_text(source, encoding="utf-8")
            patch_agent_launcher(stage)
            patched = target.read_text(encoding="utf-8")
            namespace = {}
            expected = type("Stat", (), {"st_dev": 11, "st_ino": 22})()
            with patch.dict(os.environ, {}, clear=True), patch("os.fstat", return_value=expected) as fstat, patch(
                "os.stat", return_value=expected
            ) as stat_call, patch("os.set_inheritable"), patch("subprocess.Popen") as popen:
                exec(compile(patched, str(target), "exec"), namespace)
                namespace["LocalEnvironment"]()._run_bash(
                    ["sh"], {
                        "HERMES_ANDROID_TOOLCHAIN_ALIAS_FD": "3",
                        "HERMES_ANDROID_TOOLCHAIN_ROOT": str(stage / "files/tools"),
                    }
                )
                self.assertEqual(popen.call_args.kwargs["pass_fds"], (3,))
                self.assertTrue(fstat.called)
                self.assertTrue(stat_call.called)
                popen.reset_mock()
                fstat.return_value = type("Stat", (), {"st_dev": 33, "st_ino": 44})()
                namespace["LocalEnvironment"]()._run_bash(
                    ["sh"], {
                        "HERMES_ANDROID_TOOLCHAIN_ALIAS_FD": "3",
                        "HERMES_ANDROID_TOOLCHAIN_ROOT": str(stage / "files/tools"),
                    }
                )
                self.assertEqual(popen.call_args.kwargs["pass_fds"], ())
                popen.reset_mock()
                namespace["LocalEnvironment"]()._run_bash(["sh"], {})
                self.assertEqual(popen.call_args.kwargs["pass_fds"], ())

    def test_package_relocation_rewrites_runtime_paths(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        self.assertIn("_relocate_shebang", manager)
        self.assertIn("_relocate_symlink", manager)
        self.assertIn('target_text.replace("\\\\", "/")', manager)
        self.assertIn('re.match(r"^[A-Za-z]:", normalized_target)', manager)
        self.assertIn('normalized_target.startswith("//")', manager)
        self.assertIn("_relocate_elf_runpath", manager)
        self.assertIn("_OPENSSL_BINARY_RUNTIME_LABELS", manager)
        self.assertIn("_BINARY_PACKAGE_RUNTIME_SUFFIXES", manager)
        self.assertIn("_BINARY_RESOURCE_ALIAS_PREFIX", manager)
        self.assertIn("b\"/proc/self/fd/3/.t/\"", manager)
        self.assertNotIn("/proc/self/cwd/../.t/", manager)
        self.assertIn("_sync_resource_aliases", manager)
        self.assertIn("_publish_resource_alias", manager)
        self.assertIn("os.replace(temporary, alias)", manager)
        self.assertIn("resource alias publish rollback failed", manager)
        self.assertIn("_reconcile_resource_aliases", manager)
        self.assertIn("_resource_alias_generation", manager)
        self.assertIn("resource_aliases", manager)
        self.assertIn("_resource_alias_assignments", manager)
        self.assertIn("_validated_resource_alias_entry", manager)
        self.assertIn("_resource_alias_reserved_entries", manager)
        self.assertIn("_cleanup_orphaned_resource_aliases", manager)
        self.assertIn("generation resource alias target changed", manager)
        self.assertIn("_snapshot_verified_artifact", manager)
        self.assertIn("verified_bytes=verified_bytes", manager)
        self.assertIn("tempfile.TemporaryFile", manager)
        self.assertIn("private artifact transaction file changed", manager)
        self.assertIn("_open_no_follow", manager)
        self.assertIn("_unlink_if_same_file", manager)
        self.assertIn("_locked_url_path", manager)
        self.assertIn("_state_locked", manager)
        self.assertIn('selected.get("version")', manager)
        self.assertIn('selected.get("entrypoint_sha256")', manager)
        for label in ("MODULESDIR", "ENGINESDIR", "OPENSSLDIR"):
            self.assertIn(label, manager)
        self.assertIn("TERMUX_PREFIX", manager)

    def test_artifact_fetcher_uses_canonical_catalog_url_validation_before_network(self):
        self.assertIn("from android_toolchain import (", self.fetch_artifacts)
        self.assertIn("_open_no_follow", self.fetch_artifacts)
        self.assertIn("_is_reparse_or_symlink", self.fetch_artifacts)
        self.assertIn("st_nlink", self.fetch_artifacts)
        self.assertIn("destination.lstat()", self.fetch_artifacts)
        self.assertIn("Catalog.from_dict(catalog)", self.fetch_artifacts)
        self.assertLess(
            self.fetch_artifacts.index("Catalog.from_dict(catalog)"),
            self.fetch_artifacts.index("for name in ordered:"),
        )
        self.assertNotIn('urllib.request.urlopen(request, timeout=300)', self.fetch_artifacts.split("def main", 1)[1].split("if __name__", 1)[0])

    def test_resource_alias_anchor_is_opened_before_runtime_children(self):
        self.assertIn('"HERMES_ANDROID_TOOLCHAIN_ALIAS_FD" to "3"', self.runtime_env)
        self.assertIn(r'exec 3< \"$anchor\"', self.runtime_env)
        self.assertIn('"HERMES_ANDROID_TOOLCHAIN_ALIAS_FD": "3"', self.smoke_env)
        self.assertIn("shlex.quote(args.files)", self.smoke_env)
        self.assertNotIn('HERMES_ANDROID_TOOLCHAIN_ROOT/..', self.smoke_env)
        self.assertIn("pass_fds", self.terminal_stage)

    def test_native_inventory_validates_authoritative_selection(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        self.assertIn("selectionStatus", manager)
        self.assertIn(".hermes-package.json", manager)
        self.assertIn("artifact_sha256", manager)
        self.assertIn("entrypoint_sha256", manager)
        self.assertIn("entrypoints", manager)
        self.assertIn("MessageDigest", manager)
        self.assertIn("FileInputStream", manager)
        self.assertIn("Os.lstat", manager)
        self.assertIn("Os.fstat", manager)
        self.assertIn("st_nlink", manager)
        self.assertIn("st_dev", manager)
        self.assertIn("st_ino", manager)
        self.assertIn('SelectionStatus("outdated"', manager)
        self.assertIn("activeTreeValid", manager)
        self.assertIn("hostCompatible(context, catalog, record)", manager)
        self.assertIn('SelectionStatus("unsupported"', manager)
        self.assertIn('optJSONObject("exports")', manager)
        self.assertIn('status.state != "active"', manager)
        self.assertIn("readState", manager)
        self.assertIn("validState", manager)
        self.assertIn("emptyState", manager)
        self.assertIn("stateFilePresent", manager)
        self.assertIn("authoritativeState", manager)
        self.assertIn("hasDurableStoreData", manager)
        for marker in ("facts.json", ".staging", "active.json", "previous.json"):
            self.assertIn(marker, manager)
        self.assertIn("val directoryAllowed", manager)
        self.assertIn('state.opt("catalog_id")', manager)
        self.assertIn('catalog.opt("catalog_id")', manager)
        self.assertIn("validSelectionMap(state.optJSONObject(\"active\"))", manager)
        self.assertIn("validSelectionMap(state.optJSONObject(\"previous\"))", manager)
        self.assertIn("activeTreeValid(context, catalog, records, name, active", manager)
        self.assertIn("canonicalPath", manager)
        self.assertIn("File.separator", manager)
        self.assertIn("val toolchainRoot = root(context).canonicalFile", manager)
        self.assertIn("isWithin(toolchainRoot, entry)", manager)
        self.assertIn("isWithin(toolchainRoot, file)", manager)
        self.assertIn("isWithin(entry, file)", manager)
        self.assertIn("durableResourceAliases", manager)
        self.assertIn("retainedResourceEntries", manager)
        self.assertIn("collectRetainedEntries", manager)
        self.assertIn("validateDurableResourceEntry", manager)
        self.assertIn('state.optJSONObject("resource_aliases")', manager)
        self.assertIn("desiredGeneration", manager)
        self.assertIn('val entriesPath = File(toolchainRoot, "entries")', manager)
        self.assertIn("val entriesMetadata = lstatOrNull(entriesPath)", manager)
        self.assertIn("entriesPath.absoluteFile != entriesRoot", manager)
        self.assertIn("isWithin(toolchainRoot, entriesRoot)", manager)
        self.assertIn("if (entriesMetadata == null)", manager)
        self.assertIn("retainedResourceEntries(state).isNotEmpty()", manager)
        self.assertIn("val aliasChildren = if (aliasMetadata == null) emptyArray() else", manager)
        self.assertIn("val aliasMetadata = lstatOrNull(aliasRoot)", manager)
        self.assertIn("return", manager[manager.index("if (entriesMetadata == null)"):manager.index("if (entriesMetadata == null)") + 500])
        self.assertNotIn("toPath()", manager)
        self.assertNotIn('readObject(File(root(context), "active.json"))', manager)
        self.assertNotIn('readObject(File(root(context), "previous.json"))', manager)

        valid_state_start = manager.index("    private fun validState")
        valid_state_end = manager.index("    private fun joinJson", valid_state_start)
        valid_state = manager[valid_state_start:valid_state_end]
        self.assertNotIn("selectionStatus", valid_state)
        self.assertNotIn("activeTreeValid", valid_state)

    def test_native_selection_containment_rejects_symlinked_package_slot(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        selection_start = manager.index("    private fun selectionStatus")
        selection_end = manager.index("    private fun sameJsonArray", selection_start)
        selection = manager[selection_start:selection_end]
        self.assertIn("val toolchainRoot = root(context).canonicalFile", selection)
        self.assertIn("!isWithin(toolchainRoot, entry)", selection)
        self.assertIn("!isWithin(packageRoot, entry)", selection)
        self.assertIn("!isWithin(toolchainRoot, file)", selection)
        self.assertIn("!isWithin(entry, file)", selection)

    def test_native_toolchain_reconciliation_uses_python_transaction_lock(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        python = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        self.assertIn("Os.open", manager)
        self.assertIn("FileLock", manager)
        self.assertIn("tryLock(0L, 1L, false)", manager)
        self.assertIn('File(toolchainRoot, ".transaction.lock")', manager)
        self.assertIn("withTransactionLock", manager)
        self.assertIn("private val transactionMutex = Any()", manager)
        self.assertIn("return synchronized(transactionMutex)", manager)
        self.assertIn("Os.lstat(lockPath.absolutePath)", manager)
        self.assertIn("Os.fstat(output.fd)", manager)
        self.assertIn("regularSingleLink(after)", manager)
        self.assertIn("sameIdentity(after, opened)", manager)
        self.assertIn("writeNewStableFile", manager)
        self.assertIn("0x180", manager)
        self.assertNotIn("0o", manager)
        self.assertIn("OsConstants.O_NOFOLLOW", manager)
        self.assertIn("OsConstants.O_EXCL", manager)
        self.assertIn("output.fd.sync()", manager)
        self.assertIn("val beforeWrite = Os.fstat(openedDescriptor)", manager)
        self.assertIn("stable file changed before writing", manager)
        lock_scope_start = manager.index("return synchronized(transactionMutex)")
        lock_open = manager.index("val descriptor = try", lock_scope_start)
        overlap = manager.index("OverlappingFileLockException", lock_open)
        release = manager.index("lock.release()", overlap)
        self.assertLess(lock_scope_start, lock_open)
        self.assertLess(overlap, release)
        self.assertIn("channel.use", manager[lock_open:release])
        self.assertIn("if (lock == null)", manager[overlap:release])
        self.assertIn("OsConstants.O_EXCL", manager[lock_open:overlap])
        self.assertIn("return@synchronized fallback", manager[lock_open:overlap])
        self.assertIn("st_nlink == 1L", manager)
        self.assertIn("before != null && !sameIdentity(before, opened)", manager)
        self.assertIn("lockf", python)
        self.assertNotIn("fcntl.flock", python)
        for marker in (
            "fun ensureCatalog(context: Context)",
            "fun inventoryJson(context: Context)",
            "fun environmentSnapshot(context: Context)",
        ):
            start = manager.index(marker)
            end = manager.find("\n    fun ", start + len(marker))
            block = manager[start:] if end < 0 else manager[start:end]
            self.assertIn("withTransactionLock", block)
        inventory_start = manager.index("fun inventoryJson(context: Context)")
        inventory_end = manager.index("    data class EnvironmentSnapshot", inventory_start)
        self.assertIn("reconcileResourceAliases(context, catalog, state)", manager[inventory_start:inventory_end])

    def test_native_resource_validation_covers_python_declared_package_subtrees(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        start = manager.index("private val resourceSuffixes")
        end = manager.index("\n\n    private fun regularSingleLink", start)
        resource_contract = manager[start:end]
        for suffix in ("lib/gawk", "share/awk", "share/locale"):
            self.assertIn(f'"{suffix}"', resource_contract)
        self.assertIn("validateResourceSubtrees(relative[0], target)", manager)
        self.assertIn("readResourceAliases", manager)

    def test_python_commits_history_and_preserves_consumer_leases(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        self.assertIn('"history"', manager)
        self.assertIn('"leases"', manager)
        self.assertIn("_state_entry_references", manager)
        self.assertIn("before", manager[manager.index("def _commit"):manager.index("    def _stage_package", manager.index("def _commit"))])

    def test_python_lock_open_rejects_reparse_and_hard_link_targets(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        start = manager.index("def _open_no_follow")
        end = manager.index("\ndef _writable_probe", start)
        opening = manager[start:end]
        self.assertIn("_is_reparse_or_symlink", opening)
        self.assertIn("st_nlink", opening)
        self.assertIn("st_dev", opening)
        self.assertIn("st_ino", opening)

    def test_python_recovery_and_alias_writes_use_reparse_containment(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        read_json_start = manager.index("def _read_json")
        read_json_end = manager.index("def _sha256", read_json_start)
        read_json = manager[read_json_start:read_json_end]
        self.assertIn("_open_no_follow", read_json)
        self.assertIn("st_nlink", read_json)
        self.assertIn("before.st_dev, before.st_ino", read_json)
        staging_start = manager.index("    def _cleanup_staging_transactions")
        staging_end = manager.index("    def _cleanup_orphaned_entries", staging_start)
        self.assertIn("_is_reparse_or_symlink", manager[staging_start:staging_end])
        entries_start = staging_end
        entries_end = manager.index("    def _reconcile_storage", entries_start)
        self.assertIn("_is_reparse_or_symlink", manager[entries_start:entries_end])
        alias_start = manager.index("    def _resource_alias_target_parts")
        alias_end = manager.index("    def _resource_alias_generation", alias_start)
        self.assertIn("_resource_alias_root", manager[alias_start:alias_end])
        sync_start = manager.index("    def _sync_resource_aliases")
        sync_end = manager.index("    def _facts", sync_start)
        self.assertIn("_resource_alias_root", manager[sync_start:sync_end])

    def test_native_root_is_canonically_contained_by_files_dir(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        root_start = manager.index("    fun root(context: Context)")
        root_end = manager.index("\n\n    /** Copy", root_start)
        root = manager[root_start:root_end]
        self.assertIn("context.filesDir", root)
        self.assertIn("canonicalFile", root)
        self.assertIn("isWithin", root)
        self.assertIn("canonicalRoot", root)
        self.assertIn("canonicalRoot == canonicalFilesDir", root)
        self.assertIn("throw", root)

    def test_native_catalog_copy_rejects_links_and_binds_stable_file_identity(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        catalog_start = manager.index("    fun ensureCatalog(context: Context)")
        catalog_end = manager.index("\n\n    fun inventoryJson", catalog_start)
        catalog = manager[catalog_start:catalog_end]
        self.assertIn("canonicalFile", catalog)
        self.assertIn("isWithin", catalog)
        self.assertIn("Os.lstat", manager)
        self.assertIn("Os.fstat", manager)
        self.assertIn("OsConstants.S_ISREG", manager)
        self.assertIn("st_nlink", manager)
        self.assertIn("st_dev", manager)
        self.assertIn("st_ino", manager)

    def test_native_selection_rejects_lexical_aliases_before_generation_checks(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        selection_start = manager.index("    private fun selectionStatus")
        selection_end = manager.index("    private fun sameJsonArray", selection_start)
        selection = manager[selection_start:selection_end]
        self.assertIn("canonicalEntry", selection)
        self.assertIn("canonicalPackageRoot", selection)
        self.assertIn("canonicalExpected", selection)
        self.assertIn("parts.size != 3", selection)
        self.assertIn('parts[0] != "entries"', selection)
        self.assertIn("parts[1] != name", selection)
        self.assertIn("selectionPathIsExact", selection)
        self.assertIn("entry.absoluteFile", selection)
        self.assertIn("expectedEntry.absoluteFile", selection)
        self.assertIn("canonicalEntry != canonicalExpected", selection)
        self.assertIn("packageRoot.absoluteFile", selection)
        self.assertIn("isWithin(packageRoot", selection)
        self.assertIn("isWithin(toolchainRoot", selection)

    def test_python_selection_rejects_package_root_nested_and_generation_aliases(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        start = manager.index("    def _selection_entry_identity")
        end = manager.index("    def _selection_status", start)
        selection = manager[start:end]
        self.assertIn("len(parts) != 3", selection)
        self.assertIn('parts[0] != "entries"', selection)
        self.assertIn("parts[1] != name", selection)
        self.assertIn("_valid_storage_generation", selection)
        self.assertIn("entry != expected_entry", selection)
        self.assertIn("canonical_entry != expected_canonical", selection)
        resource_start = manager.index("    def _resource_alias_targets")
        resource_end = manager.index("    def _resource_generation_alias_targets", resource_start)
        self.assertIn("_selection_entry_identity", manager[resource_start:resource_end])

    def test_python_resource_aliases_validate_subpaths_and_full_selection_status(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        resource_start = manager.index("    def _resource_alias_targets")
        resource_end = manager.index("    def _resource_generation_alias_targets", resource_start)
        resource_targets = manager[resource_start:resource_end]
        self.assertIn("_selection_status", resource_targets)
        self.assertIn("_validate_resource_subpaths", resource_targets)
        self.assertLess(resource_targets.index("_selection_status"), resource_targets.index("_selection_entry_identity"))
        self.assertLess(resource_targets.index("_validate_resource_subpaths"), resource_targets.index("desired[name]"))
        validation_start = manager.index("    def _validate_resource_subpaths")
        validation_end = manager.index("    def _resource_alias_target_parts", validation_start)
        validation = manager[validation_start:validation_end]
        self.assertIn("_reject_symlink_components", validation)
        self.assertIn("_reject_reparse_descendants", validation)
        self.assertIn("resolve(strict=False)", validation)
        self.assertIn("is_relative_to", validation)

        selection_start = manager.index("    def _selection_status")
        selection_end = manager.index("    def _active_tree_valid", selection_start)
        selection = manager[selection_start:selection_end]
        self.assertIn("entrypoint_sha256", selection)
        self.assertIn("_sha256_no_follow", selection)
        self.assertIn("st_nlink", selection)

    def test_native_host_validation_enforces_package_min_sdk(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        host_start = manager.index("    private fun hostCompatible")
        host_end = manager.index("    private fun hostJson", host_start)
        host = manager[host_start:host_end]
        self.assertIn('val targetMinSdk = target.optInt("min_sdk", Int.MAX_VALUE)', host)
        self.assertIn('val packageMinSdk = record.optInt("min_sdk", Int.MAX_VALUE)', host)
        self.assertIn("Build.VERSION.SDK_INT >= maxOf(targetMinSdk, packageMinSdk)", host)

    def test_native_environment_exports_reject_symlinked_bin_or_library_paths(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        exports_start = manager.index("    private fun pathEntriesFromState")
        exports_end = manager.index("    fun toolchainScript", exports_start)
        exports = manager[exports_start:exports_end]
        self.assertIn("root(context).canonicalFile", exports)
        self.assertIn("val selectedEntry = try", exports)
        self.assertIn("val packageRoot = try", exports)
        self.assertIn("isWithin(packageRoot, selectedEntry)", exports)
        self.assertIn("val exported = canonicalExportPath(toolchainRoot, selectedEntry, relative)", exports)
        helper_start = manager.index("    private fun canonicalExportPath")
        helper_end = manager.index("    /** Canonical File paths", helper_start)
        helper = manager[helper_start:helper_end]
        self.assertIn("File(selectedEntry, relative).canonicalFile", helper)
        self.assertIn("!isWithin(toolchainRoot, exported)", helper)
        self.assertIn("!isWithin(selectedEntry, exported)", helper)

    def test_native_inventory_classifies_bad_rows_without_poisoning_healthy_environment(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        inventory_start = manager.index("    fun inventoryJson(context: Context)")
        inventory_end = manager.index("    data class EnvironmentSnapshot", inventory_start)
        inventory = manager[inventory_start:inventory_end]
        self.assertIn("selectionStatus", inventory)
        self.assertIn('selectedStatus.state != "active"', inventory)
        self.assertIn('put("state", stateName)', inventory)
        self.assertIn('"blocked"', inventory)

        snapshot_start = manager.index("    fun environmentSnapshot(context: Context)")
        snapshot_end = manager.index("    fun pathEntries(", snapshot_start)
        snapshot = manager[snapshot_start:snapshot_end]
        self.assertIn("validState(state, catalog)", snapshot)
        self.assertIn('pathEntriesFromState(context, catalog, state, "path")', snapshot)
        self.assertIn('pathEntriesFromState(context, catalog, state, "ld_library_path")', snapshot)
        exports_start = manager.index("    private fun pathEntriesFromState")
        exports_end = manager.index("    fun toolchainScript", exports_start)
        exports = manager[exports_start:exports_end]
        self.assertIn("activeTreeValid(context, catalog, records, name, active, HashSet())", exports)
        self.assertNotIn("previous", exports)

    def test_native_entrypoint_integrity_comes_from_committed_selection(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        selection_start = manager.index("    private fun selectionStatus")
        selection_end = manager.index("    private fun sameJsonArray", selection_start)
        selection = manager[selection_start:selection_end]
        self.assertIn('selected.optJSONObject("entrypoint_sha256")', selection)
        self.assertIn("expectedEntrypointHash", selection)
        self.assertIn("actualEntrypointHash", selection)
        self.assertNotIn('manifest.optJSONObject("entrypoint_sha256")', selection)
        self.assertIn("validState(state, catalog)", manager)
        self.assertIn("private fun validSelectionMap", manager)
        self.assertIn("entrypoint_sha256", manager)

    def test_runtime_fd3_anchor_is_identity_checked_before_launch(self):
        runtime_env = (KOTLIN / "RuntimeEnv.kt").read_text(encoding="utf-8")
        self.assertIn("android.system.Os", runtime_env)
        self.assertIn("Os.stat", runtime_env)
        self.assertIn("os.fstat(3)", runtime_env)
        self.assertIn("st_dev", runtime_env)
        self.assertIn("st_ino", runtime_env)
        self.assertIn("canonicalFile", runtime_env)
        self.assertIn("exit 126", runtime_env)
        self.assertIn("fun command(context: Context", runtime_env)

    def test_native_startup_reconciles_resource_aliases_before_exports(self):
        manager = (KOTLIN / "ToolchainManager.kt").read_text(encoding="utf-8")
        self.assertIn("reconcileResourceAliases", manager)
        self.assertIn("Os.lstat", manager)
        self.assertIn("Os.symlink", manager)
        self.assertIn("Os.rename", manager)
        alias_replace_start = manager.index("private fun replaceResourceAlias")
        alias_replace_end = manager.index("    private fun collectRetainedEntries", alias_replace_start)
        alias_replace = manager[alias_replace_start:alias_replace_end]
        self.assertIn("var published = false", alias_replace)
        self.assertIn("previousTarget", alias_replace)
        self.assertIn("resource alias rollback failed", alias_replace)
        self.assertNotIn("Os.unlink(alias.absolutePath)\n        }\n        val aliasParent", alias_replace)
        inventory_start = manager.index("    fun inventoryJson(context: Context)")
        inventory_end = manager.index("    data class EnvironmentSnapshot", inventory_start)
        inventory = manager[inventory_start:inventory_end]
        self.assertIn("reconcileResourceAliases(context, catalog, state)", inventory)
        snapshot_start = manager.index("    fun environmentSnapshot(context: Context)")
        snapshot_end = manager.index("    fun pathEntries(", snapshot_start)
        snapshot = manager[snapshot_start:snapshot_end]
        self.assertIn("reconcileResourceAliases(context, catalog, state)", snapshot)
        self.assertLess(
            snapshot.index("reconcileResourceAliases(context, catalog, state)"),
            snapshot.index('pathEntriesFromState(context, catalog, state, "path")'),
        )

    def test_python_extraction_and_relocation_validate_reparse_parents(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        parent_start = manager.index("    def _ensure_parent")
        parent_end = manager.index("    def _extract_tar", parent_start)
        parent = manager[parent_start:parent_end]
        self.assertIn("_ensure_directory_no_follow", parent)
        self.assertIn("_open_no_follow", parent)
        relocate_start = manager.index("    def _relocate_entry")
        relocate_end = manager.index("    def _validate_entry", relocate_start)
        relocation = manager[relocate_start:relocate_end]
        self.assertIn("lstat", relocation)
        self.assertIn("_is_reparse_or_symlink", relocation)
        self.assertIn("dirnames.remove(name)", relocation)

    def test_python_state_reads_never_bypass_empty_store_transaction_lock(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        state_start = manager.index("    def _state(self")
        state_end = manager.index("    def _active_bytes", state_start)
        state = manager[state_start:state_end]
        self.assertIn("_acquire_transaction", state)
        self.assertIn("_release_transaction", state)
        self.assertNotIn("not self.root.exists()", state)

    def test_relocator_stages_toolchain_script_catalog_and_manifest_paths(self):
        self.assertIn("toolchain_catalog", self.relocator)
        self.assertIn("toolchain_script", self.relocator)
        self.assertIn("android_toolchain.py", self.relocator)

    def test_python_environment_and_rollback_bind_host_and_facts(self):
        manager = (ROOT / "scripts/android_toolchain.py").read_text(encoding="utf-8")
        self.assertIn("_host_tree_valid", manager)
        self.assertIn("_validated_facts", manager)
        self.assertIn("_canonical_export_path", manager)
        self.assertIn("is_relative_to(selected_entry)", manager)
        self.assertIn('"catalog_id": self.catalog.catalog_id', manager)
        self.assertIn("def rollback(self, host: HostFacts)", manager)
        self.assertIn("def _facts_tree_valid", manager)
        self.assertIn("self._host_tree_valid(name, active, host)", manager)
        self.assertIn("self._host_tree_valid(name, previous, host)", manager)

    def test_container_smoke_exercises_locked_dependency_closure(self):
        self.assertIn("install-closure", self.smoke)
        self.assertIn("TOOLCHAIN_INSTALL_OK", self.smoke)
        for tool in ("ripgrep", "ffmpeg", "python", "nodejs", "npm", "uv"):
            self.assertIn(tool, self.smoke)
        self.assertIn("installed-bash", self.smoke)
        self.assertIn("TOOLCHAIN_ACTIVE_OK", self.smoke)
        self.assertIn("check_tool_path", self.smoke)
        self.assertIn("termux-tools", self.smoke)
        self.assertIn("termux-info", self.smoke)
        self.assertIn("path-termux-tools", self.smoke)
        for probe in ("path-git", "path-curl", "path-wget", "path-tar", "path-unzip", "path-coreutils", "path-findutils"):
            self.assertIn(probe, self.smoke)
        self.assertIn("for mode in ld-path terminal-env", self.smoke)
        self.assertNotIn("runpath-only", self.smoke)
        self.assertIn("env --shell", self.smoke)
        self.assertIn("toolchain-live-update.json", self.smoke)
        self.assertIn("TOOLCHAIN_LIVE_UPDATE_OK", self.smoke)
        self.assertIn('"$PORT" "$R" "$HERMES_ANDROID_TOOLCHAIN_ROOT"', self.smoke)

    def test_smoke_environment_refreshes_from_installed_toolchain_state(self):
        self.assertIn("refresh_toolchain_env", self.smoke_env)
        self.assertIn("env --shell", self.smoke_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_PATH", self.smoke_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_LD_LIBRARY_PATH", self.smoke_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_BASE_PATH", self.smoke_env)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_BASE_LD_LIBRARY_PATH", self.smoke_env)

    def test_smoke_webui_uses_real_terminal_api_for_tool_resolution(self):
        self.assertIn("/api/terminal/output", self.smoke_webui)
        self.assertIn("terminal/input", self.smoke_webui)
        self.assertIn("command -v", self.smoke_webui)
        self.assertIn("selected['entry']", self.smoke_webui)
        self.assertIn("tool_root", self.smoke_webui)
        self.assertIn("inventory_path", self.smoke_webui)
        self.assertIn("HERMES_VERSION_0", self.smoke_webui)
        self.assertNotIn("HERMES_VERSION_1", self.smoke_webui)
        self.assertIn("^[ \\t]*HERMES_VERSION_0[ \\t]*$", self.smoke_webui)
        self.assertIn("active_entries", self.smoke_webui)
        self.assertIn("hermes", self.smoke_webui)
        self.assertIn("expected_command_path", self.smoke_webui)
        self.assertIn("selected['entry'] + '/bin/' + terminal_commands[name]", self.smoke_webui)
        self.assertNotIn("path == expected_root", self.smoke_webui)
        for command in (
            "bash", "git", "curl", "wget", "tar", "unzip", "ls", "find",
            "python", "node", "npm", "rg", "ffmpeg", "uv", "termux-info", "hermes",
        ):
            self.assertIn(f"'{command}'", self.smoke_webui)

    def test_smoke_webui_terminal_marker_ignores_echoed_failure_text(self):
        pattern_text = re.search(
            r"assert re\.search\(r'([^']*HERMES_VERSION_0[^']*)'",
            self.smoke_webui,
        )
        self.assertIsNotNone(pattern_text)
        pattern = pattern_text.group(1).replace("\\\\", "\\") if pattern_text is not None else ""
        output = (
            "sh -c '... HERMES_VERSION_1 ...'\n"
            "HERMES_VERSION_0\n"
            "ANDROID_TERM_0\n"
        )
        self.assertIsNotNone(re.search(pattern, output, re.MULTILINE))
        self.assertNotIn("HERMES_VERSION_1", self.smoke_webui)

    def test_workflow_preserves_job_ledger_and_adds_toolchain_contracts(self):
        self.assertIn("scripts/test_job_ledger_contract.py", self.workflow)
        self.assertIn("scripts/test_job_ledger_source.py", self.workflow)
        self.assertIn("scripts/test_android_toolchain.py", self.workflow)
        self.assertIn("scripts/test_termux_catalog.py", self.workflow)
        self.assertIn("Android process and selection policy regressions", self.workflow)
        self.assertIn("ProcSweepPolicyTest.java", self.workflow)
        self.assertIn("ToolchainSelectionPolicyTest.java", self.workflow)

    def test_workflow_requires_real_locked_toolchain_artifacts(self):
        self.assertIn("scripts/fetch_toolchain_artifacts.py", self.workflow)
        self.assertIn("HERMES_ANDROID_TOOLCHAIN_ARTIFACT_DIR", self.workflow)
        self.assertIn("gawk ncurses openssl", self.workflow)
        self.assertIn("Download exact locked Termux toolchain closure", self.workflow)


if __name__ == "__main__":
    unittest.main()
