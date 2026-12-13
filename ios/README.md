# Earnie for iPhone

A small SwiftUI app that shows what Earnie is doing. It only reads, through the [app API](../docs/dev/app-api.md); it cannot change settings or control devices. iOS 18 or later, no third-party packages.

| Screen | Content |
|--------|---------|
| Now | Battery, power, running devices, price, savings (refreshed every minute while open) |
| Plan | Expected cost and savings; price, power and battery per quarter hour |
| History | The same charts for a past day |
| Settings | Server address and token |

The last summary and plan stay on the phone and are shown with a notice while Earnie is out of reach. The token is stored in the iOS Keychain.

## Server

The Earnie server must run a version with `/api/v1`, with `EARNIE_API_TOKEN` set ([Betrieb](../docs/einrichtung/betrieb.md#app-schnittstelle-nur-lesen), German).

## Install on an iPhone

1. Open `ios/Earnie.xcodeproj` in Xcode and sign in with your Apple ID (Xcode → Settings → Apple Accounts).
2. Target **Earnie** → **Signing & Capabilities**: choose your team. If the bundle identifier is taken, change it to one of your own.
3. Connect the iPhone, select it as the destination and press Run. iOS asks once to turn on Developer Mode (Settings → Privacy & Security) and to trust the developer (Settings → General → VPN & Device Management).
4. In the app, open **Settings**, enter the address (for example `192.168.1.20`; port 8541 is added) and the token, then tap **Save and test**. Allow access to the local network when iOS asks.

With a free Apple ID the app has to be installed again every 7 days; a paid developer account avoids that.

Away from home, connect the VPN first. Use an address that works both at home and through the VPN, so it never has to be changed. Plain `http` is not encrypted: never forward the port to the internet.

## Build check without signing

```bash
xcodebuild -project ios/Earnie.xcodeproj -scheme Earnie -destination "generic/platform=iOS" CODE_SIGNING_ALLOWED=NO build
```
