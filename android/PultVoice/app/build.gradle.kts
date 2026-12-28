plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "ru.pult.voice"
    compileSdk = 34

    defaultConfig {
        applicationId = "ru.pult.voice"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "0.1"
        // Vosk несёт нативные библиотеки; x86 нужен только эмулятору.
        ndk {
            abiFilters += listOf("arm64-v8a", "armeabi-v7a")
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
    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    // Vosk и JNA — строками с @aar, иначе Gradle может подтянуть лишний JNA.
    implementation("com.alphacephei:vosk-android:0.3.75@aar")
    implementation("net.java.dev.jna:jna:5.18.1@aar")
    // Постоянный WebSocket-канал к ESP (телеметрия push и команды).
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    // Детектор речи Silero VAD (ONNX) перед Vosk.
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.20.0")
}
