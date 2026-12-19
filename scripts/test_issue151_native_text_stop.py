"""Static contracts for production text cancellation; no runtime or device claims."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid"


def source(name):
    return " ".join((ROOT / (name + ".kt")).read_text(encoding="utf-8").split())


class NativeTextStop(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
