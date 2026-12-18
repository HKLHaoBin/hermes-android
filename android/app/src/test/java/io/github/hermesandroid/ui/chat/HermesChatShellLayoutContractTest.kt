package io.github.hermesandroid.ui.chat

import androidx.compose.ui.unit.dp
import java.nio.file.Files
import java.nio.file.Path
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class HermesChatShellLayoutContractTest {
    @Test
    fun compactLandscapeTranscriptIsOutsideFixedBudget() {
        val portrait = chatLayoutSpec(maxWidth = 400.dp, maxHeight = 800.dp)
        val landscape = chatLayoutSpec(maxWidth = 800.dp, maxHeight = 400.dp)

        assertFalse(portrait.compactLandscape)
        assertTrue(landscape.compactLandscape)
        assertNotEquals(0.dp, landscape.transcriptHeight)
        assertTrue(landscape.transcriptHeight > 0.dp)
    }

    @Test
    fun transcriptSourceKeepsEmptyAndMessageRows() {
        val source = shellSource()

        assertTrue(source.contains("text = \"No messages yet.\""))
        assertTrue(source.contains("items = state.messages"))
        assertTrue(source.contains("MessageBubble(message = message)"))
    }

    @Test
    fun transcriptBlankAreaClearsFocusAndHidesKeyboardWithoutTouchingDraft() {
        val source = shellSource()

        val transcriptStart = source.indexOf("private fun Transcript(")
        val transcriptEnd = source.indexOf("@Composable\nprivate fun MessageBubble", transcriptStart)
        assertTrue(transcriptStart >= 0)
        assertTrue(transcriptEnd > transcriptStart)

        val transcript = source.substring(transcriptStart, transcriptEnd)
        assertTrue(transcript.contains("awaitEachGesture"))
        assertTrue(transcript.contains("awaitFirstDown(requireUnconsumed = false, pass = PointerEventPass.Final)"))
        assertTrue(transcript.contains("awaitPointerEvent(PointerEventPass.Final)"))
        assertTrue(transcript.contains("positionChangedIgnoreConsumed"))
        assertFalse(transcript.contains("consume()"))
        assertTrue(transcript.contains("focusManager.clearFocus()"))
        assertTrue(transcript.contains("keyboardController?.hide()"))
        assertFalse(transcript.contains("draft"))
    }

    @Test
    fun compactLandscapeComposerInputRowIsNotVerticallyWeighted() {
        val source = shellSource()
        val declarationStart = source.indexOf("private fun Composer(")
        val declarationEnd = source.indexOf("\n) {", declarationStart)
        val composerEnd = source.indexOf("@Composable\ninternal fun ActionButton(")
        assertTrue(declarationStart >= 0)
        assertTrue(declarationEnd > declarationStart)
        assertTrue(composerEnd > declarationStart)

        val declaration = source.substring(declarationStart, declarationEnd)
        assertTrue(declaration.contains("compactLandscape: Boolean,"))

        val composer = source.substring(declarationStart, composerEnd)
        val modifierStart = composer.indexOf("val inputRowModifier = if (compactLandscape) {")
        val compactBranchEnd = composer.indexOf("} else {", modifierStart)
        assertTrue(modifierStart >= 0)
        assertTrue(compactBranchEnd > modifierStart)
        val compactBranch = composer.substring(modifierStart, compactBranchEnd)
        assertTrue(compactBranch.contains("Modifier.fillMaxWidth()"))
        assertFalse(compactBranch.contains("weight("))

        val elseBranchEnd = composer.indexOf("\n        }", compactBranchEnd)
        assertTrue(elseBranchEnd > compactBranchEnd)
        val elseBranch = composer.substring(compactBranchEnd, elseBranchEnd)
        assertTrue(elseBranch.contains("Modifier.weight(1f, fill = false).fillMaxWidth()"))

        assertTrue(composer.contains("Row(\n            modifier = inputRowModifier\n"))
        assertTrue(composer.contains("BasicTextField("))
        assertTrue(composer.contains("tag = \"hermes-chat-attachment\""))
        assertTrue(composer.contains("tag = \"hermes-chat-send\""))
    }

    @Test
    fun compactLandscapeShellScrollsAndPassesLayoutToComposer() {
        val source = shellSource()

        assertTrue(source.contains("val layout = chatLayoutSpec(maxWidth, maxHeight)"))
        assertTrue(
            source.contains(
                ".then(if (layout.compactLandscape) Modifier.verticalScroll(rememberScrollState()) else Modifier),",
            ),
        )
        assertTrue(source.contains("content = { chatContent(layout) },"))
        assertTrue(source.contains("compactLandscape = layout.compactLandscape,"))
    }

    @Test
    fun sharedActionButtonKeepsMinimumInteractiveBounds() {
        val source = shellSource()
        val actionButtonStart = source.indexOf("internal fun ActionButton(")
        assertTrue(actionButtonStart >= 0)

        val actionButton = source.substring(actionButtonStart)
        assertTrue(actionButton.contains(".widthIn(min = 48.dp)"))
        assertTrue(actionButton.contains(".heightIn(min = 48.dp)"))
    }

    private fun shellSource(): String = Files.readString(
        Path.of("src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt"),
    ).replace("\r\n", "\n")
}
