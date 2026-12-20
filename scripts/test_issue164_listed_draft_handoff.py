"""Source guards for #164. NativeSessionActionsTest exercises the actual Kotlin handoff."""
from pathlib import Path
import unittest


SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = Path('java/io/github/hermesandroid')
MAIN = SRC / 'main' / PACKAGE


def source(name):
    return (MAIN / name).read_text(encoding='utf-8')


class ListedDraftHandoffTests(unittest.TestCase):
    def test_unselected_editor_uses_the_same_owner_as_admission(self):
        host = source('ui/chat/HermesChatHost.kt')
        lookup = host.split('fun attachmentsFor(', 1)[1].split('fun send(', 1)[0]
        self.assertNotIn('fence != null', lookup)
        self.assertIn('it.state.sessionFence == fence }?.attachmentOwner?.coordinator', lookup)
        actions = source('NativeSessionActions.kt')
        edit = actions.split('editDraft = {', 1)[1].split('dispatch = { intent', 1)[0]
        self.assertNotIn('fence != null && repository.attachmentOwner', edit)
        self.assertLess(edit.index('repository.attachmentOwner.coordinator !== editor'),
                        edit.index('editor.editedText = text'))

    def test_listed_return_does_not_use_the_destructive_switch(self):
        actions = source('NativeSessionActions.kt')
        select = actions.split('is Intent.Select ->', 1)[1].split('Intent.New ->', 1)[0]
        self.assertIn('if (!recoverListedDraft(intent.id)) owner.select(intent.id)', select)
        recover = actions.split('private fun recoverListedDraft(', 1)[1].split('\n    private fun ', 1)[0]
        self.assertIn('origin.sessionId != id', recover)
        self.assertIn('origin.scope !== writes.draftScope', recover)
        self.assertIn('owner.admitInitialCandidate(', recover)
        for forbidden in ('.title', 'owner.select(', 'editedText =', 'startCreate(', '.send('):
            self.assertNotIn(forbidden, recover)
        panel = source('ui/chat/HermesSessionActions.kt')
        self.assertIn('if (input.draftRecovery)', panel)
        self.assertIn('R.string.session_notice_draft_recovery', panel.split('if (input.draftRecovery)', 1)[1].split('when (', 1)[0])

    def test_production_connected_regressions(self):
        tests = (SRC / 'test' / PACKAGE / 'NativeSessionActionsTest.kt').read_text(encoding='utf-8')
        for marker in ('recreatedListedDraftReturnsOnlyAfterMatchingHistory',
                       'sameTitleDifferentRowAndWrongProfileKeepTheDraftUnassigned',
                       'unboundEditDuringReturnWinsEvenWhenItRestoresTheSameText',
                       'shell.attachmentsFor(null)', 'adopted.draftText(fresh.state.composer)'):
            self.assertIn(marker, tests)


if __name__ == '__main__':
    unittest.main()
