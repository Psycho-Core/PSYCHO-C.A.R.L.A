# Phone app (Android)

The assistant keeps running **on your PC**. The Android app is a thin window onto it: you chat with
her from the phone, see what is waiting for your OK (safe mode), and she does the work on the PC
with the models that are already installed there. Nothing heavy runs on the phone.

> **Status:** the server side is tested (automated tests, and checked in a real browser at phone
> size). The APK is built and checked by GitHub Actions (valid signature, only the Internet
> permission), but it has **not been run on a real phone yet**. Voice is not in this version.

## 1. Switch it on (PC)

Off by default. In the HUD press **Phone**, tick **Let my phone connect to this PC**, then restart
C.A.R.L.A. (the address she listens on changes). Or put `phone_access = true` under `[server]` in
`psycho_carla.toml`.

What that does:

- she listens on your **home network** as well as on the PC itself;
- **every request needs a secret key** (made for you, kept in `phone_key.txt` in her home folder);
- the PC itself still needs no key, so the desktop window works as before;
- a wrong key five times locks that address out for a minute.

It never opens anything to the internet.

## 2. Install the app (phone)

Download `PsychoCARLA-android.apk` from the project's **Releases** page, open it, and allow
installs from your browser / files app when Android asks. Needs Android 8 or newer.

## 3. Pair

In the HUD **Phone** panel scan the **QR code** with the phone's camera - it opens the app already
filled in. If your camera only offers to copy the text, use **Copy link** on the PC, send it to the
phone and press **Paste pairing link** in the app. Or type the address (`http://192.168.x.x:8787`)
and the key by hand.

## 4. Away from home

Do **not** forward a port on your router. Install a private network such as
[Tailscale](https://tailscale.com) (free for personal use) on the PC and on the phone, then
pair using the PC's Tailscale address (`100.x.y.z`, shown in the Phone panel). Traffic between the
two is encrypted by the VPN. The PC has to be on and C.A.R.L.A. running.

## What the phone page does

- chat (the history stays on the phone; she remembers on the PC as usual);
- **Approvals**: a badge appears when an agent wants to run a risky tool - Allow or Deny;
- menu: open the full console, **switch models automatically** on/off, free the PC's memory,
  clear this chat, sign out, unpair.

A long answer from a big model on a CPU can take minutes; the page shows a timer and waits up to
20 minutes. (Streaming word by word is not built yet.)

## Safety - read this

Whoever holds the key can use C.A.R.L.A. **the way you do**, including approving tools on the PC.
Treat it like a password:

- **New key** (Phone panel) signs every phone out at once; pair again afterwards.
- If you set your own key (`[server] api_key` or `PSYCHO_CARLA_API_KEY`) it is used instead and
  can only be changed there.
- Lost phone: press **New key** on the PC.
- The key is stored on the phone in the app's private storage (not in backups). It is not
  hardware-encrypted.
- The connection is plain `http` on your network or inside the VPN; do not use it over a public
  Wi-Fi without the VPN.

## Building the APK yourself

The project is `android/` (plain Java, no libraries). The **Build Android app** workflow builds it:
from the Actions tab run it with a release tag to attach the APK to that release.

Without any setup it signs each build with a throw-away key, so installing a *newer* build needs the
old app uninstalled first (you pair again). To keep one key forever, make it once and store it as
four repository secrets:

```bash
keytool -genkeypair -keystore carla.keystore -alias carla -keyalg RSA -keysize 3072 -validity 10000
base64 -w0 carla.keystore          # -> secret ANDROID_KEYSTORE_BASE64
# also add: ANDROID_KEYSTORE_PASSWORD, ANDROID_KEY_ALIAS (carla), ANDROID_KEY_PASSWORD
```

Keep the keystore file somewhere safe; losing it means a new signature again.

Locally: install JDK 17 and the Android SDK (platform 34), then `cd android && ./gradlew assembleRelease`.

## Automatic model switching (off by default)

Separate from the phone, same menu. See [MODELS.md](MODELS.md#automatic-model-switching).
