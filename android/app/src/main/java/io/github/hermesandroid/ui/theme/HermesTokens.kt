package io.github.hermesandroid.ui.theme

import androidx.compose.animation.core.FiniteAnimationSpec
import androidx.compose.animation.core.snap
import androidx.compose.animation.core.spring
import androidx.compose.animation.core.tween
import androidx.compose.runtime.Immutable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

/** Product-owned liquid-glass colors, including the opaque fallback used when transparency is reduced. */
@Immutable
data class HermesGlassTokens(
    val tint: Color,
    val content: Color,
    val border: Color,
    val highlight: Color,
    val fallbackSurface: Color,
    val fallbackContent: Color,
)

/** Product palette used by the Compose foundation; Mochi receives a mapped copy at the theme boundary. */
@Immutable
data class HermesColorTokens(
    val accent: Color,
    val onAccent: Color,
    val accentContainer: Color,
    val onAccentContainer: Color,
    val canvas: Color,
    val onCanvas: Color,
    val surface: Color,
    val onSurface: Color,
    val surfaceVariant: Color,
    val onSurfaceVariant: Color,
    val outline: Color,
    val error: Color,
    val onError: Color,
    val errorContainer: Color,
    val onErrorContainer: Color,
    val glass: HermesGlassTokens,
) {
    companion object {
        /** Warm ivory canvas retained from the existing WebView launcher surface. */
        val Light = HermesColorTokens(
            accent = Color(0xFF2B6A5A),
            onAccent = Color.White,
            accentContainer = Color(0xFFB5E8D2),
            onAccentContainer = Color(0xFF002117),
            canvas = Color(0xFFF5F4EF),
            onCanvas = Color(0xFF1A1C1A),
            surface = Color(0xFFFDFCF8),
            onSurface = Color(0xFF1A1C1A),
            surfaceVariant = Color(0xFFE1E8E1),
            onSurfaceVariant = Color(0xFF5C625D),
            outline = Color(0xFF7A817B),
            error = Color(0xFFBA1A1A),
            onError = Color.White,
            errorContainer = Color(0xFFF9DEDC),
            onErrorContainer = Color(0xFF410E0B),
            glass = HermesGlassTokens(
                tint = Color(0xFFF7FBF7).copy(alpha = 0.18f),
                content = Color(0xFF17201B),
                border = Color.White.copy(alpha = 0.42f),
                highlight = Color.White.copy(alpha = 0.78f),
                fallbackSurface = Color(0xFFE8EEE9),
                fallbackContent = Color(0xFF17201B),
            ),
        )

        /** Dark palette keeps the same accent family while making the solid glass fallback explicit. */
        val Dark = HermesColorTokens(
            accent = Color(0xFFA3D8C2),
            onAccent = Color(0xFF07382C),
            accentContainer = Color(0xFF14513F),
            onAccentContainer = Color(0xFFBDEED8),
            canvas = Color(0xFF111412),
            onCanvas = Color(0xFFE4EAE5),
            surface = Color(0xFF181D1A),
            onSurface = Color(0xFFE4EAE5),
            surfaceVariant = Color(0xFF27312B),
            onSurfaceVariant = Color(0xFFB5C0B8),
            outline = Color(0xFF89968D),
            error = Color(0xFFFFB4AB),
            onError = Color(0xFF690005),
            errorContainer = Color(0xFF410E0B),
            onErrorContainer = Color(0xFFF9DEDC),
            glass = HermesGlassTokens(
                tint = Color(0xFF9BCDB5).copy(alpha = 0.14f),
                content = Color(0xFFF3FAF5),
                border = Color.White.copy(alpha = 0.20f),
                highlight = Color.White.copy(alpha = 0.30f),
                fallbackSurface = Color(0xFF26302B),
                fallbackContent = Color(0xFFE4EAE5),
            ),
        )
    }
}

/** Shared spacing tokens for the future native surfaces. */
object HermesSpacing {
    val Hairline: Dp = 1.dp
    val XSmall: Dp = 4.dp
    val Small: Dp = 8.dp
    val Medium: Dp = 12.dp
    val Large: Dp = 16.dp
    val ExtraLarge: Dp = 24.dp
    val Section: Dp = 28.dp
    val Stage: Dp = 36.dp
}

/** Shared continuous-corner radius tokens. */
object HermesRadii {
    val Small: Dp = 8.dp
    val Medium: Dp = 12.dp
    val Large: Dp = 16.dp
    val Panel: Dp = 28.dp
    val Floating: Dp = 32.dp
    val Capsule: Dp = 999.dp
}

/** Surface roles are separate from colors so a solid fallback is available without a page-level branch. */
@Immutable
data class HermesSurfaceTokens(
    val canvas: Color,
    val base: Color,
    val elevated: Color,
    val glass: HermesGlassTokens,
    val glassFallback: Color,
) {
    companion object {
        fun from(colors: HermesColorTokens): HermesSurfaceTokens = HermesSurfaceTokens(
            canvas = colors.canvas,
            base = colors.surface,
            elevated = colors.surfaceVariant,
            glass = colors.glass,
            glassFallback = colors.glass.fallbackSurface,
        )
    }

    fun surfaceFor(reducedTransparency: Boolean): Color =
        if (reducedTransparency) glassFallback else base
}

/** Product motion tiers; reduced motion resolves every transition to an immediate spec. */
data class HermesMotionTokens(
    val page: FiniteAnimationSpec<Float>,
    val control: FiniteAnimationSpec<Float>,
    val fadeIn: FiniteAnimationSpec<Float>,
    val fadeOut: FiniteAnimationSpec<Float>,
    val reducedMotion: Boolean,
) {
    companion object {
        fun standard(reducedMotion: Boolean = false): HermesMotionTokens {
            val immediate: FiniteAnimationSpec<Float> = snap()
            return HermesMotionTokens(
                page = if (reducedMotion) immediate else spring(dampingRatio = 0.86f, stiffness = 420f),
                control = if (reducedMotion) immediate else spring(dampingRatio = 0.80f, stiffness = 700f),
                fadeIn = if (reducedMotion) immediate else tween(durationMillis = 150),
                fadeOut = if (reducedMotion) immediate else tween(durationMillis = 120),
                reducedMotion = reducedMotion,
            )
        }
    }
}

/** All product-owned foundation tokens supplied by [HermesTheme]. */
data class HermesTokens(
    val colors: HermesColorTokens,
    val surfaces: HermesSurfaceTokens,
    val motion: HermesMotionTokens,
)

private val DefaultHermesTokens = HermesTokens(
    colors = HermesColorTokens.Light,
    surfaces = HermesSurfaceTokens.from(HermesColorTokens.Light),
    motion = HermesMotionTokens.standard(),
)

/** Product token access for future Compose-native screens. */
val LocalHermesTokens = staticCompositionLocalOf { DefaultHermesTokens }

/** Whether the product is using opaque surfaces instead of liquid-glass transparency. */
val LocalHermesReducedTransparency = staticCompositionLocalOf { false }
