"""Source contracts for #80. Behavioral fixtures live in NativeSessionActionsTest.kt."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid"


def source(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    return " ".join(re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S).split())


class SessionActionsTests(unittest.TestCase):
    def test_header_input_reaches_the_product_controls_without_changing_default_callers(self):
        activity = source("MainActivity.kt")
        host_call = activity.split("HermesConnectedChatHost(", 1)[1].split(")", 1)[0]
        self.assertIn("connectionHost = connection", host_call)
        self.assertIn("onOpenConsole = ::showConsoleRoute", host_call)
        self.assertIn("onOpenSessions = ::showSessionsRoute", host_call)
        host = source("ui/chat/HermesChatHost.kt").split("fun HermesChatHost(", 1)[1]
        shell = source("ui/chat/HermesChatShell.kt").split("fun HermesChatShell(", 1)[1]
        for caller, callee, preceding, forwarded in (
            (host, "HermesChatShell(", "attachmentHost = attachmentHost,", "sessionActions = sessionActions, onOpenSessions = onOpenSessions, )"),
            (shell, "ChatHeader(", "onOpenConsole = onOpenConsole,", "sessionActions = sessionActions, onOpenSessions = onOpenSessions, )"),
        ):
            signature, call = caller.split(callee, 1)
            self.assertIn("sessionActions: HermesSessionActions? = null", signature)
            self.assertIn("onOpenSessions: () -> Unit = {}", signature)
            # The host's model-controls lambda contains its own nested call.
            self.assertIn(f"{forwarded}", call.split("modelControls?.invoke", 1)[0])
            self.assertIn(preceding, call.split("modelControls?.invoke", 1)[0])
        host_call = activity.split("HermesConnectedChatHost(", 1)[1].split(")", 1)[0]
        self.assertIn("connectionHost = connection", host_call)
        self.assertIn("onOpenConsole = ::showConsoleRoute", host_call)
        self.assertIn("onOpenSessions = ::showSessionsRoute", host_call)
        header = shell.split("private fun ChatHeader(", 1)[1].split("private fun StatusBanner", 1)[0]
        self.assertIn("if (sessionActions != null) SessionEntry(sessionActions, surface, onOpenSessions)", header)
        self.assertIn("internal fun ActionButton(", shell)

    def test_connection_label_hidden_for_idle_connected_session(self):
        shell = source("ui/chat/HermesChatShell.kt")
        header = shell.split("private fun ChatHeader(", 1)[1].split("private fun StatusBanner", 1)[0]
        self.assertIn("connectionStatus: ConnectionStatus", header)
        # Abnormal connection wording lives only in StatusBanner; the header keeps a
        # compact inline marker and must not render a second status row.
        self.assertNotIn("if (connectionStatus != ConnectionStatus.CONNECTED)", header)
        self.assertIn("contentDescription = connectedDescription", header)
        self.assertIn("connectionStatus = state.connection.status", shell)
        entry = source("ui/chat/HermesSessionActions.kt")
        self.assertIn('ActionButton( label = stringResource(R.string.sessions_button)', entry)
        self.assertIn("itemsIndexed(input.catalog.rows", entry)
        for intent in ("New", "RetryList", "RetryHistory", "Select(row.id)"):
            self.assertEqual(entry.count(f"input.dispatch(Intent.{intent})"), 1)
        self.assertNotRegex(entry, r"NativeSession|HermesRuntime|rememberSaveable|LaunchedEffect|HttpURLConnection")

    def test_cached_rows_are_disabled_and_rejected_until_ready(self):
        actions = source("NativeSessionActions.kt")
        select = actions.split("is Intent.Select ->", 1)[1].split("owner.select(intent.id)", 1)[0]
        self.assertIn("read.listing != ReadPhase.Ready", select)
        entry = source("ui/chat/HermesSessionActions.kt")
        self.assertIn("!stopped && !busy && listing == Phase.Ready", entry)
        self.assertIn('"row-$index", input.canSelect, surface)', entry)

    def test_new_requires_explicit_fresh_reconciliation_after_uncertainty(self):
        actions = source("NativeSessionActions.kt")
        entry = source("ui/chat/HermesSessionActions.kt")
        self.assertIn('"new", input.canCreate, surface)', entry)
        self.assertIn("val allowNew = enabled && canCreate(read)", actions)
        self.assertIn("canCreate = allowNew,", actions)
        self.assertIn("ticket == operation && shown === catalog", actions)
        self.assertIn("Intent.New -> if (canCreate(read))", actions)
        self.assertIn("creation != Creation.Uncertain || reconciledOperation == operation", actions)
        retry = actions.split("Intent.RetryList ->", 1)[1].split("Intent.RetryHistory ->", 1)[0]
        self.assertIn("reconciling = if (creation == Creation.Uncertain) operation else null", retry)
        read = actions.split("private fun onRead(", 1)[1].split("fun dispatch(", 1)[0]
        self.assertIn("fresh && reconciling == operation", read)
        self.assertIn("read.listing == ReadPhase.Ready || read.listing == ReadPhase.Empty", read)
        self.assertIn("reconciledOperation = operation", read)

    def test_retiring_selection_does_not_release_a_dispatched_write(self):
        actions = source("NativeSessionActions.kt")
        retire = actions.split("private fun retireChoice()", 1)[1].split("private fun owns", 1)[0]
        self.assertIn("pendingCreate?.maySelect = false", retire)
        self.assertIn("pendingCreate == null && creation != Creation.Uncertain", retire)
        self.assertIn("!stopped() && pendingCreate?.ticket == ticket", actions)
        worker = actions.split("worker.execute {", 1)[1].split("override fun close", 1)[0]
        before, after = worker.split("create(ticket)")
        for side in (before, after):
            self.assertIn("!write.maySelect || busy() || original != repository.state.sessionFence", side)
        self.assertIn("if (!owns(ticket)) return@execute pendingCreate = null when", after)

    def test_send_cannot_release_create_or_start_early_reconciliation(self):
        actions = source("NativeSessionActions.kt")
        changed = actions.split("fun repositoryChanged()", 1)[1].split("private fun onRead", 1)[0]
        self.assertNotIn("creation = Creation.Uncertain", changed)
        self.assertIn("write.maySelect = false", changed)
        self.assertIn("private fun canCreate(read: NativeSessionOwner.State) = pendingCreate == null", actions)
        self.assertIn("val allowRefresh = enabled && pendingCreate == null", actions)
        self.assertIn("Intent.RetryList -> if (pendingCreate == null", actions)

    def test_runtime_owns_creation_across_binding_replacement(self):
        actions = source("NativeSessionActions.kt")
        binding = actions.split("fun bind(", 1)[1]
        self.assertIn("writes = writesFor(admitted)", binding)
        self.assertIn("writes.listeners.remove(invalidate)", actions.split("override fun close", 1)[1])
        self.assertIn("writes.listeners.add(invalidate)", actions)
        self.assertIn("if (status !== expected) return false", actions)
        self.assertIn("if (!advance(operation + 1, Creation.Creating)) return@synchronized", actions)
        worker = actions.split("val result = try { create(ticket)", 1)[1].split("override fun close", 1)[0]
        retired = worker.split("if (!owns(ticket)) return@execute", 1)[0]
        self.assertIn("if (!advance(ticket, outcome)) return@execute", retired)
        self.assertIn("phase == Creation.Creating || phase == Creation.Uncertain", actions)
        self.assertIn("if (!writes.move(seen, next, invalidate)) return false", actions)
        self.assertIn("seen.phase != Creation.Creating", actions.split("private fun canCreate", 1)[1].split("val state:", 1)[0])
        self.assertIn("Intent.RetryList -> if (pendingCreate == null && seen.phase != Creation.Creating", actions)

    def test_only_explicit_refresh_can_release_inherited_uncertainty(self):
        actions = source("NativeSessionActions.kt")
        self.assertIn("val state: HermesSessionActions get() = synchronized(repository) { syncWrites()", actions)
        self.assertIn("if (expected != null && expected !== seen)", actions)
        read = actions.split("private fun onRead(", 1)[1].split("fun dispatch(", 1)[0]
        self.assertIn("syncWrites()", read)
        self.assertIn("if (advance(operation, Creation.Idle)) reconciledOperation = operation", read)
        self.assertEqual(actions.count("advance(operation, Creation.Idle)"), 1)

    def test_binding_uses_existing_owner_and_worker_only_creator(self):
        actions = source("NativeSessionActions.kt")
        binding = actions.split("fun bind(", 1)[1]
        self.assertIn("NativeSessionOwner.bind(repository)", binding)
        self.assertIn("NativeSessionCreator(admitted)", binding)
        self.assertIn("creator.create(it)", binding)
        self.assertIn("creator::isCurrent", binding)
        self.assertIn("owner.observe(::onRead)", actions)
        self.assertIn("owner.close()", actions)
        self.assertEqual(actions.count("startCreate("), 2)  # one intent and its declaration
        self.assertIn("startCreate(++operation,", actions.split("Intent.New ->", 1)[1].split("private fun", 1)[0])
        worker = actions.split("worker.execute {", 1)[1].split("companion object", 1)[0]
        before, after = worker.split("create(ticket)")
        for side in (before, after):
            self.assertIn("!owns(ticket)", side)
            self.assertIn("busy() || original != repository.state.sessionFence", side)
        self.assertIn("!isCurrent(result, ticket)", after)
        self.assertIn("result is Result.Uncertain -> Creation.Uncertain", after)
        self.assertIn("outcome == Creation.CreatedUnverified && result is Result.Created", after)
        self.assertIn("else -> creation = outcome", after)
        candidate = after.split("candidate = Candidate(", 1)[1].split("owner.refreshList()", 1)[0]
        self.assertIn("result.sessionId, original, true, priorSelection", candidate)
        self.assertIn("creatorTicket = ticket", candidate)
        self.assertIn("createdResult = result", candidate)
        self.assertIn("custodyRevision = write.custodyRevision", candidate)
        self.assertNotRegex(actions, r"replaceSession\(|HttpURLConnection|SendMessageIntent|SharedPreferences")

    def test_forgotten_prior_selection_is_not_an_empty_start(self):
        actions = source("NativeSessionActions.kt")
        new = actions.split("Intent.New ->", 1)[1].split("private fun retireChoice", 1)[0]
        self.assertIn("startCreate(++operation, repository.state.sessionFence, read.selected)", new)
        fresh = actions.split("val listed = catalog.rows.any", 1)[1].split("private fun admitCreated", 1)[0]
        self.assertIn("val original = pending.original", fresh)
        guarded, fallback = fresh.split("pending.created && !listed", 1)
        self.assertIn("pending.priorSelection == original && read.selected == original", guarded)
        self.assertIn("else { creation = Creation.CreatedUnverified }", guarded)
        self.assertNotRegex(guarded, r"owner\.select\(|Creation\.Idle|candidate = null")
        self.assertIn("if (listed) owner.select(pending.id)", fallback)

    def test_listed_creation_with_prior_selection_uses_conditional_history(self):
        actions = source("NativeSessionActions.kt")
        self.assertEqual(actions.count("owner.admitListedCandidate("), 1)
        read = actions.split("private fun onRead(", 1)[1].split("private fun admitCreated(", 1)[0]
        self.assertIn("listed && pending.created && original != null", read)
        self.assertIn("admitCreated(pending, original)", read)
        self.assertIn("read.listing is ReadPhase.Failed && pending.created", read)
        self.assertIn("shownCandidate !== candidate", actions)
        self.assertIn("shownCandidate?.history ?: history", actions)
        admission = actions.split("private fun admitCreated(", 1)[1].split("fun dispatch(", 1)[0]
        self.assertNotRegex(admission, r"owner\.(select|refreshHistory|refreshList)\(|startCreate\(")
        self.assertIn("candidate === attempt", admission)
        self.assertIn("writes.status === seen", admission)
        self.assertIn("!stopped() && !busy()", admission)
        self.assertIn("is CandidateResult.Adopted", admission)
        self.assertIn("is CandidateResult.ReadFailed", admission)
        self.assertIn("Creation.CreatedUnverified", admission)
        self.assertIn("if (!accepted", admission)
        retry = actions.split("Intent.RetryHistory ->", 1)[1].split("is Intent.Select ->", 1)[0]
        self.assertIn("Phase.Failed", retry)
        self.assertIn("admitCreated(pending, original)", retry)
        self.assertNotRegex(retry, r"startCreate\(|owner\.(select|refreshList)\(")

    def test_initial_candidate_listed_promotion_precedes_one_shot_fallback(self):
        actions = source("NativeSessionActions.kt")
        fresh = actions.split("val listed = catalog.rows.any", 1)[1].split(
            "private fun admitCreated(", 1
        )[0]
        listed_start = fresh.index("listed && pending.created && original != null")
        initial_start = fresh.index("pending.created && pending.initialAdmission")
        self.assertLess(listed_start, initial_start)
        listed = fresh[listed_start:fresh.index("pending.created && original == null")]
        self.assertIn("pending.priorSelection == original && read.selected == original", listed)
        self.assertIn("admitCreated(pending, original)", listed)
        self.assertNotIn("owner.invalidateInitialAdmission()", listed)
        self.assertNotIn("original == null", listed)
        fallback = fresh[initial_start:]
        self.assertIn("owner.invalidateInitialAdmission()", fallback)
        self.assertNotIn("admitCreated(pending, original)", fallback)
        hidden = fallback.index("pending.created && !listed && original != null && !pending.historyAttempted")
        refused = fallback.index("pending.created && !listed ->")
        self.assertIn("admitInitialCreated(pending, original)", fallback[hidden:refused])
        self.assertIn("pending.unlistedOrigin === cleanListedOwner(original)", fallback[hidden:refused])
        self.assertIn("candidate = null creation = Creation.CreatedNotListed", fallback[refused:])
        admission = actions.split("private fun admitCreated(", 1)[1].split(
            "fun dispatch(", 1
        )[0]
        self.assertIn("initialAdmission = false", admission)
        self.assertIn("historyAttempted = true", admission)

    def test_null_origin_never_bypasses_safe_initial_admission(self):
        actions = source("NativeSessionActions.kt")
        fresh = actions.split("val listed = catalog.rows.any", 1)[1].split(
            "private fun admitCreated(", 1
        )[0]
        null_initial = fresh.index("pending.created && original == null && !pending.historyAttempted")
        null_failed = fresh.index("pending.created && original == null ->")
        ordinary_fallback = fresh.index("else -> {")
        self.assertLess(null_initial, null_failed)
        self.assertLess(null_failed, ordinary_fallback)
        self.assertIn("admitInitialCreated(pending, original)", fresh[null_initial:null_failed])
        self.assertIn("owner.invalidateInitialAdmission()", fresh[null_failed:ordinary_fallback])
        self.assertIn("candidate = pending.copy(history = null)", fresh[null_failed:ordinary_fallback])
        self.assertNotIn("owner.select(pending.id)", fresh[null_initial:ordinary_fallback])

    def test_list_first_and_history_admission(self):
        actions = source("NativeSessionActions.kt")
        self.assertNotRegex(actions, r"owner\.refreshList\([^)]+\)")
        read = actions.split("private fun onRead(", 1)[1].split("fun dispatch(", 1)[0]
        self.assertIn("pending.original != repository.state.sessionFence", read)
        self.assertIn("val listed = catalog.rows.any { it.id == pending.id }", read)
        self.assertIn("Creation.CreatedNotListed", read)
        self.assertIn("if (listed) owner.select(pending.id)", read)
        self.assertIn("selected = read.selected?.takeIf { history == Phase.Ready || history == Phase.Empty }", actions)
        self.assertIn("owner.refreshHistory()", actions)
        self.assertIn("current.composer.isSending", actions)
        self.assertIn("SessionStatus.STOPPING", actions)


if __name__ == "__main__":
    unittest.main()
