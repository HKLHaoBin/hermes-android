"""Static contracts for production text cancellation; no runtime or device claims."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid"


def source(name):
    return " ".join((ROOT / (name + ".kt")).read_text(encoding="utf-8").split())


class NativeTextStop(unittest.TestCase):
    def test_only_owned_settled_reply_failure_extends_manual_send_readiness(self):
        sender = source("NativeTextSender")
        gate = sender.split("private fun readyForText", 1)[1].split("fun submit(", 1)[0]
        for guard in ("session.fence != intent.fence", "session === failedReply", "session.status == SessionStatus.ERROR",
                      "!session.running", "state.connection.status == ConnectionStatus.CONNECTED",
                      "!state.composer.isSending", "state.composer.activeOperationToken == null"):
            self.assertIn(guard, gate)
        self.assertIn("!readyForText(intent) || NativeChatRuntimeIdentity.admit(runtime()) != identity", sender)
        self.assertIn("if (owns(intent)) { deliver() val settled = repository.state failedReply = settled.session?.takeIf", sender)
        self.assertEqual(1, sender.count("failedReply ="))
        self.assertEqual(1, sender.count("exchange::start"))
        self.assertIn("if (draft == null && !composer.error.isNullOrBlank()) return null", source("ui/chat/HermesChatShell"))

    def test_decline_releases_both_claims_without_replaying_the_declined_token(self):
        sender = source("NativeTextSender")
        self.assertIn("if (outcome === NativeTurnExchange.NotDispatched || outcome === NativeTurnExchange.StopDeclined) { stop = null }", sender)
        exchange = source("NativeTurnExchange")
        self.assertIn("current(handle) && ownsStop(intent) && token !in declinedStops", exchange)
        self.assertIn("if (result === StopDeclined) { declinedStops.add(token) stopClaimed.set(false) }", exchange)
        self.assertEqual(1, exchange.count("stopClaimed.set(false)"))

    def test_each_stop_tap_uses_identity_independent_of_shell_recreation(self):
        shell = source("ui/chat/HermesChatShell")
        tap = shell.split("onStop = stop@", 1)[1].split("if (stopText != null)", 1)[0]
        self.assertNotIn("operationSequence", tap)
        self.assertIn('val intent = StopIntent( fence = currentSession.fence, '
                      'operationToken = "compose-stop-${UUID.randomUUID()}", targetOperationToken = target, )', tap)
        self.assertIn("token !in declinedStops", source("NativeTurnExchange"))

    def test_native_stop_bypasses_synchronous_deferred_notice(self):
        self.assertIn("stopText = stateHolder.stopText", source("ui/chat/HermesChatHost"))
        self.assertIn("get() = textSender?.stopAction()", source("NativeChatStateHolder"))
        shell = source("ui/chat/HermesChatShell").split("onStop = stop@", 1)[1]
        self.assertIn("targetOperationToken = target", shell)
        self.assertIn("if (stopText != null) { actionError = null stopText(intent) return@stop } when (actions.stop(intent))", shell)

    def test_stop_requires_matching_send_and_original_stream(self):
        sender = source("NativeTextSender")
        action = sender.split("fun stopAction()", 1)[1].split("private fun dispatchStop", 1)[0]
        for guard in ("!owns(send)", "stop != null", "request.fence != send.fence",
                      "request.targetOperationToken != send.operationToken", "request.operationToken == send.operationToken"):
            self.assertLess(action.index(guard), action.index("repository.begin(request)"))
        self.assertIn("ownsStop = { request -> stop === request && owns(intent) }", sender)
        self.assertIn("if (binding.attach(intent, outcome)) { cancel = { request -> dispatchStop(intent, request, exchange, outcome) } stop?.let", sender)
        self.assertIn("submitTurn(request, begin = { current() }, work = { exchange.stop(it, admission) })", sender)

    def test_late_receipts_and_uncertainty_do_not_replace_stream_terminal(self):
        sender = source("NativeTextSender")
        delivery = sender.split("private fun dispatchStop", 1)[1].split("private fun fail", 1)[0]
        self.assertIn("fun current() = stop === request && owns(send)", delivery)
        self.assertIn("fun complete(outcome: NativeTurnExchange.Outcome) { if (!current()) return", delivery)
        self.assertIn("observePostRejection(ticket) { postMain", delivery)
        self.assertIn("projection?.stopUncertain(request)", delivery)
        self.assertIn("repository.apply(StopFailed(", delivery)
        self.assertNotIn("StopSucceeded", sender)
        self.assertIn("active = null stop = null cancel = null stopTicket?.let { queue.value.invalidate(it) }", sender)


    def test_send_and_stop_share_one_mutually_exclusive_primary_slot(self):
        shell = source("ui/chat/HermesChatShell")
        composer = shell.split("private fun Composer(", 1)[1]
        branch = composer[composer.index("if (canStop) {"):]
        self.assertIn("} else {", branch)
        stop_tag = branch.index('tag = "hermes-chat-stop"')
        else_idx = branch.index("} else {")
        send_tag = branch.index('tag = "hermes-chat-send"')
        self.assertLess(stop_tag, else_idx)
        self.assertLess(else_idx, send_tag)


if __name__ == "__main__":
    unittest.main()
