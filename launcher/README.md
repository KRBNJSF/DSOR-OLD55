# DSOR Launcher

Windows 64-bit native Rust launcher for DSOR realms. Supports signing in, creating an account, changing passwords, remembering sessions, checking server connectivity, and launching the game client. A single language selection applies to both the launcher UI and the game client. Supported languages: Arabic, Bulgarian, Czech, German, Greek, English, Spanish, Persian, French, Hungarian, Italian, Korean, Polish, Portuguese, Romanian, Russian, Slovak, Turkish, Traditional Chinese, and Simplified Chinese.

## Running

Open `release/v2.0.0/DSORLauncher.exe`. The launcher ships as a single executable and uses the Microsoft Edge WebView2 Runtime installed on Windows. The game client is installed separately. In Settings, configure the account server URL and select `dro_client64.exe` inside your unpacked client folder.

On first launch, the launcher looks for existing connection and language settings in the same project or adjacent client directories (`launcher-client.json` and client executables). Passwords and legacy launcher sessions are not imported. Settings are stored on Windows under `%APPDATA%\DSOR Launcher`. When "Remember session" is enabled, session data is encrypted with Windows DPAPI (`CryptProtectData`).

Before starting the game, if `%TEMP%\DSOClient\settings.xml` does not exist, it is created from `game-settings.xml`. If it already exists, only the `newEquipmentNotifications` attribute inside `Gameplay` is updated to `false`. If the selected client folder also contains a `settings.xml`, its `Gameplay` setting is updated too.

## Source and Building

Run `native/build-release.bat` to build `native/target/x86_64-pc-windows-msvc/release/DSORLauncher.exe`. The script installs Rustup and Visual Studio C++ Build Tools through WinGet when they are missing. The Rust project under `native/` embeds the UI assets (`ui/`), application icon (`ui/assets/icon.ico`), and `game-settings.xml` template directly into a single executable (`DSORLauncher.exe`). The server's account service must expose `/api/status`, `/api/login`, `/api/register`, `/api/refresh`, `/api/logout`, and `/api/password`. HTTPS URLs are supported for remote connections.

## Splash Artwork

`ui/assets/citadel.png` was generated with the built-in ImageGen tool using the prompt below:

> Use case: stylized-concept. Asset type: original cinematic splash artwork for a compact Windows fantasy RPG launcher. A lone small armored traveler with a spear and a dark cloak stands on a windswept volcanic ledge at the lower left, looking at a monumental ancient stone citadel with pointed spires on a rocky cliff. A huge smoky copper eclipse and luminous red amber clouds backlight the towers. Landscape composition, castle centered slightly right in the upper half; keep the lower quarter into deep charcoal shadow so white UI text may be overlaid separately. Epic environmental matte painting, believable rough stone and mist, high contrast, precise composition and rich ember light, deep black violet shadows and muted copper highlights. Original fantasy setting; no existing game characters, game logos, letterforms, text, frames, or watermarks.
