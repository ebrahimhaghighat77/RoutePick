<p align="center"><img src="assets/logo.png" width="112" alt="RoutePick logo"></p>

# RoutePick

[![Latest release](https://img.shields.io/github/v/release/ebrahimhaghighat77/RoutePick)](https://github.com/ebrahimhaghighat77/RoutePick/releases/latest) [![Downloads](https://img.shields.io/github/downloads/ebrahimhaghighat77/RoutePick/total)](https://github.com/ebrahimhaghighat77/RoutePick/releases)

Check every internet connection on your PC before you go live, then stream on the one with the steadiest upload and play on the one with the lowest ping.

RoutePick is for streamers who have more than one way online: a cable to a router, a USB modem, a phone, a few Wi-Fi networks. It tests each one and tells you:

- **Stream on**: the connection with enough steady upload for your OBS bitrate, and the highest bitrate it can carry safely. One click sets OBS's *Bind to IP* to it.
- **Play on**: the connection with the lowest ping, jitter and loss. If it's close, RoutePick picks a different connection from the stream, so a full upload never lags your game. One click makes it the route your games use.

## Install

Download `RoutePick-Setup-x.y.z.exe` from [Releases](../../releases) and run it. It installs for your Windows user only, so it doesn't need administrator rights.

Windows 10 or 11, 64-bit. The window uses the Microsoft Edge WebView2 runtime, which Windows already has. It keeps nothing between runs and never signs in to an account.

The build isn't code-signed, so SmartScreen may warn you. Choose *More info* and then *Run anyway*.

### Updates

Open *About and updates* at the bottom of the window, or click the logo, and choose *Check for updates*. If GitHub has a newer release, *Update now* downloads its installer, checks it against the release's SHA-256, installs it and reopens RoutePick. Your settings stay as they are.

## What it measures

For each connection, in about 40 seconds:

| Column | How |
|---|---|
| Ping, jitter, loss | 15 pings to a nearby server |
| VPN | Connect time to each server in [FConnect](https://github.com/ebrahimhaghighat77/FConnect), if it's installed |
| Ingest | Connect time to the stream server in your OBS profile |
| Upload | Four parallel uploads to a nearby Ookla server. Only data the server confirms counts, because many 4G modems accept data much faster than they send it. *Steady* is the worst 3-second stretch. |
| Download | Four parallel downloads from the same server |
| Loaded ping | Ping while the upload is full, which shows how much a stream on that connection would lag a game on it |

Every test is pinned to one network adapter, so all connections can stay up at once.

### Wi-Fi

Your PC joins one Wi-Fi network at a time, so RoutePick switches between your saved Wi-Fi networks during the check and switches back at the end. Windows needs **Location** turned on for that (Settings, Privacy & security, Location). Tick *Only connections that are up now* to skip it.

## OBS

RoutePick reads your active OBS profile for the bitrate, the stream server and *Bind to IP*.

**Apply to OBS** sets *Bind to IP* to the stream connection:

- If OBS is closed, RoutePick writes it to the profile and keeps a backup next to it (`basic.ini.routepick-backup`).
- If OBS is open, it uses OBS's WebSocket server (Tools, WebSocket Server Settings). If that has a password, RoutePick asks for it once. *Remember on this PC* stores it encrypted with your Windows account (DPAPI).

## Games and the default route

Games, and apps that FConnect tunnels, use Windows' default route: the connection with the lowest interface metric. If that isn't the *Play on* connection, **Apply** makes it the default. It joins the right Wi-Fi network first if it needs to, and Windows asks for administrator permission once. *Set for game* on any row does the same for that connection, and **Undo** hands the choice back to Windows.

The change applies to the network adapter, so a Wi-Fi adapter stays the default whichever network it joins until you undo it.

## Settings

RoutePick keeps its settings in `%APPDATA%\RoutePick\config.json`. Every field is optional:

```json
{
  "names": {
    "192.168.1.1": { "name": "Living room router", "isp": "Fiber" },
    "192.168.8.1": { "name": "4G modem", "isp": "Mobile" }
  },
  "wifi": { "HomeWiFi": "192.168.1.1", "Hotspot": null },
  "local_ping": "1.1.1.1",
  "intl_ping": "8.8.8.8",
  "speed_servers": ["speedtest.example.net:8080"]
}
```

- `names`: labels for connections, keyed by their gateway address.
- `wifi`: the Wi-Fi networks to test and their gateways. Networks whose gateway is already tested over a cable are skipped. Leave it out to try every saved network in range.
- `local_ping`: the server for the ping columns. By default it's the speed test server.
- `speed_servers`: Ookla servers as `host:port`. On the first run RoutePick picks the nearest ones and saves them here.

## Troubleshooting

RoutePick writes a log to `%LOCALAPPDATA%\RoutePick\routepick.log`. It records which settings file and servers a check used, and any errors.

## Privacy

Everything runs on your PC. RoutePick contacts the Ookla server list once, the speed test and ping servers above, your stream server and your VPN servers, and GitHub only when you check for updates. It sends nothing else anywhere.

## Build from source

You need Python 3.11+ with `pywebview`, `pyinstaller` and `pillow`, and [NSIS](https://nsis.sourceforge.io).

```powershell
py -m pip install pywebview pyinstaller pillow
.\build.ps1
```

That builds `dist\RoutePick\RoutePick.exe` and the installer `dist\RoutePick-Setup-<version>.exe`. To run without building:

```powershell
py src\app.py
```

`py src\engine.py` runs the same check in a terminal.

### Releasing

The updater reads the latest release of this repository. Bump `VERSION` in `src/app.py`, build, then publish a release tagged `v<version>` with `dist\RoutePick-Setup-<version>.exe` attached under that exact name.

## Buy me a coffee

If RoutePick helped you, you can say thanks with a coffee in USDT, Litecoin or Bitcoin. No account needed.

<a href="https://scidev.dev/coffee/"><img src="https://raw.githubusercontent.com/SciDev-Team/Sci-Rescue/main/assets/buy-me-a-coffee.png" width="201" alt="Buy me a coffee"></a>

## Credits

Made by [Ebrahim](https://github.com/ebrahimhaghighat77) with the [SciDev Team](https://github.com/SciDev-Team) ([scidev.ir](https://scidev.ir/)).

## License

[MIT](LICENSE)
