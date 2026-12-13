package io.github.hermesandroid.ui.theme

import androidx.compose.animation.core.snap
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import ui.feice.mochi.anim.MochiMotion
import ui.feice.mochi.theme.MochiColorScheme
import ui.feice.mochi.theme.MochiGlass
import ui.feice.mochi.theme.MochiGlassStyle
import ui.feice.mochi.theme.MochiMaterials
import ui.feice.mochi.theme.MochiMotionScheme
import ui.feice.mochi.theme.MochiTheme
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
        colors = colors.toMochiColorScheme(reducedTransparency),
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

private fun HermesColorTokens.toMochiColorScheme(reducedTransparency: Boolean): MochiColorScheme {
    val generated = if (this == HermesColorTokens.Dark) {
        darkColorScheme(keyColor = accent)
    } else {
        lightColorScheme(keyColor = accent)
    }
    val opaqueSurface = if (reducedTransparency) glass.fallbackSurface else surface
    val opaqueContent = if (reducedTransparency) glass.fallbackContent else onSurface
    return generated.copy(
        primary = accent,
        onPrimary = onAccent,
        primaryContainer = accentContainer,
        onPrimaryContainer = onAccentContainer,
        background = canvas,
        onBackground = onCanvas,
        surface = opaqueSurface,
        onSurface = opaqueContent,
        surfaceVariant = surfaceVariant,
        onSurfaceVariant = onSurfaceVariant,
        surfaceTint = accent,
        outline = outline,
        surfaceContainerLowest = opaqueSurface,
        surfaceContainerLow = opaqueSurface,
        surfaceContainer = opaqueSurface,
        surfaceContainerHigh = opaqueSurface,
        surfaceContainerHighest = opaqueSurface,
    )
}

private fun HermesMotionTokens.toMochiMotionScheme(): MochiMotionScheme {
    val scheme = MochiMotionScheme(
        fastSpatial = control,
        defaultSpatial = page,
        slowSpatial = page,
        fastEffects = fadeIn,
        defaultEffects = fadeIn,
        slowEffects = fadeOut,
    )
    if (!reducedMotion) return scheme
    val immediate = snap<Float>()
    return scheme.copy(
        menu = MochiMotion(
            name = "Hermes reduced-motion menu",
            openSpatial = immediate,
            closeSpatial = immediate,
            openEffects = immediate,
            closeEffects = immediate,
            contentAt = 0f,
        ),
    )
}

private fun HermesSurfaceTokens.toMochiMaterials(reducedTransparency: Boolean): MochiMaterials {
    if (reducedTransparency) {
        val opaqueMaterial = MochiGlass(
            tint = glass.fallbackSurface,
            adaptive = false,
            fallback = glass.fallbackSurface,
        )
        val opaqueMenuMaterial = opaqueMaterial.copy(style = MochiGlassStyle.Thick)
        return MochiMaterials(
            bar = opaqueMaterial,
            scrollEdge = null,
            control = opaqueMaterial,
            menu = opaqueMenuMaterial,
            alert = opaqueMenuMaterial,
            sheet = opaqueMaterial,
        )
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
