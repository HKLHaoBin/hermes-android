package io.github.hermesandroid.ui

/** Bound by the host at admission. The opaque stream key identifies one owner, not a connection. */
internal data class NativeTurnOwner(
    val fence: SessionFence,
    val operationToken: String,
    val streamOwner: String,
) {
    init {
        require(operationToken.isNotBlank() && streamOwner.isNotBlank())
    }
}

/** Already-admitted events, not gateway payloads. Only Completed denotes definitive success. */
internal sealed interface NativeTurnEvent {
    data object Accepted : NativeTurnEvent

    /** Local order within this turn, retained on replay. No server cursor is required. */
    data class Delta(val ordinal: Long, val text: String) : NativeTurnEvent {
        init {
            require(ordinal >= 0L)
        }
    }

    data class Done(val fallbackText: String = "") : NativeTurnEvent
    data object StopUncertain : NativeTurnEvent
    data class Completed(val fallbackText: String = "") : NativeTurnEvent
    data object Failed : NativeTurnEvent
    data object ProviderAuthenticationFailed : NativeTurnEvent
    data object Interrupted : NativeTurnEvent
}

/** One immutable turn. Replace it explicitly for a new operation; events never start turns. */
internal data class NativeTurn private constructor(
    val owner: NativeTurnOwner,
    val assistant: MessageState,
    val failureCode: HermesErrorCode? = null,
    private val lastOrdinal: Long = -1L,
    private val stopUncertain: Boolean = false,
) {
    companion object {
        fun pending(owner: NativeTurnOwner, messageId: String) = NativeTurn(
            owner = owner,
            assistant = MessageState(messageId, MessageRole.ASSISTANT, "", MessageStatus.PENDING),
        )
    }

    val running: Boolean
        get() = assistant.status == MessageStatus.PENDING || assistant.status == MessageStatus.STREAMING

    val sessionStatus: SessionStatus
        get() = when {
            running && stopUncertain -> SessionStatus.STOPPING
            running -> SessionStatus.RUNNING
            assistant.status == MessageStatus.FAILED -> SessionStatus.ERROR
            else -> SessionStatus.READY
        }

    fun reduce(source: NativeTurnOwner, event: NativeTurnEvent): NativeTurn {
        if (source != owner || !running) return this
        return when (event) {
            NativeTurnEvent.Accepted -> if (assistant.status == MessageStatus.PENDING) {
                copy(assistant = assistant.copy(status = MessageStatus.STREAMING))
            } else this
            is NativeTurnEvent.Delta -> {
                if (event.ordinal <= lastOrdinal) return this
                copy(
                    lastOrdinal = event.ordinal,
                    assistant = assistant.copy(
                        text = assistant.text + event.text,
                        status = MessageStatus.STREAMING,
                    ),
                )
            }
            is NativeTurnEvent.Done -> withSnapshot(MessageStatus.STREAMING, event.fallbackText)
            NativeTurnEvent.StopUncertain -> copy(stopUncertain = true)
            is NativeTurnEvent.Completed -> withSnapshot(MessageStatus.COMPLETE, event.fallbackText)
            NativeTurnEvent.Failed -> copy(assistant = assistant.copy(status = MessageStatus.FAILED))
            NativeTurnEvent.ProviderAuthenticationFailed -> copy(
                assistant = assistant.copy(status = MessageStatus.FAILED),
                failureCode = HermesErrorCode.PROVIDER_AUTHENTICATION,
            )
            NativeTurnEvent.Interrupted -> copy(assistant = assistant.copy(status = MessageStatus.STOPPED))
        }
    }

    // Both done and stream end may repeat the whole answer. Neither is a delta.
    private fun withSnapshot(status: MessageStatus, fallbackText: String): NativeTurn =
        copy(assistant = assistant.copy(status = status, text = assistant.text.ifEmpty { fallbackText }))
}
