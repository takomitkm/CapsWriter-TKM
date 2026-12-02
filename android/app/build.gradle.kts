plugins {
    id("com.android.application")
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
    testImplementation("junit:junit:4.13.2")
    // 单元测试跑在 JVM 上：android.jar 里的 org.json 是「未实现」的桩，
    // 直接调用会抛 "Stub!"。引入真实实现供测试期使用；
    // 主源码集仍用 Android 平台自带的 org.json（不打包本依赖）。
    testImplementation("org.json:json:20231013")
}
