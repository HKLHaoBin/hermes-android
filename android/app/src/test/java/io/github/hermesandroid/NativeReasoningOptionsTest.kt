package io.github.hermesandroid

import io.github.hermesandroid.NativeReasoningOptions.Confirmation
import io.github.hermesandroid.NativeReasoningOptions.Current
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ThinkingLength.AUTO
import io.github.hermesandroid.ui.ThinkingLength.LONG
import io.github.hermesandroid.ui.ThinkingLength.MEDIUM
import io.github.hermesandroid.ui.ThinkingLength.SHORT
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeReasoningOptionsTest {
    private val first = ModelRef("opaque/shared", "a")
    private val second = ModelRef("opaque/shared", "b")
    private val other = ModelOption(ModelRef("other", "a"), "Other", setOf(MEDIUM))
    private val base = ModelInventoryState(
        availableModels = listOf(ModelOption(first, "Shared"), ModelOption(second, "Shared"), other),
        currentModel = second,
        defaultModel = first,
        thinkingLength = SHORT,
    )

    private fun status(current: Any? = "high", levels: Any? = listOf("low", "medium", "high")) = mapOf(
        "supports_reasoning_effort" to true,
        "supported_efforts" to levels,
        "reasoning_effort" to current,
    )

    @Test
    fun onlyExactProviderGetsTheAdvertisedSubset() {
        val levels = mutableListOf("minimal", "high", "low", "future", "xhigh")
        val projected = NativeReasoningOptions.project(base, second, status(levels = levels))
        levels.clear()
        val choices = setOf(SHORT, LONG)
        assertEquals(choices, projected.choices)
        assertEquals(Current.Known(LONG), projected.current)
        assertEquals(
            base.copy(
                availableModels = listOf(base.availableModels.first(), ModelOption(second, "Shared", choices), other),
                thinkingLength = LONG,
            ),
            projected.inventory,
        )
        assertTrue(base.availableModels[1].supportedThinkingLengths.isEmpty())
        assertNull(NativeReasoningOptions.resolve(first, projected, LONG))
        assertNull(NativeReasoningOptions.resolve(second, projected, MEDIUM))
        assertEquals("low", NativeReasoningOptions.resolve(second, projected, SHORT)?.effort)
        assertEquals("high", NativeReasoningOptions.resolve(second, projected, LONG)?.effort)
    }

    @Test
    fun missingAmbiguousOrDifferentIdentityCannotGrantSupport() {
        val absent = ModelRef("shared", "b")
        val unscoped = ModelRef(second.modelId)
        for ((inventory, request) in listOf(
            base to first,
            base to absent,
            base.copy(currentModel = null) to second,
            base.copy(currentModel = absent) to absent,
            base.copy(currentModel = unscoped, availableModels = listOf(ModelOption(unscoped))) to unscoped,
            base.copy(availableModels = base.availableModels + ModelOption(second)) to second,
            base.copy(isLoading = true) to second,
            base.copy(error = "Unavailable") to second,
        )) {
            val result = NativeReasoningOptions.project(inventory, request, status())
            assertEquals(inventory, result.inventory)
            assertEquals(Current.Unavailable, result.current)
            assertNull(NativeReasoningOptions.resolve(request, result, AUTO))
        }
    }

    @Test
    fun unavailableToggleOnlyOrMalformedStatusInvalidatesPreviousChoices() {
        val previous = NativeReasoningOptions.project(base, second, status()).inventory
        val toggle = mapOf("supports_thinking_toggle" to true, "show_reasoning" to true)
        for (invalid in listOf(
            null, toggle, status() - "supports_reasoning_effort", status() - "reasoning_effort",
            status() + toggle + ("supports_reasoning_effort" to false),
            status() + ("supports_reasoning_effort" to "true"),
            status(null), status(1), status(" high"), status(levels = "high"),
            status(levels = emptyList<String>()), status(levels = listOf("minimal", "none", "max")),
            status(levels = listOf("high", null)), status(levels = listOf("high", 1)),
            status(levels = listOf("high", "")), status(levels = listOf("high", "high")),
            status(levels = listOf("high", "x".repeat(65))), status(levels = List(65) { "tier$it" } + "high"),
        )) {
            val result = NativeReasoningOptions.project(previous, second, invalid)
            assertEquals(Current.Unavailable, result.current)
            assertEquals(base.copy(thinkingLength = LONG), result.inventory)
            assertFalse(result.canClear)
            assertNull(NativeReasoningOptions.resolve(second, result, AUTO))
            assertNull(NativeReasoningOptions.resolve(second, result, LONG))
        }
    }

    @Test
    fun modelChangeDropsOldEnrichmentEvenOnLateReply() {
        val previous = NativeReasoningOptions.project(base, second, status()).inventory
        val switched = previous.copy(currentModel = first)
        val late = NativeReasoningOptions.project(switched, second, status())
        assertEquals(Current.Unavailable, late.current)
        assertEquals(base.availableModels, late.inventory.availableModels)

        val independent = previous.copy(currentModel = other.ref)
        val stale = NativeReasoningOptions.project(independent, second, status("low"))
        assertEquals(independent.copy(availableModels = base.availableModels), stale.inventory)
        assertEquals(setOf(MEDIUM), stale.inventory.availableModels.last().supportedThinkingLengths)
        assertEquals(Current.Unavailable, stale.current)
        assertTrue(stale.choices.isEmpty())
        assertFalse(stale.canClear)
        assertNull(NativeReasoningOptions.resolve(other.ref, stale, MEDIUM))
        assertNull(NativeReasoningOptions.resolve(second, stale, SHORT))

        val noEfforts = status("", emptyList<String>()) + ("supports_reasoning_effort" to false)
        val unsupported = NativeReasoningOptions.project(independent, other.ref, noEfforts)
        assertTrue(unsupported.inventory.availableModels.last().supportedThinkingLengths.isEmpty())
        assertEquals(Current.Unavailable, unsupported.current)
        assertNull(NativeReasoningOptions.resolve(other.ref, unsupported, MEDIUM))

        val fresh = NativeReasoningOptions.project(switched, first, status("medium", listOf("medium")))
        assertEquals(setOf(MEDIUM), fresh.inventory.availableModels[0].supportedThinkingLengths)
        assertEquals(base.availableModels.drop(1), fresh.inventory.availableModels.drop(1))
        assertEquals("medium", NativeReasoningOptions.resolve(first, fresh, MEDIUM)?.effort)
    }

    @Test
    fun unknownCurrentIsNotRoundedOrMistakenForClear() {
        for (value in listOf("none", "minimal", "xhigh", "max", "future", "medium")) {
            val result = NativeReasoningOptions.project(base, second, status(value, listOf("low", "xhigh")))
            assertEquals(Current.Unknown, result.current)
            assertEquals(SHORT, result.inventory.thinkingLength)
            assertEquals(setOf(SHORT), result.choices)
            val clear = requireNotNull(NativeReasoningOptions.resolve(second, result, AUTO))
            assertEquals("", clear.effort)
            assertEquals(Confirmation.MISMATCH, NativeReasoningOptions.confirm(clear, result))
            val short = requireNotNull(NativeReasoningOptions.resolve(second, result, SHORT))
            assertEquals(Confirmation.MISMATCH, NativeReasoningOptions.confirm(short, result))
        }
    }

    @Test
    fun exactReadbackRequiredForSetAndClear() {
        val before = NativeReasoningOptions.project(base, second, status("low"))
        val high = requireNotNull(NativeReasoningOptions.resolve(second, before, LONG))
        val clear = requireNotNull(NativeReasoningOptions.resolve(second, before, AUTO))
        val cleared = NativeReasoningOptions.project(base, second, status(""))
        assertEquals(Current.Known(AUTO), cleared.current)
        assertFalse(AUTO in cleared.choices)
        assertEquals(Confirmation.MATCH, NativeReasoningOptions.confirm(clear, cleared))
        val exact = NativeReasoningOptions.project(base, second, status("high"))
        assertEquals(Confirmation.MATCH, NativeReasoningOptions.confirm(high, exact))
        assertEquals(Confirmation.MISMATCH, NativeReasoningOptions.confirm(clear, exact))
        val coerced = NativeReasoningOptions.project(base, second, status("medium"))
        assertEquals(Confirmation.MISMATCH, NativeReasoningOptions.confirm(high, coerced))
        val changed = NativeReasoningOptions.project(base.copy(currentModel = first), first, status())
        assertEquals(Confirmation.WRONG_MODEL, NativeReasoningOptions.confirm(high, changed))
        val limited = NativeReasoningOptions.project(base, second, status("high", listOf("low")))
        assertEquals(Confirmation.UNAVAILABLE, NativeReasoningOptions.confirm(high, limited))
        val lost = NativeReasoningOptions.project(base, second, null)
        assertEquals(Confirmation.UNAVAILABLE, NativeReasoningOptions.confirm(clear, lost))
    }
}
