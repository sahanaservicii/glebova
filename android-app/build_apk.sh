#!/usr/bin/env bash
# Офлайн-сборка APK «Партфорт Автозапчасти» (WebView-обёртка сайта).
# Требования: JDK, Android SDK в /opt/android-sdk (build-tools 34.0.0, platform android-34),
# qemu-x86_64-static, python3 + Pillow.
set -euo pipefail
cd "$(dirname "$0")"

SDK="${ANDROID_HOME:-/opt/android-sdk}"
BT="$SDK/build-tools/34.0.0"
PLATFORM="$SDK/platforms/android-34/android.jar"
QEMU="qemu-x86_64-static"
OUT="../www/download/partform.apk"

echo "== 1. Ресурсы и манифест =="
rm -rf build
mkdir -p build/gen build/classes build/dex build/assets
"$QEMU" "$BT/aapt2" compile --dir res -o build/res.zip
"$QEMU" "$BT/aapt2" link -o build/base.apk \
  -I "$PLATFORM" --manifest AndroidManifest.xml \
  -A build/assets --java build/gen \
  --min-sdk-version 24 --target-sdk-version 34 \
  build/res.zip

echo "== 2. Java -> dex =="
javac -encoding UTF-8 -source 8 -target 8 -Xlint:-options \
  -classpath "$PLATFORM" -d build/classes \
  $(find java build/gen -name '*.java')
python3 strip_method_parameters.py $(find build/classes -name '*.class')
java -cp "$BT/lib/d8.jar" com.android.tools.r8.D8 \
  --lib "$PLATFORM" --min-api 24 --output build/dex \
  $(find build/classes -name '*.class')
(cd build/dex && zip -q -j ../base.apk classes.dex)

echo "== 3. Подпись (debug keystore, хранится в android-app/keystore) =="
mkdir -p keystore
if [ ! -f keystore/debug.keystore ]; then
  keytool -genkeypair -keystore keystore/debug.keystore -storepass android \
    -keypass android -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=Partform, OU=Domovoy, O=Homelab, L=Moscow, C=RU" >/dev/null 2>&1
fi
"$QEMU" "$BT/zipalign" -f 4 build/base.apk build/aligned.apk
mkdir -p ../www/download
java -jar "$BT/lib/apksigner.jar" sign \
  --ks keystore/debug.keystore --ks-pass pass:android --key-pass pass:android \
  --ks-key-alias androiddebugkey --out "$OUT" build/aligned.apk
java -jar "$BT/lib/apksigner.jar" verify --verbose --print-certs "$OUT" | head -5

echo "== 4. Проверка APK =="
"$QEMU" "$BT/aapt2" dump badging "$OUT" | grep -E "^(package|application-label|launchable-activity|sdkVersion|targetSdkVersion|uses-permission)" || true
unzip -l "$OUT" | grep -E "classes.dex|AndroidManifest" | head -5
ls -lh "$OUT"
sha256sum "$OUT"
echo "OK: $OUT готов"
