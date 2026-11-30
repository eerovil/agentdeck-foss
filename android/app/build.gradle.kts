// The AgentDeck Android app (#4860): the deck's own web UI in a WebView, kept
// alive by a foreground service so reopening it does not reload the page, and so
// voice mode keeps its microphone with the screen off. Built by
// scripts/build-android.sh; see android/README.md.
plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// The deck's address, set at build time; the app can change it later.
val deckUrl: String = (findProperty("deckUrl") as String?) ?: "http://127.0.0.1:8000/"
val keystore: String? = findProperty("keystore") as String?

android {
    namespace = "net.agentdeck.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "net.agentdeck.app"
        minSdk = 26
        targetSdk = 35
        versionCode = ((findProperty("versionCode") as String?) ?: "1").toInt()
        versionName = (findProperty("versionName") as String?) ?: "0.1"
        buildConfigField("String", "DECK_URL", "\"" + deckUrl.replace("\"", "") + "\"")
    }

    signingConfigs {
        if (keystore != null) {
            create("deck") {
                storeFile = file(keystore)
                storePassword = findProperty("keystorePassword") as String
                keyAlias = "agentdeck"
                keyPassword = findProperty("keystorePassword") as String
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            if (keystore != null) signingConfig = signingConfigs.getByName("deck")
        }
    }

    buildFeatures {
        buildConfig = true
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
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.activity:activity-ktx:1.9.3")
    testImplementation("junit:junit:4.13.2")
}
