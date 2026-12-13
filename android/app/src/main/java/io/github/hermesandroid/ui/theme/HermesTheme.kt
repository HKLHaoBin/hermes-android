package io.github.hermesandroid.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import ui.feice.mochi.theme.MochiColorScheme
import ui.feice.mochi.theme.MochiGlass
import ui.feice.mochi.theme.MochiGlassStyle
import ui.feice.mochi.theme.MochiMaterials
import ui.feice.mochi.theme.MochiMotionScheme
import ui.feice.mochi.theme.MochiScrollEdge
import ui.feice.mochi.theme.MochiTheme
import ui.feice.mochi.theme.MochiTopBarStyle
import ui.feice.mochi.theme.darkColorScheme
import ui.feice.mochi.theme.lightColorScheme
import ui.feice.mochi.theme.mochiGlassMaterials

/** Product-owned Compose entry point. This foundation is not connected to the existing WebView launcher yet. */
@Composable
fun HermesTheme(
    darkTheme: Boolean = isSystemInDarkTheme(),
    reducedTransparency: Boolean = false,
    reducedMotion: Boolean = false,
    content: @Composable () -> Unit,
) {
    val colors = if (darkTheme) HermesColorTokens.Dark else HermesColorTokens.Light
    val tokens = HermesTokens(
        colors = colors,
        surfaces = HermesSurfaceTokens.from(colors),
        motion = HermesMotionTokens.standard(reducedMotion),
    )
    MochiTheme(
        colors = colors.toMochiColorScheme(),
        motionScheme = tokens.motion.toMochiMotionScheme(),
        materials = tokens.surfaces.toMochiMaterials(reducedTransparency),
    ) {
        CompositionLocalProvider(
            LocalHermesTokens provides tokens,
            LocalHermesReducedTransparency provides reducedTransparency,
            content = content,
        )
    }
}

private fun HermesColorTokens.toMochiColorScheme(): MochiColorScheme {
    val generated = if (this == HermesColorTokens.Dark) {
        darkColorScheme(keyColor = accent)
    } else {
        lightColorScheme(keyColor = accent)
    }
    return generated.copy(
        primary = accent,
        onPrimary = onAccent,
        primaryContainer = accentContainer,
        onPrimaryContainer = onAccentContainer,
        background = canvas,
        onBackground = onCanvas,
        surface = surface,
        onSurface = onSurface,
        surfaceVariant = surfaceVariant,
        onSurfaceVariant = onSurfaceVariant,
        surfaceTint = accent,
        outline = outline,
        surfaceContainerLowest = canvas,
        surfaceContainerLow = surface,
        surfaceContainer = surface,
        surfaceContainerHigh = surfaceVariant,
        surfaceContainerHighest = surfaceVariant,
    )
}

private fun HermesMotionTokens.toMochiMotionScheme(): MochiMotionScheme = MochiMotionScheme(
    fastSpatial = control,
    defaultSpatial = page,
    slowSpatial = page,
    fastEffects = fadeIn,
    defaultEffects = fadeIn,
    slowEffects = fadeOut,
)

private fun HermesSurfaceTokens.toMochiMaterials(reducedTransparency: Boolean): MochiMaterials {
    if (reducedTransparency) {
        return MochiMaterials(scrollEdge = MochiScrollEdge.of(MochiTopBarStyle.SolidFade))
    }
    val glassMaterial = MochiGlass(
        style = MochiGlassStyle.Regular,
        tint = glass.tint,
        fallback = glass.fallbackSurface,
    )
    val menuMaterial = MochiGlass(
        style = MochiGlassStyle.Thick,
        tint = glass.tint,
        fallback = glass.fallbackSurface,
    )
    return mochiGlassMaterials(glass = glassMaterial, menu = menuMaterial)
}
