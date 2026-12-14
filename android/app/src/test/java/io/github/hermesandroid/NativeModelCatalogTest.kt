package io.github.hermesandroid

import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.ModelRef
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeModelCatalogTest {
    private fun model(id: String, label: String = "Shared") = mapOf("id" to id, "label" to label)

    private fun group(provider: String, vararg models: Any?) = mapOf(
        "provider_id" to provider,
        "provider" to "Same display name",
        "models" to models.toList(),
    )

    private val shared = mapOf(
        "groups" to listOf(group("a", model("shared")), group("b", model("shared"))),
    )

    @Test
    fun sameNameAndLabelRemainProviderScoped() {
        val inventory = NativeModelCatalog.project(
            shared + mapOf("active_provider" to "b", "default_model" to "shared"),
        )
        assertNull(inventory.error)
        assertEquals(
            listOf(ModelOption(ModelRef("shared", "a"), "Shared"), ModelOption(ModelRef("shared", "b"), "Shared")),
            inventory.availableModels,
        )
        assertEquals(ModelRef("shared", "b"), inventory.defaultModel)
        assertNull(inventory.currentModel)
    }

    @Test
    fun prefixedWireIdIsOpaqueAndDoesNotProveThinkingSupport() {
        val id = "@b:vendor/Reasoner-v2"
        val item = model(id, "Reasoner") + ("thinking" to true)
        val catalog = mapOf(
            "active_provider" to "b",
            "default_model" to id,
            "groups" to listOf(group("b", item)),
        )
        val inventory = NativeModelCatalog.project(catalog)
        val option = inventory.availableModels.single()
        assertEquals(ModelRef(id, "b"), option.ref)
        assertEquals(option.ref, inventory.defaultModel)
        assertNull(inventory.currentModel)
        assertTrue(option.supportedThinkingLengths.isEmpty())
        val wrongProvider = NativeModelCatalog.project(catalog + ("active_provider" to "a"))
        assertEquals(inventory.copy(defaultModel = null), wrongProvider)
        for (other in listOf("vendor/Reasoner-v2", "Reasoner", id.lowercase())) {
            val unmatched = NativeModelCatalog.project(catalog + ("default_model" to other))
            assertEquals(inventory.copy(defaultModel = null), unmatched)
        }
    }

    @Test
    fun absentOrUnprovenDefaultDoesNotInvalidateOptions() {
        val catalog = mapOf("groups" to listOf(group("a", model("shared"))))
        val expected = ModelInventoryState(availableModels = listOf(ModelOption(ModelRef("shared", "a"), "Shared")))
        for (hints in listOf(
            emptyMap<String, String>(),
            mapOf("active_provider" to "a"),
            mapOf("default_model" to "shared"),
            mapOf("active_provider" to "b", "default_model" to "shared"),
            mapOf("active_provider" to "a", "default_model" to "missing"),
            mapOf("active_provider" to "a", "default_model" to ""),
            mapOf("active_provider" to null, "default_model" to null),
        )) {
            assertEquals(expected, NativeModelCatalog.project(catalog + hints))
        }
        assertNull(NativeModelCatalog.project(shared + ("default_model" to "shared")).defaultModel)
    }

    @Test
    fun validEmptyIsNotMalformedOrPartialInventory() {
        assertEquals(ModelInventoryState(), NativeModelCatalog.project(mapOf("groups" to emptyList<Any>())))
        assertEquals(ModelInventoryState(), NativeModelCatalog.project(mapOf("groups" to listOf(group("a")))))
        val invalid = ModelInventoryState(error = "Invalid model catalog.")
        for (bad in listOf(null, emptyMap<String, Any>(), mapOf("groups" to "wrong"), mapOf("groups" to null))) {
            assertEquals(invalid, NativeModelCatalog.project(bad))
        }
        for (badGroup in listOf(
            null, "not a group", mapOf("provider_id" to "a"),
            mapOf("provider" to "a", "models" to listOf(model("x"))),
            mapOf("provider_id" to "a", "models" to false),
            group(" ", model("x")), group("a", null), group("a", model("")),
            group("a", mapOf("id" to 42, "label" to "x")),
            group("a", mapOf("id" to "x")), group("a", model("x", "\n")),
        )) {
            val groups = listOf(group("ok", model("first")), badGroup)
            assertEquals(invalid, NativeModelCatalog.project(mapOf("groups" to groups)))
        }
        assertEquals(invalid, NativeModelCatalog.project(shared + ("active_provider" to 42)))
        assertEquals(invalid, NativeModelCatalog.project(shared + ("default_model" to false)))
    }

    @Test
    fun unpairedSurrogatesRejectTheWholeCatalogEvenForMatchingDefaults() {
        val invalid = ModelInventoryState(error = "Invalid model catalog.")
        for (bad in listOf("\uD800", "\uDC00", "x\uD800y", "x\uDC00y", "\uD800\uD800\uDC00")) {
            val matching = mapOf(
                "active_provider" to "a",
                "default_model" to bad,
                "groups" to listOf(group("a", model(bad))),
            )
            assertEquals(invalid, NativeModelCatalog.project(matching))
            assertEquals(invalid, NativeModelCatalog.project(shared + ("active_provider" to bad)))
            assertEquals(invalid, NativeModelCatalog.project(shared + ("default_model" to bad)))
            for (badGroup in listOf(group(bad, model("x")), group("a", model(bad)), group("a", model("x", bad)))) {
                val groups = listOf(group("ok", model("first")), badGroup)
                assertEquals(invalid, NativeModelCatalog.project(mapOf("groups" to groups)))
            }
        }
    }

    @Test
    fun validSurrogatePairsPreserveOpaqueIdentityAndLabel() {
        val pair = "\uD83D\uDE80"
        val provider = "p$pair"
        val id = "x".repeat(510) + pair
        val label = "$pair Model"
        val catalog = mapOf(
            "active_provider" to provider,
            "default_model" to id,
            "groups" to listOf(group(provider, model(id, label))),
        )
        val ref = ModelRef(id, provider)
        val expected = ModelInventoryState(availableModels = listOf(ModelOption(ref, label)), defaultModel = ref)
        assertEquals(expected, NativeModelCatalog.project(catalog))
    }

    @Test
    fun duplicateIdentityRejectsTheWholeCatalogEvenAcrossGroups() {
        val first = model("x", "First")
        val second = model("x", "Second")
        for (groups in listOf(
            listOf(group("a", first, second)),
            listOf(group("a", first), group("a", second)),
        )) {
            val catalog = mapOf("active_provider" to "a", "default_model" to "x", "groups" to groups)
            assertEquals(ModelInventoryState(error = "Duplicate model identity."), NativeModelCatalog.project(catalog))
        }
    }

    @Test
    fun inputAndOutputMutationCannotChangeSnapshot() {
        val item = model("x").toMutableMap()
        val models = mutableListOf(item)
        val groups = mutableListOf(mapOf("provider_id" to "a", "models" to models))
        val inventory = NativeModelCatalog.project(mapOf("groups" to groups))
        item["id"] = "changed"
        models.clear()
        groups.clear()
        assertThrows(UnsupportedOperationException::class.java) {
            (inventory.availableModels as MutableList<ModelOption>).clear()
        }
        assertEquals(ModelOption(ModelRef("x", "a"), "Shared"), inventory.availableModels.single())
    }

    @Test
    fun rejectsOversizeFieldsAndAggregateCountsWithoutEchoOrTruncation() {
        val invalid = ModelInventoryState(error = "Invalid model catalog.")
        val large = "x".repeat(513)
        for (bad in listOf(group("a".repeat(257)), group("a", model(large)), group("a", model("x", large)))) {
            assertEquals(invalid, NativeModelCatalog.project(mapOf("groups" to listOf(bad))))
        }
        assertEquals(invalid, NativeModelCatalog.project(shared + ("default_model" to large)))
        assertEquals(invalid, NativeModelCatalog.project(shared + ("active_provider" to large)))
        val oversized = ModelInventoryState(error = "Model catalog exceeds inventory limits.")
        assertEquals(oversized, NativeModelCatalog.project(mapOf("groups" to List(129) { group("p$it") })))
        val full = mapOf("provider_id" to "a", "models" to List(4096) { model("m$it") })
        assertEquals(4096, NativeModelCatalog.project(mapOf("groups" to listOf(full))).availableModels.size)
        val overflow = mapOf("groups" to listOf(full, group("b", model("one-more"))))
        assertEquals(oversized, NativeModelCatalog.project(overflow))
    }
}
