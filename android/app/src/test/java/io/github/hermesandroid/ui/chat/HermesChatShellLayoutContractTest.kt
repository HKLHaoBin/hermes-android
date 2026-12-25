package io.github.hermesandroid.ui.chat

import androidx.compose.ui.unit.dp
import java.nio.file.Files
import java.nio.file.Path
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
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

        assertTrue(source.contains("text = stringResource(R.string.transcript_empty)"))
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
    fun incomingShareListenerReadsCurrentStateWithoutRebindingOnComposerChanges() {
        val source = shellSource()
        val listenerStart = source.indexOf("host.setIncomingShareListener {")
        val listenerEnd = source.indexOf("onDispose { host.setIncomingShareListener(null) }", listenerStart)
        assertTrue(listenerStart >= 0)
        assertTrue(listenerEnd > listenerStart)

        val listener = source.substring(listenerStart, listenerEnd)
        assertTrue(listener.contains("val currentState = latestState"))
        assertTrue(listener.contains("val currentActions = latestActions"))
        assertTrue(listener.contains("val currentSession = currentState.session"))
        assertTrue(listener.contains("currentActions.composerFor(currentState)"))
        assertTrue(listener.contains("AttachmentOperation(currentSession.sessionId"))
        assertFalse(listener.contains("actions.composerFor(state)"))
        assertFalse(listener.contains("AttachmentOperation(session.sessionId"))
        assertTrue(source.contains("DisposableEffect(attachmentHost, attachmentCoordinator, state.sessionFence)"))
    }

    @Test
    fun chatShellConsumesProductMochiGlassBoundary() {
        val source = shellSource()

        assertTrue(source.contains("rememberMochiBackdrop(colors.canvas)"))
        val canvas = "Spacer(Modifier.matchParentSize().mochiBackdropSource(backdrop).background(colors.canvas))"
        assertTrue(source.contains(canvas))
        assertFalse(source.replace(canvas, "").contains(".mochiBackdropSource("))
        val glassNeedle = "MochiGlassSurface("
        assertEquals("Exactly two glass bars (top header, bottom composer)", 2, source.windowed(glassNeedle.length).count { it == glassNeedle })
        val backdropNeedle = "backdrop = backdrop"
        assertEquals(2, source.windowed(backdropNeedle.length).count { it == backdropNeedle })
        assertTrue(source.contains("val solidBarBackground = if (reducedTransparency) surface else Color.Transparent"))
        val fallbackNeedle = ".background(solidBarBackground)"
        assertEquals(2, source.windowed(fallbackNeedle.length).count { it == fallbackNeedle })

        val transcript = functionBody(source, "private fun Transcript(")
        assertFalse("Transcript content layer must not be wrapped in a glass surface", transcript.contains("MochiGlassSurface"))
    }

    @Test
    fun connectedReadyBannerReturnsBeforeRenderingStatusRow() {
        val source = shellSource()
        val banner = functionBody(source, "private fun StatusBanner(")

        assertTrue(banner.contains("val ready = state.connection.status == ConnectionStatus.CONNECTED &&"))
        assertTrue(banner.contains("if (ready) return"))
        assertFalse("Connected-ready state must not keep a resident Ready banner literal", banner.contains("Ready"))
    }

    @Test
    fun errorStatesUseSemanticErrorTokensNotAccent() {
        val source = shellSource()
        val banner = functionBody(source, "private fun StatusBanner(")

        assertTrue(banner.contains("tokens.colors.errorContainer"))
        assertTrue(banner.contains("tokens.colors.onErrorContainer"))
        assertFalse(banner.contains("accentContainer"))
        assertFalse(banner.contains("accent"))

        val errorBoxStart = source.indexOf(".testTag(\"hermes-chat-error\")")
        assertTrue(errorBoxStart >= 0)
        // Capture the complete Box call (arguments plus content lambda) by matching
        // parentheses and braces, so the substring does not truncate before the
        // foreground token used by the inner BasicText.
        val boxCallStart = source.lastIndexOf("Box(", errorBoxStart)
        assertTrue(boxCallStart >= 0)
        val boxArgsStart = source.indexOf('(', boxCallStart)
        val boxArgs = balancedContent(source, boxArgsStart, '(', ')')
        val boxBodyStart = source.indexOf('{', boxArgsStart + boxArgs.length + 1)
        assertTrue(boxBodyStart > boxArgsStart)
        val boxBody = balancedContent(source, boxBodyStart, '{', '}')
        val errorBox = source.substring(boxCallStart, boxBodyStart + boxBody.length + 1)
        assertTrue(errorBox.contains("colors.errorContainer"))
        assertTrue(errorBox.contains("colors.onErrorContainer"))
        assertTrue(errorBox.contains("colors.error"))
    }

    @Test
    fun enumLabelsResolveThroughResourcesInsteadOfNames() {
        val source = shellSource()
        for (signature in listOf(
            "private fun ConnectionStatus.connectionLabel(): String",
            "private fun MessageRole.roleLabel(): String",
            "private fun MessageStatus.statusLabel(): String",
            "private fun ComposerAttachmentStatus.attachmentStatusLabel(): String",
        )) {
            val body = functionBody(source, signature)
            assertTrue("$signature must map every branch to a string resource", body.contains("R.string."))
            assertFalse("$signature must not expose enum names to the UI", body.contains(".name"))
        }
        assertTrue(source.contains("message.status != MessageStatus.COMPLETE"))
        assertFalse(source.contains("message.status.name"))
    }

    @Test
    fun semanticsBlocksResolveLocallyWithoutComposableCalls() {
        val source = shellSource()
        val blocks = mutableListOf<String>()
        var cursor = 0
        while (true) {
            val marker = source.indexOf(".semantics {", cursor)
            if (marker < 0) break
            val open = marker + ".semantics {".length - 1
            blocks += balancedContent(source, open, '{', '}')
            cursor = open + 1
        }
        assertTrue("expected at least one semantics block", blocks.isNotEmpty())
        val forbidden = listOf(
            "stringResource(",
            "connectionLabel()",
            "roleLabel()",
            "statusLabel()",
            "attachmentStatusLabel()",
        )
        for (block in blocks) {
            for (needle in forbidden) {
                assertFalse("semantics block must not call $needle: $block", block.contains(needle))
            }
        }
    }

    @Test
    fun abnormalConnectionStatusRendersOnceInBannerOnly() {
        val source = shellSource()
        val header = functionBody(source, "private fun ChatHeader(")
        assertFalse("header must not duplicate the abnormal status row", header.contains("connectionStatus != ConnectionStatus.CONNECTED"))

        // The connected-marker semantics node must live inside the CONNECTED branch:
        // abnormal states keep an 8.dp layout placeholder but mount no "connected"
        // description node, so the detector inspects the real conditional body rather
        // than a whole-file substring match. The branch end is found by matching the
        // `if` opening brace to its own closing brace at the same nesting level.
        val (connectedBranchStart, connectedBranchEnd) = connectedBranchRange(header)
        val connectedBranch = header.substring(connectedBranchStart, connectedBranchEnd)
        assertTrue(connectedBranch.contains("contentDescription = connectedDescription"))
        assertTrue(connectedBranch.contains(".background(tokens.colors.accent, CircleShape)"))
        // The placeholder outside the branch keeps a fixed 8.dp slot for the title row.
        assertTrue(header.contains("Box(modifier = Modifier.size(8.dp))"))
        // No connected description may be mounted on the placeholder or outside the branch.
        val headerOutsideBranch = header.substring(0, connectedBranchStart) + header.substring(connectedBranchEnd)
        assertFalse("placeholder must not carry the connected description", headerOutsideBranch.contains("contentDescription = connectedDescription"))

        val banner = functionBody(source, "private fun StatusBanner(")
        assertTrue(banner.contains("if (ready) return"))
        for (status in listOf("CONNECTING", "ERROR", "DEGRADED", "DISCONNECTED")) {
            assertTrue("banner misses abnormal status ConnectionStatus.$status", banner.contains("ConnectionStatus.$status"))
        }
        assertTrue(banner.contains("SessionStatus.LOADING"))
        assertTrue(banner.contains("SessionStatus.ERROR"))
    }

    @Test
    fun connectedDotSuppressedWhileSessionLoadingOrError() {
        val source = shellSource()
        val header = functionBody(source, "private fun ChatHeader(")
        // The session status is a ChatHeader parameter; the parameter list lives
        // outside the function body interior, so the signature/argument list must
        // be inspected instead of the brace-matched body.
        val headerParameters = callArguments(source, "private fun ChatHeader(")

        // The header receives the session status so the marker can stay hidden while
        // the session itself is LOADING or ERROR; those states are described by the
        // StatusBanner alone instead of a connected dot plus an abnormal banner.
        assertTrue("header must receive the session status to gate the marker", headerParameters.contains("sessionStatus: SessionStatus?,"))
        assertTrue("connected marker must exclude a LOADING session", header.contains("sessionStatus != SessionStatus.LOADING"))
        assertTrue("connected marker must exclude an ERROR session", header.contains("sessionStatus != SessionStatus.ERROR"))
        assertTrue(
            "connected flag must combine connection and session readiness",
            header.contains("val connected = connectionStatus == ConnectionStatus.CONNECTED && sessionReady"),
        )

        // The call site forwards the current session status to the header.
        assertTrue(source.contains("sessionStatus = session?.status,"))

        // The banner keeps the same ready gate: CONNECTED plus a non-LOADING, non-ERROR
        // session, so the two surface states never announce "connected" together.
        val banner = functionBody(source, "private fun StatusBanner(")
        assertTrue(banner.contains("state.connection.status == ConnectionStatus.CONNECTED &&"))
        assertTrue(banner.contains("session?.status != SessionStatus.LOADING && session?.status != SessionStatus.ERROR"))
    }

    @Test
    fun longTitleKeepsWidthForConnectionMarker() {
        val source = shellSource()
        val header = functionBody(source, "private fun ChatHeader(")

        // The title takes the remaining Row width with a non-filling weight, so the
        // fixed 8.dp readiness marker keeps its slot even when a long title fills
        // the row; the marker itself stays a fixed-size Box outside the connected branch.
        val titleStart = header.indexOf("BasicText(")
        val clickableAnchor = header.indexOf(".clickable(onClick = onOpenSessionInfo)")
        assertTrue(titleStart >= 0)
        assertTrue(clickableAnchor > titleStart)
        val titleStyleStart = header.indexOf("style =", titleStart)
        assertTrue(titleStyleStart > clickableAnchor)
        val titleBlock = header.substring(titleStart, titleStyleStart)
        val titleModifierBlock = normalized(header.substring(titleStart, clickableAnchor))
        assertTrue("title must reserve remaining width without forcing fill", titleModifierBlock.contains("Modifier.weight(1f,fill=false)"))
        assertTrue("long title must truncate with an ellipsis instead of widening the row", titleBlock.contains("overflow = TextOverflow.Ellipsis"))
        assertTrue("readiness marker keeps a fixed 8.dp slot", header.contains("Box(modifier = Modifier.size(8.dp))"))
        val markerLine = header.lines().firstOrNull { it.contains("Box(modifier = Modifier.size(8.dp))") }
        assertNotNull("fixed 8.dp marker placeholder must exist", markerLine)
        assertFalse("fixed marker must not carry a weight that lets it shrink", markerLine!!.contains("weight("))

        // Abnormal states still mount no connected description on the placeholder.
        val (connectedBranchStart, connectedBranchEnd) = connectedBranchRange(header)
        val connectedBranch = header.substring(connectedBranchStart, connectedBranchEnd)
        assertTrue("connected accent circle must remain mounted inside the branch", connectedBranch.contains(".background(tokens.colors.accent, CircleShape)"))
        val headerOutsideBranch = header.substring(0, connectedBranchStart) + header.substring(connectedBranchEnd)
        assertFalse("placeholder must not carry the connected description", headerOutsideBranch.contains("contentDescription = connectedDescription"))
    }

    @Test
    fun movedConnectedMarkerAfterBranchIsDetectedAsOutside() {
        // Counterexample for the brace-matched branch detector: the marker Box (dot +
        // connectedDescription) stays inside the placeholder Box but moves after the
        // `if (connected)` closing brace. A fixed-indentation end search would still
        // treat it as branch-local; the brace-matched detector must flag it as outside,
        // since a non-connected state would then announce "connected" to screen readers.
        val marker = """
            Box(
                modifier = Modifier
                    .size(8.dp)
                    .background(tokens.colors.accent, CircleShape)
                    .semantics { contentDescription = connectedDescription },
            )
        """.trimIndent()

        val markerInsideBranch = """
            Box(modifier = Modifier.size(8.dp)) {
                if (connected) {
                    $marker
                }
            }
        """.trimIndent()
        assertFalse("marker mounted inside the branch must not be flagged", connectedDescriptionOutsideBranch(markerInsideBranch))

        val markerOutsideBranch = """
            Box(modifier = Modifier.size(8.dp)) {
                if (connected) {
                }
                $marker
            }
        """.trimIndent()
        assertTrue(
            "marker mounted after the branch but inside the placeholder Box must be flagged",
            connectedDescriptionOutsideBranch(markerOutsideBranch),
        )
    }

    @Test
    fun sharedActionButtonKeepsMinimumInteractiveBounds() {
        // Runtime Compose UI coverage is skipped in this checkout: the module has no
        // androidTest source set, Compose UI test dependency, instrumentation runner,
        // emulator target, or Gradle wrapper. This production-connected static
        // contract checks the actual Box modifier chain and every caller modifier;
        // it does not claim measured semantics node bounds.
        val shell = withoutComments(shellSource())
        val actionButton = functionBody(shell, "internal fun ActionButton(")
        val boxArguments = callArguments(actionButton, "Box(")
        val modifier = namedArgument(boxArguments, "modifier")
        assertNotNull("ActionButton Box must keep its modifier argument", modifier)
        val chain = normalized(modifier!!)

        assertTrue(
            "Minimum width and height must be the first constraints on the clickable Box: $chain",
            chain.startsWith("modifier.widthIn(min=48.dp).heightIn(min=48.dp).clip("),
        )
        val orderedAnchors = listOf(
            ".background(buttonColor)",
            ".border(",
            ".semantics{",
            "contentDescription=description",
            "role=Role.Button}",
            ".testTag(tag)",
            ".clickable(enabled=enabled,role=Role.Button,onClick=onClick)",
            ".padding(horizontal=HermesSpacing.Medium,vertical=HermesSpacing.Small)",
        )
        var previous = chain.indexOf(".clip(")
        assertTrue(previous >= 0)
        for (anchor in orderedAnchors) {
            val position = chain.indexOf(anchor, previous + 1)
            assertTrue("$anchor must follow the preceding modifier anchor: $chain", position > previous)
            previous = position
        }
        val expectedPadding = ".padding(horizontal=HermesSpacing.Medium,vertical=HermesSpacing.Small)"
        assertTrue(
            "The clickable padding must remain inside the hit target: $chain",
            chain.endsWith(expectedPadding),
        )
        for (needle in listOf(".widthIn(", ".heightIn(", ".clickable(", ".padding(")) {
            assertEquals(
                "Expected exactly one $needle modifier on the shared button: $chain",
                1,
                chain.windowed(needle.length).count { it == needle },
            )
        }
        for (token in listOf(
            ".width(", ".height(", ".size(", ".requiredWidth(", ".requiredHeight(",
            ".requiredSize(", ".widthIn(max", ".heightIn(max", ".sizeIn(", ".defaultMinSize(",
        )) {
            assertFalse("ActionButton must not narrow its minimum hit target with $token", chain.contains(token))
        }
        assertEquals("Alignment.Center", namedArgument(boxArguments, "contentAlignment")?.trim())

        val calls = actionButtonCalls(shell) + actionButtonCalls(withoutComments(sessionActionsSource()))
        assertTrue("Expected the shared action-button variants, found ${calls.size}", calls.size >= 8)
        val actualTags = calls.map { namedArgument(it, "tag")?.trim() }
        for (tag in listOf(
            "\"hermes-chat-session-info\"",
            "\"hermes-chat-console\"",
            "\"hermes-chat-remove-\${attachment.selectionId}\"",
            "\"hermes-chat-attachment\"",
            "\"hermes-chat-send\"",
            "\"hermes-chat-stop\"",
            "\"hermes-sessions\"",
            "\"hermes-session-\$tag\"",
        )) {
            assertTrue("Missing shared ActionButton variant $tag", actualTags.contains(tag))
        }
        val safeCallerModifiers = setOf(
            normalized("Modifier.align(Alignment.End)"),
            normalized("Modifier.heightIn(min = 48.dp)"),
            normalized("Modifier.fillMaxWidth().heightIn(min = 48.dp)"),
        )
        for (call in calls) {
            for (required in listOf("label", "description", "tag", "enabled", "onClick", "surface")) {
                assertTrue("ActionButton call is missing $required: $call", namedArgument(call, required) != null)
            }
            val callerModifier = namedArgument(call, "modifier")
            if (callerModifier != null) {
                assertTrue(
                    "Caller modifier could shrink the shared button hit target: $callerModifier",
                    safeCallerModifiers.contains(normalized(callerModifier)),
                )
            }
        }

        val attachment = calls.singleOrNull {
            namedArgument(it, "tag")?.trim() == "\"hermes-chat-attachment\""
        }
        assertNotNull("Missing compact attachment ActionButton", attachment)
        val attachmentCall = attachment!!
        assertEquals("\"📎\"", namedArgument(attachmentCall, "label")?.trim())
        assertEquals("stringResource(R.string.composer_attachment_description)", namedArgument(attachmentCall, "description")?.trim())
        assertEquals("canPick", namedArgument(attachmentCall, "enabled")?.trim())
        assertEquals("onPickAttachment", namedArgument(attachmentCall, "onClick")?.trim())
        assertNull(
            "Compact attachment button must not add a shrinking caller modifier",
            namedArgument(attachmentCall, "modifier"),
        )
    }

    private fun shellSource(): String = Files.readString(
        Path.of("src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt"),
    ).replace("\r\n", "\n")

    private fun sessionActionsSource(): String = Files.readString(
        Path.of("src/main/java/io/github/hermesandroid/ui/chat/HermesSessionActions.kt"),
    ).replace("\r\n", "\n")

    private fun withoutComments(source: String): String = source
        .replace(Regex("/\\*.*?\\*/", RegexOption.DOT_MATCHES_ALL), "")
        .replace(Regex("//[^\\n]*"), "")

    private fun normalized(source: String): String =
        withoutComments(source).filterNot { it.isWhitespace() }

    private fun functionBody(source: String, signature: String): String {
        val signatureStart = source.indexOf(signature)
        assertTrue("Missing function $signature", signatureStart >= 0)
        val bodyStart = source.indexOf('{', signatureStart)
        assertTrue("Missing body for $signature", bodyStart > signatureStart)
        return balancedContent(source, bodyStart, '{', '}')
    }

    private fun connectedBranchRange(header: String): Pair<Int, Int> {
        val start = header.indexOf("if (connected) {")
        assertTrue("connected marker must be guarded by `if (connected)`", start >= 0)
        val braceStart = header.indexOf('{', start)
        assertTrue("connected branch opening brace missing", braceStart > start)
        val body = balancedContent(header, braceStart, '{', '}')
        val end = braceStart + 1 + body.length
        return start to end
    }

    private fun connectedDescriptionOutsideBranch(header: String): Boolean {
        val (start, end) = connectedBranchRange(header)
        val outside = header.substring(0, start) + header.substring(end)
        return outside.contains("contentDescription = connectedDescription")
    }

    private fun callArguments(source: String, marker: String): String {
        val markerStart = source.indexOf(marker)
        assertTrue("Missing call $marker", markerStart >= 0)
        val openParen = markerStart + marker.length - 1
        assertEquals('(', source[openParen])
        return balancedContent(source, openParen, '(', ')')
    }

    private fun actionButtonCalls(source: String): List<String> {
        val calls = mutableListOf<String>()
        var fromIndex = 0
        while (true) {
            val markerStart = source.indexOf("ActionButton(", fromIndex)
            if (markerStart < 0) break
            if (!source.substring(0, markerStart).trimEnd().endsWith("fun")) {
                calls += balancedContent(source, markerStart + "ActionButton".length, '(', ')')
            }
            fromIndex = markerStart + "ActionButton(".length
        }
        return calls
    }

    private fun balancedContent(source: String, openIndex: Int, open: Char, close: Char): String {
        var depth = 0
        var inString = false
        var escaped = false
        for (index in openIndex until source.length) {
            val char = source[index]
            if (inString) {
                when {
                    escaped -> escaped = false
                    char == '\\' -> escaped = true
                    char == '"' -> inString = false
                }
                continue
            }
            when (char) {
                '"' -> inString = true
                open -> depth += 1
                close -> {
                    depth -= 1
                    if (depth == 0) return source.substring(openIndex + 1, index)
                }
            }
        }
        error("Unclosed $open...$close block at index $openIndex")
    }

    private fun namedArgument(arguments: String, name: String): String? {
        val pattern = Regex("^" + Regex.escape(name) + "\\s*=")
        val argument = topLevelArguments(arguments).firstOrNull { pattern.containsMatchIn(it) } ?: return null
        return argument.substringAfter("=", missingDelimiterValue = "").trim()
    }

    private fun topLevelArguments(arguments: String): List<String> {
        val parts = mutableListOf<String>()
        var start = 0
        var parens = 0
        var braces = 0
        var brackets = 0
        var inString = false
        var escaped = false
        for (index in arguments.indices) {
            val char = arguments[index]
            if (inString) {
                if (escaped) escaped = false
                else if (char == '\\') escaped = true
                else if (char == '"') inString = false
                continue
            }
            when (char) {
                '"' -> inString = true
                '(' -> parens += 1
                ')' -> parens -= 1
                '{' -> braces += 1
                '}' -> braces -= 1
                '[' -> brackets += 1
                ']' -> brackets -= 1
                ',' -> if (parens == 0 && braces == 0 && brackets == 0) {
                    parts += arguments.substring(start, index)
                    start = index + 1
                }
            }
        }
        val tail = arguments.substring(start).trim()
        if (tail.isNotEmpty()) parts += tail
        return parts.map { it.trim() }
    }
}
