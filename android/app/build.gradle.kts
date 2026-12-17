import java.security.MessageDigest

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// CI passes these; local builds fall back to sane defaults.
val appVersionCode = (System.getenv("HERMES_ANDROID_VERSION_CODE") ?: "1").toInt()
val appVersionName = System.getenv("HERMES_ANDROID_VERSION_NAME") ?: "0.1.0-dev"

val keystoreFile = System.getenv("HERMES_ANDROID_KEYSTORE")?.let { file(it) }
val hasReleaseKey = keystoreFile?.exists() == true

val mochiDependency = "io.github.feice11:mochi-compose:0.3.0"
val mochiLockFile = rootProject.file("mochi-compose.lock.json")
val mochiLockText = mochiLockFile.readText()

fun lockedMochiValue(name: String): String =
    Regex("\\\"$name\\\"\\s*:\\s*\\\"([^\\\"]+)\\\"")
        .find(mochiLockText)?.groupValues?.get(1)
        ?: error("Mochi lock is missing $name")

val lockedMochiCoordinate = lockedMochiValue("coordinate")
val lockedMochiVersion = lockedMochiValue("version")
val lockedMochiSha256 = lockedMochiValue("sha256")
check("$lockedMochiCoordinate:$lockedMochiVersion" == mochiDependency) {
    "Mochi dependency does not match mochi-compose.lock.json"
}

android {
    namespace = "io.github.hermesandroid"
    compileSdk = 36

    defaultConfig {
        applicationId = "io.github.hkhaobin.hermeswebui"
        // The upstream runtime targets Android API 24 (android_24_arm64_v8a wheels).
        minSdk = 24
        // Deliberately 28, like Termux: from API 29 on, Android forbids executing
        // files from an app's writable data directory, which is exactly where the
        // bundled Python/Node runtime lives. This build is meant for sideloading.
        targetSdk = 28
        versionCode = appVersionCode
        versionName = appVersionName
        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    signingConfigs {
        // v1 (JAR) signing is off by default for minSdk >= 24, but several vendor
        // installers (e.g. ColorOS/HyperOS scanners) reject APKs without META-INF
        // signature files ("安装包没有签名文件"). Sign with every scheme.
        getByName("debug") {
            enableV1Signing = true
            enableV2Signing = true
            enableV3Signing = true
        }
        if (hasReleaseKey) {
            create("release") {
                storeFile = keystoreFile
                storeType = "PKCS12"
                storePassword = System.getenv("HERMES_ANDROID_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("HERMES_ANDROID_KEY_ALIAS")
                keyPassword = System.getenv("HERMES_ANDROID_KEY_PASSWORD")
                enableV1Signing = true
                enableV2Signing = true
                enableV3Signing = true
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release")
        }
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlin {
        compilerOptions {
            jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
        }
    }

    buildFeatures {
        buildConfig = true
        compose = true
    }

    androidResources {
        // payload.zip is already deflated; storing it avoids a second pass and lets
        // the installer stream it straight out of the APK.
        noCompress += listOf("zip")
    }

    lint {
        // targetSdk 28 is intentional (see above).
        disable += listOf("ExpiredTargetSdkVersion", "OldTargetApi")
        checkReleaseBuilds = false
        abortOnError = false
    }
}

dependencies {
    implementation("androidx.activity:activity-compose:1.10.1")
    implementation(platform("androidx.compose:compose-bom:2025.04.01"))
    implementation("androidx.compose.animation:animation-core")
    implementation("androidx.compose.foundation:foundation")
    implementation("androidx.compose.runtime:runtime")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-graphics")
    implementation(mochiDependency)
    implementation("androidx.webkit:webkit:1.12.1")
    testImplementation("junit:junit:4.13.2")
}

val verifyMochiComposeArtifact = tasks.register("verifyMochiComposeArtifact") {
    group = "verification"
    description = "Verify the resolved Mochi Compose AAR against the reviewed lock digest."
    val runtimeClasspath = configurations.named("releaseRuntimeClasspath")
    inputs.file(mochiLockFile)
    inputs.files(runtimeClasspath)
    doLast {
        val matchingArtifacts = runtimeClasspath.get().resolvedConfiguration.resolvedArtifacts.filter { artifact ->
            val id = artifact.moduleVersion.id
            "${id.group}:${id.name}:${id.version}" == mochiDependency
        }
        check(matchingArtifacts.size == 1) {
            "Expected exactly one resolved Mochi AAR for $mochiDependency, found ${matchingArtifacts.size}"
        }
        val artifact = matchingArtifacts.single().file
        check(artifact.name.endsWith(".aar")) { "Resolved Mochi artifact is not an AAR: ${artifact.name}" }
        val digest = MessageDigest.getInstance("SHA-256").digest(artifact.readBytes())
            .joinToString("") { byte -> "%02x".format(byte.toInt() and 0xff) }
        check(digest == lockedMochiSha256) {
            "Mochi AAR SHA-256 mismatch: expected $lockedMochiSha256, got $digest"
        }
    }
}

tasks.named("preBuild") {
    dependsOn(verifyMochiComposeArtifact)
}

tasks.named("check") {
    dependsOn(verifyMochiComposeArtifact)
}
