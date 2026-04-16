# Android Play Store Wrapper (TWA) Setup

This project is now prepared as a PWA base for Android wrapping.

## 1) Prerequisites

- Domain with HTTPS (required), e.g. `https://your-domain.com`
- App reachable publicly (not localhost)
- Java 17+
- Android Studio + Android SDK
- Node.js 18+

## 2) Verify PWA is working

- Open `https://your-domain.com/login` on mobile Chrome.
- Confirm manifest loads: `https://your-domain.com/static/manifest.webmanifest`
- Confirm service worker loads: `https://your-domain.com/service-worker.js`
- Confirm app is installable from browser.

## 3) Generate Android wrapper with Bubblewrap

Install Bubblewrap globally:

```bash
npm install -g @bubblewrap/cli
```

Initialize project (run in a new folder, not inside backend code folder):

```bash
bubblewrap init --manifest https://your-domain.com/static/manifest.webmanifest
```

Recommended answers:

- `applicationId`: `com.yourcompany.attendance`
- `host`: `your-domain.com`
- `launcherName`: `Attendance`
- `startUrl`: `https://your-domain.com/login`
- `display`: `standalone`
- `themeColor`: `#5f0fff`

Build Android App Bundle:

```bash
bubblewrap build
```

Output will include `.aab` for Play Store upload.

## 4) Digital Asset Links (required for TWA)

Generate SHA256 fingerprint from your signing keystore and create:

- `https://your-domain.com/.well-known/assetlinks.json`

Example:

```json
[
  {
    "relation": ["delegate_permission/common.handle_all_urls"],
    "target": {
      "namespace": "android_app",
      "package_name": "com.yourcompany.attendance",
      "sha256_cert_fingerprints": [
        "AA:BB:CC:...:ZZ"
      ]
    }
  }
]
```

Without this file, Android may open Chrome UI instead of full Trusted Web Activity mode.

## 5) Play Store submission checklist

- Privacy Policy URL
- Target SDK as per latest Play policy
- App icon + feature graphic + screenshots
- Test internal track first
- Upload `.aab` and complete content rating/forms

## Notes for this project

- PWA files added:
  - `static/manifest.webmanifest`
  - `static/service-worker.js`
  - `static/pwa.js`
  - `static/icons/icon-192.svg`
  - `static/icons/icon-512.svg`
- Root service worker route added in `main.py`:
  - `GET /service-worker.js`

