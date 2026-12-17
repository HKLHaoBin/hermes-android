package io.github.hermesandroid

import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.ModelInventoryRepository
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.chat.HermesModelControlPort
import io.github.hermesandroid.ui.chat.HermesSessionActions
import io.github.hermesandroid.ui.chat.ModelControlStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

private class HolderFakeModel(
    override val repository: ModelInventoryRepository,
) : HermesModelControlPort {
    override val status: ModelControlStatus = ModelControlStatus()
    override fun nextToken(): String = "model-token"
    override fun submit(intent: HermesFeatureIntent, selected: ModelRef?) = Unit
    override fun refresh(fence: SessionFence, selected: ModelRef?) = Unit
    override fun synchronize() = Unit
    override fun busy(): Boolean = false
}

private fun holderSessionSurface(fence: SessionFence? = null) = HermesSessionActions(
    catalog = HermesSessionActions.Catalog(emptyList()),
    selected = fence,
    listing = HermesSessionActions.Phase.Ready,
    history = HermesSessionActions.Phase.Idle,
    creation = HermesSessionActions.Creation.Idle,
    stopped = false,
    busy = false,
    canCreate = false,
    dispatch = {},
)

class NativeChatStateHolderTest {
    private fun repository() = InMemoryHermesUiRepository(
        HermesUiState(connection = ConnectionState(status = ConnectionStatus.CONNECTED)),
    )

    @Test
    fun initialStateIsDisconnectedAndDeferredPortsStayNull() {
        val holder = NativeChatStateHolder(onMain = { true })
        assertEquals(HermesUiState(), holder.state)
        assertNull(holder.repository)
        assertNull(holder.modelBinding)
        assertNull(holder.featurePort)
        assertNull(holder.attachments)
        assertFalse(holder.closed)
    }

    @Test
    fun bindUsesSharedRepositoryAndPublishesImmutableState() {
        val repository = repository()
        val model = HolderFakeModel(repository)
        val holder = NativeChatStateHolder(onMain = { true })
        holder.bind(repository, model)

        assertSame(repository, holder.repository)
        assertSame(model, holder.modelBinding)
        assertSame(repository, holder.modelBinding?.repository)
        assertEquals(ConnectionStatus.CONNECTED, holder.state.connection.status)
        assertNull(holder.state.session)
        assertNull(holder.featurePort)

        // Snapshot state is stable across repeated reads (recomposition) until a transition.
        val first = holder.state
        assertSame(first, holder.state)
        assertSame(first, holder.state)
    }

    @Test
    fun refreshPublishesLatestRepositorySnapshotWithoutReplacingEarlierImmutableValue() {
        val repository = repository()
        val holder = NativeChatStateHolder(onMain = { true })
        holder.bind(repository, HolderFakeModel(repository))
        val before = holder.state

        val fence = repository.replaceSession("A", "Alpha")
        holder.refresh()
        val loading = holder.state
        assertEquals("A", loading.session?.sessionId)
        assertEquals(ConnectionStatus.CONNECTED, loading.connection.status)
        assertEquals(io.github.hermesandroid.ui.SessionStatus.LOADING, loading.session?.status)
        assertNull(before.session)

        val intent = io.github.hermesandroid.ui.ReadSessionIntent(fence, "read-1")
        assertTrue(repository.begin(intent))
        val ready = io.github.hermesandroid.ui.SessionState(
            fence = fence,
            title = "Alpha",
            profileId = "default",
            status = io.github.hermesandroid.ui.SessionStatus.READY,
            running = false,
        )
        val result = io.github.hermesandroid.ui.SessionReadSucceeded(
            fence,
            "read-1",
            io.github.hermesandroid.ui.SessionReadSnapshot(
                session = ready,
                messages = listOf(io.github.hermesandroid.ui.MessageState("m1", io.github.hermesandroid.ui.MessageRole.USER, "hi")),
            ),
        )
        assertEquals(io.github.hermesandroid.ui.ApplyResult.APPLIED, repository.apply(result))
        holder.refresh()
        val after = holder.state
        assertEquals(io.github.hermesandroid.ui.SessionStatus.READY, after.session?.status)
        assertEquals("hi", after.messages.single().text)
        assertTrue(loading !== after)
        assertEquals(io.github.hermesandroid.ui.SessionStatus.LOADING, loading.session?.status)
    }

    @Test
    fun bindRejectsDifferentRepositoryInstance() {
        val repository = repository()
        val other = repository()
        val holder = NativeChatStateHolder(onMain = { true })
        assertThrows(IllegalArgumentException::class.java) {
            holder.bind(repository, HolderFakeModel(other))
        }
        assertNull(holder.repository)
        assertEquals(HermesUiState(), holder.state)
    }

    @Test
    fun bindRefreshAndRetireRequireMainThread() {
        var main = true
        val repository = repository()
        val holder = NativeChatStateHolder(onMain = { main })
        main = false
        assertThrows(IllegalStateException::class.java) { holder.bind(repository, HolderFakeModel(repository)) }
        main = true
        holder.bind(repository, HolderFakeModel(repository))
        main = false
        assertThrows(IllegalStateException::class.java) { holder.refresh() }
        assertThrows(IllegalStateException::class.java) { holder.retire() }
        assertEquals(ConnectionStatus.CONNECTED, holder.state.connection.status)
    }

    @Test
    fun sessionSurfaceIsObservableMainThreadOnlyAndClearedOnRetire() {
        var main = true
        val repository = repository()
        val holder = NativeChatStateHolder(onMain = { main })
        val surface = holderSessionSurface()
        assertNull(holder.sessionActions)
        holder.publishSessionActions(surface) // Unbound holder ignores a premature snapshot.
        assertNull(holder.sessionActions)
        holder.bind(repository, HolderFakeModel(repository))
        main = false
        assertThrows(IllegalStateException::class.java) { holder.publishSessionActions(surface) }
        main = true
        holder.publishSessionActions(surface)
        assertSame(surface, holder.sessionActions)
        holder.retire()
        assertNull(holder.sessionActions)
        holder.publishSessionActions(holderSessionSurface())
        assertNull(holder.sessionActions)
    }

    @Test
    fun retireIsIdempotentAndIgnoresLaterStaleRefresh() {
        val repository = repository()
        val holder = NativeChatStateHolder(onMain = { true })
        holder.bind(repository, HolderFakeModel(repository))
        holder.retire()
        assertEquals(HermesUiState(), holder.state)
        assertNull(holder.repository)
        assertNull(holder.modelBinding)
        assertTrue(holder.closed)
        holder.retire()
        repository.replaceSession("A")
        holder.refresh()
        assertEquals(HermesUiState(), holder.state)
        assertTrue(holder.closed)
    }
}
