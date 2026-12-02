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
}
