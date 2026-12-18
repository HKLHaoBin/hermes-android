package io.github.hermesandroid.ui.chat

import androidx.compose.ui.unit.dp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class HermesChatShellLayoutContractTest {
    @Test
    fun transcriptRetainsUsableHeightInPortraitAndLandscape() {
        val portrait = transcriptLayoutContract(isLandscape = false)
        val landscape = transcriptLayoutContract(isLandscape = true)

        assertTrue(portrait.usesRemainingHeight)
        assertTrue(landscape.usesRemainingHeight)
        assertEquals(120.dp, portrait.minimumHeight)
        assertEquals(portrait.minimumHeight, landscape.minimumHeight)
        assertEquals("No messages yet.", portrait.emptyStateLabel)
        assertEquals(portrait.emptyStateLabel, landscape.emptyStateLabel)
    }
}