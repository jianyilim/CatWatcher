# Cat Watch

Helps find a missing cat using your **own** home cameras, entirely on your **own** computer.

- **Search past recordings** from when the cat went missing (TP-Link VIGI, Hikvision; TP-Link Tapo experimental).
- **Keeps up by itself:** each time Cat Watch opens it carries on from where it last stopped, then checks new recordings every 10 minutes while it stays open. Nobody has to keep it running; just open it now and then.
- **Check video files** downloaded from any camera's app or memory card (Tapo, Eufy, any brand).
- **Watch live** and get a desktop notification when something cat-shaped appears.
- Every find is saved as a photo with the camera and the exact recorded time, labelled **Cat**, **Dog-like** or **Movement**
  (movement catches cats the detector cannot recognise, e.g. half hidden behind a car).
- Optional **Ask Claude** second opinion on a photo, only if Claude Code is installed (this one sends that photo to Anthropic).

## Privacy

- Runs only on this computer; the page is served on `127.0.0.1` and refuses other hosts.
- Video and photos are never uploaded. The detection model is downloaded once during setup.
- Camera passwords are saved only in `~/.catwatch/config.json` (readable only by your user).

## Start

- **Mac:** double-click `start.command`. **Windows:** double-click `start.bat` (not yet tested on Windows).
- Needs Python 3.9+ and `ffmpeg` (`brew install ffmpeg` on Mac).
- The page opens in your browser: add a camera, then search, check files or watch live.

## Camera notes

- **Network discovery:** automatically scans your active Wi-Fi/Ethernet subnet (`en0`/LAN) and ignores VPN/point-to-point tunnel interfaces (`utun` etc.), so cameras are still found when a VPN is connected.
- **VIGI:** found automatically on your Wi-Fi; the search reads the camera's own recordings. Searches of 2 hours or more start with a quick pass: the camera plays only the moments it marked as motion, and Cat Watch reads the time from the clock printed on the video. Then all the footage is checked as usual. In a test on our cameras, motion detection marked 7 of 8 cat visits; a small dark cat by a wall at night was missed, which the full check still catches.
- **Hikvision:** cameras and recorders are found on your Wi-Fi; the search lists and downloads recordings with the admin password, checks each one, then deletes it. If the camera marks events (motion, alarm, line crossing), a quick pass checks those moments first (10 seconds either side), then all the other footage is checked too, so nothing is skipped. A small cat often does not set off motion detection, which is why the full check always follows.
- **Tapo:** create a *Camera Account* in the Tapo app (camera settings, Advanced settings, Camera account) and use it in Cat Watch.
  Searching the memory card also needs the Tapo account password (uses the unofficial `pytapo` library; untested on a real Tapo). The camera's motion events are downloaded and checked first, then the rest of the footage.
- **Others (Eufy etc.):** download clips from the camera's app and use *Check video files*. Live watching works if the camera offers an RTSP stream.

## Limits

- It finds cat- or dog-shaped animals, not *your* cat: look at each photo.
- Dark cats at night, small or half-hidden cats can be missed; movement results include shadows and leaves.
- The camera sends old video at about 30x real time, so three days of recordings take about 2-3 hours.

## Files

- `ui.py` / `ui.html`: the local page. `agent.py`: detection, search, live watching, video files. `setup.py`: camera discovery and command-line setup.

The detection model (Ultralytics YOLO) is AGPL-3.0 licensed.
