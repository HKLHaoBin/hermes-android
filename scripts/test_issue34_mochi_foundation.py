#!/usr/bin/env python3
"""Static source contracts for Issue #34's Compose/Mochi foundation."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / "android"
APP = ANDROID / "app"
LOCK_PATH = ANDROID / "mochi-compose.lock.json"
APP_GRADLE = APP / "build.gradle.kts"
ROOT_GRADLE = ANDROID / "build.gradle.kts"
MAIN_ACTIVITY = APP / "src/main/java/io/github/hermesandroid/MainActivity.kt"
THEME_DIR = APP / "src/main/java/io/github/hermesandroid/ui/theme"

EXPECTED_COMMIT = "3bd5fc278c352b39f8336f77cfae2333e8012bcf"
EXPECTED_VERSION = "0.3.0"
EXPECTED_COORDINATE = "io.github.feice11:mochi-compose"
EXPECTED_SHA256 = "8dd302477745ba7362a2b626011ccd1e5b472f3bf952a8ed8269e2d838529ec4"


def fail(message: str) -> None:
    raise AssertionError(message)


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        fail(f"{label}: missing {needle!r}")


def main() -> int:
    root_gradle = ROOT_GRADLE.read_text(encoding="utf-8")
    app_gradle = APP_GRADLE.read_text(encoding="utf-8")
    main_activity = MAIN_ACTIVITY.read_text(encoding="utf-8")
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))

    if lock["coordinate"] != EXPECTED_COORDINATE or lock["version"] != EXPECTED_VERSION:
        fail("Mochi dependency coordinate/version is not the reviewed release")
    if lock["commit"] != EXPECTED_COMMIT:
        fail("Mochi source commit is not the reviewed v0.3.0 commit")
    if lock["license"] != "Apache-2.0":
        fail("Mochi license is not recorded as Apache-2.0")
    if lock["artifact"]["sha256"] != EXPECTED_SHA256:
        fail("Mochi artifact checksum is not the reviewed Maven Central checksum")
    if not re.fullmatch(r"[0-9a-f]{40}", lock["commit"]):
        fail("Mochi commit must be a lowercase 40-character SHA-1")
    if not re.fullmatch(r"[0-9a-f]{64}", lock["artifact"]["sha256"]):
        fail("Mochi artifact checksum must be a lowercase 64-character SHA-256")

    require(root_gradle, 'id("org.jetbrains.kotlin.android") version "2.3.0" apply false', "root Gradle")
    require(app_gradle, 'id("org.jetbrains.kotlin.plugin.compose")', "app plugins")
    require(app_gradle, "compileSdk = 36", "app Android configuration")
    require(app_gradle, "compose = true", "app Compose configuration")
    require(app_gradle, 'implementation(platform("androidx.compose:compose-bom:2025.04.01"))', "Compose BOM")
    require(app_gradle, 'val mochiDependency = "io.github.feice11:mochi-compose:0.3.0"', "Mochi dependency")
    require(app_gradle, "val mochiLockFile = rootProject.file(\"mochi-compose.lock.json\")", "Mochi lock input")
    require(app_gradle, "MessageDigest.getInstance(\"SHA-256\")", "Mochi digest enforcement")
    require(app_gradle, 'configurations.named("releaseRuntimeClasspath")', "Mochi resolved configuration")
    require(app_gradle, "resolvedConfiguration.resolvedArtifacts", "Mochi resolved artifact check")
    require(app_gradle, "implementation(mochiDependency)", "Mochi dependency wiring")
    require(app_gradle, "artifact.readBytes()", "Mochi artifact digest input")
    require(app_gradle, "digest == lockedMochiSha256", "Mochi digest comparison")
    require(app_gradle, 'tasks.named("check")', "Mochi verification lifecycle")
    require(app_gradle, 'tasks.named("preBuild")', "Mochi build enforcement lifecycle")
    require(app_gradle, "dependsOn(verifyMochiComposeArtifact)", "Mochi verification lifecycle")
    require(app_gradle, 'implementation("androidx.compose.animation:animation-core")', "Compose animation dependency")

    theme_text = "\n".join(path.read_text(encoding="utf-8") for path in sorted(THEME_DIR.glob("*.kt")))
    for needle in (
        "package io.github.hermesandroid.ui.theme",
        "fun HermesTheme(",
        "MochiTheme(",
        "HermesGlassTokens",
        "fallbackSurface",
        "HermesRadii",
        "HermesSpacing",
        "HermesMotionTokens",
        "LocalHermesReducedTransparency",
        "reducedTransparency: Boolean",
        "colors.toMochiColorScheme(reducedTransparency)",
        "val opaqueSurface = if (reducedTransparency) glass.fallbackSurface else surface",
        "val opaqueContent = if (reducedTransparency) glass.fallbackContent else onSurface",
        "surface = opaqueSurface",
        "onSurface = opaqueContent",
        "import ui.feice.mochi.anim.MochiMotion",
        "val immediate = snap<Float>()",
        "menu = MochiMotion(",
        "openSpatial = immediate",
        "val opaqueMaterial = MochiGlass(",
        "tint = glass.fallbackSurface",
        "fallback = glass.fallbackSurface",
        "bar = opaqueMaterial",
        "control = opaqueMaterial",
        "menu = opaqueMenuMaterial",
        "scrollEdge = null",
        "mochiGlassMaterials",
    ):
        require(theme_text, needle, "theme source")

    for needle in (
        "class MainActivity : ComponentActivity()",
        "private lateinit var web: WebView",
        "setContentView(",
        "AssetServer",
        "WebViewCompat",
    ):
        require(main_activity, needle, "existing WebView launcher")

    forbidden_in_foundation = re.compile(
        r"chat screen|model picker|sidebar|attachment upload|dashboard route|gateway protocol|runtime protocol",
        re.IGNORECASE,
    )
    if forbidden_in_foundation.search(theme_text):
        fail("foundation theme contains an excluded future feature")

    print(
        "ISSUE34_STATIC_OK "
        f"coordinate={EXPECTED_COORDINATE} version={EXPECTED_VERSION} commit={EXPECTED_COMMIT}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, OSError, KeyError, json.JSONDecodeError) as exc:
        print(f"ISSUE34_STATIC_FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
