import java.io.File
import java.io.InputStream
import java.net.URI
import java.security.MessageDigest

plugins {
    id("com.android.application")
}

// sherpa-onnx 官方 AAR 固定版本；AAR 不进 git（50 MiB），首次构建按 SHA256 校验后下载到 app/libs。
val sherpaOnnxVersion = "1.13.8"
val sherpaOnnxSha256 = "633c24321e06b1fe79feafa03ea16cbc0f8a286641e2da3559bac91bdb13bd96"
val sherpaAar = layout.projectDirectory.file("libs/sherpa-onnx-$sherpaOnnxVersion.aar")

fun sha256Of(file: File): String {
    val digest = MessageDigest.getInstance("SHA-256")
    file.inputStream().use { input ->
        val buffer = ByteArray(64 * 1024)
        while (true) {
            val read = input.read(buffer)
            if (read < 0) break
            digest.update(buffer, 0, read)
        }
    }
    return digest.digest().joinToString("") { "%02x".format(it) }
}

val fetchSherpaAar by tasks.registering {
    group = "build setup"
    description = "Download and SHA256-verify sherpa-onnx AAR $sherpaOnnxVersion"
    outputs.file(sherpaAar)
    // 每次构建都重新校验 50 MiB AAR 的哈希，避免本地 AAR 被替换后静默跳过校验。
    outputs.upToDateWhen { false }
    doLast {
        val target = sherpaAar.asFile
        if (target.isFile && sha256Of(target) == sherpaOnnxSha256) {
            return@doLast
        }
        val overridePath = project.findProperty("sherpaAar") as String?
        val temp = File(target.parentFile, target.name + ".part")
        target.parentFile.mkdirs()
        if (overridePath != null) {
            File(overridePath).copyTo(temp, overwrite = true)
        } else {
            val url = URI(
                "https://github.com/k2-fsa/sherpa-onnx/releases/download/v$sherpaOnnxVersion/" +
                    "sherpa-onnx-$sherpaOnnxVersion.aar"
            ).toURL()
            val connection = url.openConnection()
            connection.connectTimeout = 30_000
            connection.readTimeout = 300_000
            val input: InputStream = connection.getInputStream()
            input.use { source ->
                temp.outputStream().use { output -> source.copyTo(output) }
            }
        }
        val actual = sha256Of(temp)
        if (actual != sherpaOnnxSha256) {
            temp.delete()
            throw GradleException("sherpa-onnx AAR SHA256 mismatch: expected $sherpaOnnxSha256, got $actual")
        }
        if (!temp.renameTo(target)) {
            temp.copyTo(target, overwrite = true)
            temp.delete()
        }
    }
}

tasks.named("preBuild") {
    dependsOn(fetchSherpaAar)
}

// 有 flavor 后 AGP 生成的是 testOfflineDebugUnitTest / testLanDebugUnitTest；
// 保留不带 flavor 的稳定入口给 CI 和本地脚本。
tasks.register("testDebugUnitTest") {
    group = "verification"
    description = "Run unit tests for all debug product flavors"
    dependsOn("testOfflineDebugUnitTest", "testLanDebugUnitTest")
}

android {
    namespace = "com.capswriter.tkm.ime"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.capswriter.tkm.ime"
        minSdk = 29
        targetSdk = 34
        versionCode = 1
        versionName = "0.1-d1"
    }

    flavorDimensions += "backend"
    productFlavors {
        // 端侧离线识别：无 INTERNET 权限（src/offline/AndroidManifest.xml 显式移除）。
        create("offline") {
            dimension = "backend"
        }
        // D2 LAN v2 预留：只声明 INTERNET，代码路径后续批次接入。
        create("lan") {
            dimension = "backend"
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    // sherpa-onnx AAR 是 Kotlin 编译产物，Java 工程需要显式带 kotlin-stdlib 运行时。
    implementation("org.jetbrains.kotlin:kotlin-stdlib:1.9.24")
    implementation(files(sherpaAar))

    testImplementation("junit:junit:4.13.2")
    // 单测在 JVM 上跑，Android 自带的 org.json 只是 stub；测试时用真实实现。
    // （主源码集仍用 Android 平台自带的 org.json，不打包本依赖。）
    testImplementation("org.json:json:20240303")
}
