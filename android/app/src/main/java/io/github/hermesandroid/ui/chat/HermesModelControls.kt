package io.github.hermesandroid.ui.chat

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.ThinkingLength
import io.github.hermesandroid.ui.theme.HermesRadii
import io.github.hermesandroid.ui.theme.HermesSpacing
import io.github.hermesandroid.ui.theme.LocalHermesTokens

/** Native model controls; all mutations go through the typed dispatcher and session fence. */
@Composable
fun HermesModelControls(
    state: HermesUiState,
    actions: HermesChatActionDispatcher,
    surface: Color,
    nextOperationToken: () -> String,
) {
    val session = state.session ?: return
    val current = state.models.currentModel
    val currentOption = state.models.availableModels.firstOrNull { it.ref == current }
    val binding = actions.modelBinding
    val status = binding?.status?.takeIf { it.fence == session.fence }
    val ready = binding != null && actions.sameRepository && actions.isCurrent(session.fence) && state.modelReady() && status != null &&
        !status.pending && status.change != ModelChange.CLOSED
    val controlsAvailable = modelControlsAvailable(state.models) && (binding == null || ready)
    var expanded by remember(binding, session.fence, current, state.models.availableModels) { mutableStateOf(false) }
    var error by remember(binding, session.fence) { mutableStateOf<String?>(null) }
    val tokens = LocalHermesTokens.current

    Column(verticalArrangement = Arrangement.spacedBy(HermesSpacing.Small)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
        ) {
            ModelControlButton(
                label = currentOption?.displayName ?: current?.modelId ?: "Unavailable",
                description = "Select the current session model",
                tag = "hermes-model-picker",
                // Keep the picker available with usable inventory even when current is absent; choosing another model is recovery. The default control also requires current membership because it submits current itself.
                enabled = controlsAvailable && state.models.availableModels.isNotEmpty(),
                onClick = { expanded = !expanded },
                surface = surface,
                modifier = Modifier.weight(1f),
            )
        }

        if (expanded && controlsAvailable) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    // Bound the viewport even inside the scrolling compact landscape shell.
                    .heightIn(max = 120.dp)
                    .background(surface, RoundedCornerShape(HermesRadii.Medium))
                    .border(HermesSpacing.Hairline, tokens.colors.outline, RoundedCornerShape(HermesRadii.Medium))
                    .padding(HermesSpacing.Small)
                    .verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(HermesSpacing.XSmall),
            ) {
                state.models.availableModels.forEach { option ->
                    ModelControlButton(
                        label = option.displayName,
                        description = "Select ${option.displayName}",
                        tag = modelControlTag(option.ref),
                        enabled = controlsAvailable && option.ref != current,
                        onClick = {
                            val intent = SelectModelIntent(session.fence, nextOperationToken(), option.ref)
                            if (binding != null) {
                                binding.submit(intent, current)
                                expanded = false
                            } else {
                                val result = actions.selectModel(intent)
                                error = actionError(result, "Model selection was rejected.")
                                if (result == HermesChatActionResult.APPLIED) expanded = false
                            }
                        },
                        surface = surface,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
                ModelControlButton(
                    label = if (state.models.defaultModel == current) "Default" else "Use as default",
                    description = "Persist this model as the default model",
                    tag = "hermes-model-default",
                    enabled = controlsAvailable && currentOption != null && state.models.defaultModel != current,
                    onClick = {
                        val intent = SetDefaultModelIntent(session.fence, nextOperationToken(), current!!)
                        if (binding != null) binding.submit(intent, current)
                        else error = actionError(actions.setDefaultModel(intent), "Default model was not saved.")
                    },
                    surface = surface,
                    modifier = Modifier.fillMaxWidth(),
                )
            }

            if (currentOption?.supportedThinkingLengths?.isNotEmpty() == true) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(HermesSpacing.XSmall),
                ) {
                    BasicText(
                        text = "Thinking",
                        style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 13.sp),
                    )
                    currentOption.supportedThinkingLengths.sortedBy { it.ordinal }.forEach { length ->
                        ModelControlButton(
                            label = length.label(),
                            description = "Set thinking length to ${length.name.lowercase()}",
                            tag = "hermes-thinking-${length.name.lowercase()}",
                            enabled = status?.effortKnown == false || length != state.models.thinkingLength,
                            onClick = {
                                val intent = SetThinkingLengthIntent(session.fence, nextOperationToken(), length)
                                if (binding != null) binding.submit(intent, current)
                                else error = actionError(actions.setThinkingLength(intent), "Thinking length was rejected.")
                            },
                            surface = surface,
                            modifier = Modifier.weight(1f),
                        )
                    }
                }
            }
        }

        if (binding != null) {
            val note = when {
                !actions.sameRepository -> "Model controls unavailable: repository changed."
                status?.change == ModelChange.PENDING -> "Waiting for model confirmation…"
                status?.refreshing == true -> "Refreshing models…"
                status?.change == ModelChange.CONFIRMED -> "Model change confirmed."
                else -> null
            }
            if (note != null) BasicText(note, Modifier.testTag("hermes-model-status"),
                style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 12.sp))
            if (ready && (status?.refreshError != null || status?.message != null ||
                    state.models.availableModels.isEmpty() || !modelControlsAvailable(state.models))) {
                ModelControlButton("Refresh models", "Reload available models", "hermes-model-refresh", true,
                    { binding.refresh(session.fence, current) }, surface)
            }
        }
        val visibleError = if (binding == null) error ?: state.models.error else
            listOfNotNull(status?.message, status?.refreshError, state.models.error).distinct().joinToString(" ")
        if (!visibleError.isNullOrBlank()) {
            BasicText(
                text = visibleError,
                modifier = Modifier.testTag("hermes-model-error"),
                style = TextStyle(color = tokens.colors.onAccentContainer, fontSize = 12.sp),
            )
        }
    }
}

private fun ThinkingLength.label(): String = name.lowercase().replaceFirstChar { it.uppercase() }

internal fun modelControlsAvailable(models: ModelInventoryState): Boolean =
    !models.isLoading && models.error.isNullOrBlank()

internal fun modelControlTag(model: io.github.hermesandroid.ui.ModelRef): String = buildString {
    append("hermes-model|provider-length=")
    append(model.providerId?.length ?: -1)
    append(":provider=")
    append(model.providerId ?: "")
    append("|model-length=")
    append(model.modelId.length)
    append(":model=")
    append(model.modelId)
}

private fun actionError(result: HermesChatActionResult, rejected: String): String? = when (result) {
    HermesChatActionResult.APPLIED -> null
    HermesChatActionResult.DEFERRED -> "Provider unavailable: model controls are deferred."
    HermesChatActionResult.PROVIDER_UNAVAILABLE -> "Provider unavailable: model control was rejected."
    HermesChatActionResult.UNSUPPORTED -> "Unsupported model control: the provider rejected this value."
    HermesChatActionResult.STALE_SESSION -> "Session changed: model control was not applied."
    HermesChatActionResult.REJECTED -> rejected
}

@Composable
private fun ModelControlButton(
    label: String,
    description: String,
    tag: String,
    enabled: Boolean,
    onClick: () -> Unit,
    surface: Color,
    modifier: Modifier = Modifier,
) {
    val tokens = LocalHermesTokens.current
    val buttonColor = if (enabled) tokens.colors.accent else surface
    val contentColor = if (enabled) tokens.colors.onAccent else tokens.colors.onSurfaceVariant
    BasicText(
        text = label,
        modifier = modifier
            .background(buttonColor, RoundedCornerShape(HermesRadii.Capsule))
            .border(HermesSpacing.Hairline, tokens.colors.outline, RoundedCornerShape(HermesRadii.Capsule))
            .semantics {
                contentDescription = description
                role = Role.Button
            }
            .testTag(tag)
            .clickable(enabled = enabled, role = Role.Button, onClick = onClick)
            .padding(horizontal = HermesSpacing.Medium, vertical = HermesSpacing.Small),
        style = TextStyle(color = contentColor, fontSize = 14.sp),
    )
}
