#!/usr/bin/env bash
# Build the AgentDeck Android app (android/, #4860) in a podman container, and
# optionally install it on the phone plugged in over USB.
#
#   scripts/build-android.sh <deck URL> [--install]
#
# The build image (JDK 17, Android SDK, Gradle) is built once from
# android/Containerfile and cached. Gradle's downloads are kept in the podman
# volume `agentdeck-android-gradle`. The signing key is made once in
# ~/.local/share/agentdeck/android/ and never leaves this host: keep it, since
# Android refuses an update signed with another key. The APK lands in
# android/app/build/outputs/apk/release/.
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "usage: $0 <deck URL> [--install]" >&2
  exit 2
fi
url=$1
install=${2:-}
case $url in
  http://*|https://*) ;;
  *) echo "the deck URL must start with http:// or https://" >&2; exit 2 ;;
esac

repo=$(cd "$(dirname "$0")/.." && pwd)
image=localhost/agentdeck-android-build:2
keys=${AGENTDECK_ANDROID_KEYS:-$HOME/.local/share/agentdeck/android}
mkdir -p "$keys"
chmod 700 "$keys"

if ! podman image exists "$image"; then
  podman build -t "$image" -f "$repo/android/Containerfile" "$repo/android"
fi

if [ ! -f "$keys/password" ]; then
  (umask 077; head -c 24 /dev/urandom | base64 | tr -d '/+=' > "$keys/password")
fi
if [ ! -f "$keys/release.jks" ]; then
  podman run --rm -v "$keys:/keys:Z" "$image" sh -c \
    'keytool -genkeypair -keystore /keys/release.jks -alias agentdeck -keyalg RSA -keysize 2048 \
       -validity 10000 -storepass "$(cat /keys/password)" -keypass "$(cat /keys/password)" \
       -dname "CN=AgentDeck"'
fi

# The version code grows with the commit count, so each build installs over the last.
version=$(git -C "$repo" rev-list --count HEAD)
podman run --rm \
  -v "$repo/android:/src:Z" \
  -v "$keys:/keys:Z" \
  -v agentdeck-android-gradle:/root/.gradle \
  -e DECK_URL="$url" -e VERSION_CODE="$version" \
  "$image" sh -c \
  'gradle --no-daemon -q testReleaseUnitTest assembleRelease -PdeckUrl="$DECK_URL" -PversionCode="$VERSION_CODE" \
     -Pkeystore=/keys/release.jks -PkeystorePassword="$(cat /keys/password)"'

apk="$repo/android/app/build/outputs/apk/release/app-release.apk"
echo "built $apk"
if [ "$install" = "--install" ]; then
  adb install -r "$apk"
fi
