# Watch Party Audio

Watch a movie on one laptop, and everyone listens on their own headphones.

Each person picks their own device (Bluetooth, USB, wired, jack, adapter: anything Windows lists as a speaker or headphones) and gets their own **volume**, **delay** (to line everyone up), **voice boost** (clearer dialogue) and **mute**. People with a mic can talk to each other (one **Mic on / Mic muted** button), and under **Listen to** everyone picks what they hear: the **Movie**, **Everyone**, or just the people they choose.

![The panel: one card per person](docs/panel.jpg)

## Install

1. Download `WatchPartyAudio.zip` from the [latest release](https://github.com/BrentDeGeest/watch-party-audio/releases/latest) and unzip it.
2. Double-click **Install.bat**.

It installs Python if needed, puts the app in `%LOCALAPPDATA%\Programs\Watch Party Audio`, adds Desktop and Start menu shortcuts, and starts it. No admin rights needed.

Or in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/BrentDeGeest/watch-party-audio/main/install.ps1 | iex"
```

## Updating

Click **Check for updates** at the bottom of the panel, then **Install update**. Your settings are kept (they live in `%APPDATA%\WatchPartyAudio`).

## How to set it up

1. **Automatic routing** (on by default): while the app runs, Windows plays into a silent virtual device and the app sends the sound to the **Room speakers** (your TV) and everyone's headphones. It doesn't matter what Windows was set to; closing the app puts it back. Needs a free virtual audio device such as [VB-CABLE](https://vb-audio.com/Cable/) or VoiceMeeter.
   - Without one, turn Automatic routing off and pick under **Sound from** the device Windows plays on.
2. **Add person** for everyone, and pick where they hear it.
3. If someone hears the sound **before** someone else, give the earlier one some **Delay** until it lines up. Bluetooth is usually 150–250 ms behind wired.

### Good to know

- **Discord calls**: turn on *Discord mic* in the panel, then pick the input and output device it shows under Voice & Video in Discord. Everyone's mic goes into the call as one mic. Needs a virtual cable: the Steam Streaming Microphone that comes with Steam, or the free VB-CABLE.
- **Your sound always comes back**: a tiny helper watches the app. If the app crashes or freezes, Windows gets its normal speakers back and the app starts again. After three crashes in ten minutes it stays closed. If the laptop itself went off while the app ran, the sound is put right once at the next sign-in. If the room speakers are unplugged, the room sound moves to other speakers until they're back.
- **Discord** counts as two programs: *Discord calls*, and *Discord sounds* for its pings, ringing and videos.
- **Programs**: choose per program where it plays, for example Opera only on the room speakers and Discord only in your own headset. *Normal* follows the cards. If the chosen headset is off or gone, the program plays the normal way until it's back. Each program's slider there is the same one as in the Windows volume mixer: it turns that program down for everyone, and the sliders on each card come on top.
- **Away and guests**: the power button switches a card off: it turns grey and moves to the end, with no sound and no mic, and everything comes back when you switch it on. Guests have their own section that you can fold or drag up and down.
- **Phone remotes**: click the phone button on a card and scan the QR code to control that person's sound from a phone on the same Wi-Fi. Nothing to install on the phone. Off by default. While on, the app listens on port 8795 of your home network; each code only works for one person, and the panel itself stays reachable from the laptop only. From the phone you can also join or leave the Discord call, pick your headphones and mic, and set the volume of the room speakers and of each program for everyone (guests can't). A phone never puts someone else's mic in the call. Windows may ask once: allow private networks.
- **Echo filter** (per mic): takes the room speakers' sound back out of that mic.
- **Phone as speaker or microphone**: on that same phone page, tap *Speaker* or *Microphone*. Keep the page open and the screen on. The sound runs about a quarter of a second behind, plus your Wi-Fi: fine for music and calls, less so for watching along. The microphone needs a secure page; the app makes its own certificate for it, so the phone warns once that the page isn't private. Scan once and bookmark the page: if it doesn't load later, the phone is usually not on the same Wi-Fi.
- **Bluetooth mics**: a Bluetooth headset can't play good sound and use its mic at the same time. Using its mic switches it to phone-call quality. Use a wired or USB mic for talking. The panel warns you.
- **Several Bluetooth headphones** share one Bluetooth chip. Two usually works; three or more can stutter. Connect the soundbar by cable (HDMI ARC or optical) to keep Bluetooth free, or use USB Bluetooth transmitters (each one shows up as its own device).
- The panel adds about 40 ms on top of each device's own delay, and grows its buffer by itself if a device stutters.
- **Least delay:** wired, USB or 2.4 GHz wireless headsets (with a USB dongle) add almost nothing. Bluetooth adds 150–250 ms inside the earbuds themselves, which no software can remove.

## Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\Watch Party Audio\install.ps1" -Uninstall
```

## For developers

- `app/engine.py`: the audio engine (loopback capture, per-person mix, clock-drift correction, mic gate)
- `app/echo.py`: the echo filter
- `app/remote.py`, `app/ui/remote.html`: phone remotes; `app/qr.py`: QR codes
- `app/phoneaudio.py`, `app/ui/mic.js`: a phone as speaker or microphone; `app/phonecert.py`: the certificate for its secure page
- `app/callcheck.py`: notices when Discord's sound doesn't reach the app
- `app/main.py`: local web server (127.0.0.1 only) and window
- `app/ui/index.html`: the panel
- `Watch Party Audio (dev).bat`: run from the source folder

Release a new version (builds the zip and uploads it as a GitHub release, using the GitHub CLI):

```powershell
.\tools\release.ps1 1.0.1 "What changed"
```

MIT license.
