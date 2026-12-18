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
        val source = Files.readString(
            Path.of("src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt"),
        )

        assertTrue(source.contains("text = \"No messages yet.\""))
        assertTrue(source.contains("items = state.messages"))
        assertTrue(source.contains("MessageBubble(message = message)"))
    }
}
