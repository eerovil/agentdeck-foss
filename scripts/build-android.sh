#!/usr/bin/env bash
# Build the AgentDeck Android app (android/, #4860) in a podman container, and
# optionally install it on the phone plugged in over USB.
#
#   scripts/build-android.sh <deck URL> [--install]
#   scripts/build-android.sh <deck URL> --src <android dir> --out <apk> \
#       --version-name <name> --code-out <file>
#
# The second form is what the deploy timer's automatic build runs
# (scripts/android_autobuild.py, #4908): it builds an exported copy of android/
# and writes the APK to the given path. A build never changes the address the
# automatic builds bake in; that is set apart, by
# `scripts/android_autobuild.py set-url <deck URL>`.
#
# The build image (JDK 17, Android SDK, Gradle) is built once from
# android/Containerfile and cached. Gradle's downloads are kept in the podman
# volume `agentdeck-android-gradle`. The signing key is made once in
# ~/.local/share/agentdeck/android/ and never leaves this host: keep it, since
# Android refuses an update signed with another key. The APK lands in
# android/app/build/outputs/apk/release/.
set -euo pipefail

usage() {
  echo "usage: $0 <deck URL> [--install] [--src <android dir>] [--out <apk>]" \
    "[--version-code <n>] [--version-name <name>] [--code-out <file>]" >&2
  exit 2
}
[ $# -ge 1 ] || usage
url=$1
shift
install= src= out= version= version_name= code_out=
while [ $# -gt 0 ]; do
  case $1 in
    --install) install=--install; shift ;;
    --src) [ $# -ge 2 ] || usage; src=$2; shift 2 ;;
    --out) [ $# -ge 2 ] || usage; out=$2; shift 2 ;;
    --version-code) [ $# -ge 2 ] || usage; version=$2; shift 2 ;;
    --version-name) [ $# -ge 2 ] || usage; version_name=$2; shift 2 ;;
    --code-out) [ $# -ge 2 ] || usage; code_out=$2; shift 2 ;;
    *) usage ;;
  esac
done
case $url in
  http://*|https://*) ;;
  *) echo "the deck URL must start with http:// or https://" >&2; exit 2 ;;
esac

repo=$(cd "$(dirname "$0")/.." && pwd)
src=${src:-$repo/android}
image=localhost/agentdeck-android-build:2
keys=${AGENTDECK_ANDROID_KEYS:-$HOME/.local/share/agentdeck/android}
mkdir -p "$keys"
chmod 700 "$keys"

# One build at a time on this host, hand or automatic (review of #4913): each
# picks its version code only once it holds the lock, so a build that finishes
# later always carries the higher code, and the phone takes it as an update.
exec 9>"$keys/build.lock"
flock 9

if ! podman image exists "$image"; then
  podman build -t "$image" -f "$src/Containerfile" "$src"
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

# The version code is minutes since 2026-01-01 UTC, so the newest build always
# installs over the last, whichever branch a hand build came from and whatever
# the automatic build (scripts/android_autobuild.py) made before it (#4908).
# Two builds in one minute still go up by one: the last code is kept beside the key.
if [ -z "$version" ]; then
  version=$(( ($(date +%s) - 1767225600) / 60 ))
  last=$(cat "$keys/last-version-code" 2>/dev/null || echo 0)
  case $last in ''|*[!0-9]*) last=0 ;; esac
  [ "$version" -gt "$last" ] || version=$(( last + 1 ))
fi
echo "$version" > "$keys/last-version-code"
version_name=${version_name:-0.1}
podman run --rm \
  -v "$src:/src:Z" \
  -v "$keys:/keys:Z" \
  -v agentdeck-android-gradle:/root/.gradle \
  -e DECK_URL="$url" -e VERSION_CODE="$version" -e VERSION_NAME="$version_name" \
  "$image" sh -c \
  'gradle --no-daemon -q testReleaseUnitTest assembleRelease -PdeckUrl="$DECK_URL" -PversionCode="$VERSION_CODE" \
     -PversionName="$VERSION_NAME" -Pkeystore=/keys/release.jks -PkeystorePassword="$(cat /keys/password)"'

apk="$src/app/build/outputs/apk/release/app-release.apk"
if [ -n "$out" ]; then
  cp "$apk" "$out"
  apk=$out
fi
if [ -n "$code_out" ]; then
  echo "$version" > "$code_out"
fi
echo "built $apk"
if [ "$install" = "--install" ]; then
  adb install -r "$apk"
fi
