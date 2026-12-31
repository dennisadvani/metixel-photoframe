# Metixel Photoframe — User Guide

> Screenshots referenced throughout this guide live in `docs/images/`.

## Table of Contents

- [1. Overview](#1-overview)
- [2. Setup / Installation / Wifi](#2-setup--installation)
- [3. Adding Your Own Photos](#3-adding-your-own-photos)
- [4. Using the Web Dashboard](#4-using-the-web-dashboard)
- [5. Immich Sync (detailed)](#5-immich-sync-detailed)
- [6. Google Photos Sync (detailed)](#6-google-photos-sync-detailed)
- [7. MQTT / Home Assistant (detailed)](#7-mqtt--home-assistant-detailed)
- [8. Keyboard & Remote Control](#8-keyboard--remote-control)
- [9. OTA Updates](#9-ota-updates)
- [10. Everyday Use & Care](#10-everyday-use--care)
- [11. Troubleshooting](#11-troubleshooting)

---

## 1. Overview

**Metixel Photoframe** turns a Raspberry Pi into a beautiful digital photo
frame. It sits on your wall or shelf and cycles through your own photos and
videos with smooth crossfade transitions. You manage everything from a web
dashboard on your phone or computer — no coding, no command line needed.

Your photos come from three places:

1. **Files you copy in** (upload from the browser, or drop them onto a shared
   network folder), and/or
2. **Photos synced from an Immich server** (see [section 5](#5-immich-sync-detailed)), and/or
3. **Photos picked from Google Photos** (see [section 6](#6-google-photos-sync-detailed)).

The frame is designed to be left on and forgotten about:

- Photos rotate as a **slideshow** — with optional shuffle and smooth
  transitions.
- The screen **turns off overnight** to save power.
- It **survives reboots and network drops** — if Wi-Fi or the internet goes
  down, it keeps playing your local photos.

### What you'll need

| Item | Notes |
|------|-------|
| **Raspberry Pi** | Pi 5 (2 GB+ recommended), Pi 4, or Pi 3. Pi 2 and Pi Zero 2 W work but are for advanced users only. |
| **MicroSD card** | 8 GB or larger. Bigger card = more photos. |
| **HDMI cable + display** | Any TV or monitor with HDMI. |
| **Power supply** | The official supply for your Pi model (Pi 4/5 need a good 5 V/3 A USB-C supply). |
| **Phone or computer** | To manage the frame over your Wi-Fi. |

---

## 2. Setup / Installation

> **New here?** The quick path is **[Installation & Setup](INSTALLATION.md)**.
> This chapter is the detailed reference — most people only need the quick
> path.

### Step 1 — Flash the Metixel image onto an SD card (recommended)

1. Download the latest **Metixel OS image** from the [releases page](https://github.com/dennisadvani/metixel-photoframe/releases).
2. Use a flashing tool such as [Raspberry Pi Imager](https://www.raspberrypi.com/software/) or [balenaEtcher](https://etcher.balena.io/) to write the image to your SD card.
3. Wait for the flash to finish, then remove the card safely.

> **Advanced — manual install:** If you have an unsupported model (Pi 2, Pi Zero 2 W, or a non-Pi board), or you prefer to install Metixel on top of an existing Raspberry Pi OS, see `docs/INSTALLATION.md`. That path involves the command line and is not required for most users.

### Step 2 — Boot the frame

1. Insert the SD card into the Pi.
2. Connect the **HDMI cable** to the Pi and your display *before* powering on (some displays need this to detect the resolution).
3. Connect the **power supply**. The Pi boots automatically — there's no power button.

![Screenshot: frame booting — Metixel logo and spinner](images/boot-screen.png)

4. Watch the boot screen. The first boot can take a few minutes while the frame processes your media. When it's ready, the slideshow begins.

### Step 3 — Connect to Wi-Fi

Metixel needs a network connection so you can reach the web dashboard. Pick the
method that fits your situation — they all end with the frame on your home Wi-Fi.

| # | Method | Best when | Requires |
|---|--------|-----------|----------|
| 1 | **Captive portal** (default) | No Ethernet, first boot | A phone or laptop with Wi-Fi |
| 2 | **Ethernet + dashboard** | You have an Ethernet cable | An Ethernet cable |
| 3 | **Pre-configure before boot** | You want Wi-Fi ready at first boot | SD card reader + text editor |
| 4 | **SSH + `nmcli`** | Headless, you know the IP | SSH access *(advanced)* |
| 5 | **`raspi-config`** | Keyboard + monitor attached | Keyboard + monitor *(advanced)* |

#### Method 1 — Captive portal (easiest, no cables)

This is the zero-config path. If Metixel boots with no Wi-Fi configured and no
Ethernet plugged in, it creates its own hotspot:

1. Look at the frame's display — a **4-digit PIN** appears after the boot animation.
2. On your phone or laptop, join the Wi-Fi network whose name starts with
   **`Metixel-Setup`** (no password). It ends with 6 digits from that frame's
   Wi-Fi MAC — e.g. `Metixel-Setup-A1B2C3` — so if you have more than one
   frame, each one has its own name. The PIN screen tells you the exact name.
3. Your browser should open the setup page automatically. If not, go to `http://192.168.42.1`.
4. Enter the **PIN** shown on the frame, then pick your home Wi-Fi network and enter its password.
5. The frame connects, shows its **IP address** on screen, and the setup hotspot disappears.

![Screenshot: Wi-Fi setup / captive portal page](images/wifi-setup.png)

> **Can't see a `Metixel-Setup...` network?** The hotspot can take up to ~90
> seconds to appear after boot. If it still doesn't appear, briefly plug in an
> Ethernet cable then disconnect it — this forces a retry.

#### Method 2 — Ethernet, then set up Wi-Fi from the dashboard

1. Plug an **Ethernet cable** into the Pi.
2. Find the Pi's IP — check your router's DHCP client list (look for `metixel`), try `http://metixel.local`, or use `arp -a`.
3. Open the dashboard at `http://<ip>` and go to the **Network** tab.
4. Click **Scan**, select your Wi-Fi network, enter the password, and **Connect**.
5. You can now unplug the Ethernet cable — the frame stays on Wi-Fi.

#### Method 3 — Pre-configure Wi-Fi before booting *(advanced)*

Edit the SD card's boot partition after flashing the image:

<details>
<summary>Click to expand</summary>

1. Flash the image to the SD card, then **do not eject** it yet. The **boot** partition (FAT32) appears on your computer.
2. On the boot partition, create a file named `wpa_supplicant.conf`:
   ```
   country=US
   ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
   update_config=1

   network={
       ssid="YourNetworkName"
       psk="YourPassword"
   }
   ```
   Replace `US` with your [ISO 3166-1 country code](https://en.wikipedia.org/wiki/ISO_3166-1) and fill in your Wi-Fi details.
3. (Optional) Create an empty file named `ssh` (no extension) on the boot partition to enable SSH on first boot.
4. Eject the SD card and boot the Pi — it connects to Wi-Fi automatically.

> This works with Debian Trixie images (which include the Raspberry Pi OS
> first-boot hooks). If it doesn't on your image, use Method 1 or 2 instead.
</details>

#### Method 4 — SSH + `nmcli` *(advanced)*

If you can reach the Pi over SSH:

```bash
# List nearby networks
nmcli device wifi list

# Connect to a WPA2 network
sudo nmcli device wifi connect "MyNetwork" password "mypassword"

# Verify
nmcli -t -f DEVICE,STATE device status | grep wlan0
```

The connection is saved and persists across reboots.

#### Method 5 — `raspi-config` *(advanced)*

If you have a keyboard and monitor attached to the Pi:

1. Plug in a USB keyboard and open a terminal.
2. Run `sudo raspi-config`.
3. Go to **System Options → Wireless LAN**, enter your country, network, and password.
4. Select **Finish** and reboot.

#### Changing or forgetting a Wi-Fi network

Open the dashboard → **Network** page. You can **Scan** for networks, switch
connections, or **Forget** the current one. If the frame has no network at all,
the `Metixel-Setup` hotspot reappears so you can set up a new connection.

#### Turning the Wi-Fi radio on or off

The **Network Status** card has a **WiFi Radio** switch that turns the Pi's
Wi-Fi radio on or off at the operating system level. It is the supported way to
disable Wi-Fi on the frame (rather than `raspi-config` or `nmcli`), and the
setting is remembered — Metixel never turns the radio back on by itself once the
frame has finished its first boot.

> **Turning Wi-Fi off** disconnects the frame from your network, so you may lose
> access to the dashboard until you turn it back on at the device. It is blocked
> while the `Metixel-Setup` hotspot is active, since that would cut off the
> device you are setting the frame up from.

> **Wi-Fi country code:** if your region's Wi-Fi channels don't work, set the
> country code under **Settings → Network → Wi-Fi Country Code**.

### Step 4 — Open the web dashboard

The frame shows its IP address on screen, e.g. `http://192.168.1.50`. Open that
in any browser on the same network. You can also try `http://metixel.local` if
your network supports mDNS.

There are **no login credentials** by default — if you're on your home network,
the dashboard just opens. (This keeps setup simple; the dashboard is only
reachable on your local network.)

You can optionally set a **web dashboard password** from **Settings → Security**.
Once set, the dashboard and its API require a login (a session cookie, valid for
the configured idle timeout — default 30 minutes, or "forever" if you choose it).
The login screen appears automatically on the next visit. If you forget the
password, clear it by editing `web.password` in `config.json` and restarting the
backend, or run `python -m metixel --clear-web-password --config <path>`.

> **Note:** the web dashboard password is a **separate** credential from the
> device password (SSH + Samba) and the screen PIN. Setting one does not affect
> the others.

![Screenshot: the Metixel web dashboard, dashboard page](images/dashboard-home.png)

---

## 3. Adding Your Own Photos

There are three ways to get photos onto the frame. New files are scanned
automatically — you don't need to restart anything. Within about 30 seconds of
adding files, the frame resizes and thumbnails them and they appear in the
slideshow.

### Option A — Upload from the browser (easiest)

1. Open the dashboard → **Media Library**.
2. Click **Upload Media** (or drag & drop files straight onto the grid).

![Screenshot: Media Library page with Upload Media button](images/media-upload.png)

- **Phone (iOS/Android):** the button opens your photo gallery — pick one or many photos/videos and tap **Done**.
- **Computer:** pick files, or drag & drop them onto the media grid.
- iPhone **HEIC** photos are converted automatically.

### Option B — Network shared folder (Samba)

Metixel shares a folder on your network. Copy files into it and the frame picks
them up.

- **Windows:** in File Explorer, type `\\metixel` (or `\\<ip-address>`) in the address bar, open the `metixel-media` folder, and log in with `pi` / `raspberry`.
- **Mac:** in Finder press **Cmd+K**, enter `smb://<ip-address>/metixel-media`, and connect as `pi` with password `raspberry`.

> **Default login:** SSH and the Samba share both use the account `pi` with the
> default password `raspberry`. Change it once your frame is set up, especially
> if it's reachable beyond your home network.
>
> **Device password:** SSH and the Samba share share a single **device password**.
> Change it from **Settings → Security → Device Password** — it updates both the
> console password (`chpasswd`) and the Samba password (`smbpasswd`) together, so
> they never drift apart. This is separate from the web dashboard password and
> the screen PIN. If you forget it, recover via the physical console
> (`sudo passwd pi`) or SSH.

### Option C — Immich sync

If you use [Immich](https://immich.app) to organise your photo library, Metixel
can download photos automatically. See the full [Immich section](#5-immich-sync-detailed).

### Option D — Google Photos

Paste a shared album's link and the frame shows that whole album, keeping up as
you add photos to it. See
[section 6](#6-google-photos-sync-detailed).

### Supported file types

| Type | Formats |
|------|---------|
| **Photos** | `.jpg`, `.jpeg`, `.png`, `.bmp`, `.gif` (`.heic` / `.heif` are converted automatically) |
| **Videos** | `.mp4`, `.mov`, `.mkv`, `.avi` (automatically transcoded to H.264 for smooth playback) |

**For best performance:** photos up to around 4K work well. Very large files
(tens of megabytes) take longer to optimise. Videos are best kept to 1080p for
older Pi models.

---

## 4. Using the Web Dashboard

Open `http://<ip-address>` in any browser. The left-hand menu (or the ☰ menu on
a phone) takes you between pages.

| Page | What you can do |
|------|----------------|
| **Dashboard** | See system status, what's playing, playback controls, background processing, and sync status. |
| **Media Library** | Browse, filter, preview, upload, rotate and delete your photos and videos, or show one on the frame right now. |
| **Settings** | Configure slideshow, display, monitor control, video, image, local folders, timezone, and clock. |
| **Image Sync** | Set up and monitor Immich and Google Photos sync. |
| **Network** | Check connectivity and the current IP, change Wi-Fi. |
| **Advanced** | System info, keyboard/remote mapping, OTA updates, security, and MQTT. |

### Dashboard page

The dashboard gives you a live overview:

- **System Status** — uptime, disk/cache/media usage, CPU, memory, and temperature.
- **Now Playing** — the current photo or video.
- **Controls** — pause/resume and next/previous.
- **Background Processing** — progress bars for *scanning folders*, *optimising images*, *scanning video*, and *transcoding video*. When a file can't be processed (e.g. a transcode failed), it appears in an **issues** list below the bars with **Retry** and **Delete** actions.
- **Sync Status** — the last Immich and Google Photos sync results.

![Screenshot: dashboard page showing status, controls, and processing bars](images/dashboard-status.png)

> **Tip:** if a video fails to transcode, use the **Retry** button once you've
> fixed the file, or **Delete** to remove it from the library.

### Media Library page

- **Upload Media** — add photos/videos from your device.
- **Filter** — by filename, folder, or type (Images / Videos).
- **Grid** — A badge shows whether a video is
  *Queued*, *Transcoding*, or ready.
- **Preview** — hover over a photo's thumbnail to see the whole picture; on a
  phone or tablet, tap it (tap again to close).
- **⋮ menu** on each tile:
  - **Show now** — the frame switches to that photo or video straight away,
    then carries on with the slideshow from there. A file that was only just
    added may need a minute of processing first.
  - **Rotate left / Rotate right** (photos) — turns the photo a quarter turn.
    The photo stays in the slideshow and can be shown straight away. If
    it could not be prepared, the message says it will change after the next
    folder scan. JPEG photos are rotated
    without any loss of quality. For photos from Immich or Google Photos, only
    Metixel's copy is rotated; the original is unchanged.
  - **Delete** — removes the file. Not offered for photos that come from
    Immich or Google Photos; remove those at the source instead.

![Screenshot: media library grid with filters and badges](images/media-upload.png)

### Settings page

- **Slideshow** — how long each photo stays (default 15 s), transition style
  and speed, fit mode (`cover` fills the screen and crops, `contain` shows the
  whole image with bars), smart cover, and shuffle on/off.
- **Display** — screen orientation, and the **sleep schedule** for turning the
  screen off overnight.
- **Monitor Control (DDC/CI)** — optional. Enable to probe the attached
  monitor and adjust picture settings it supports (brightness, contrast,
  input source, etc.). Only reported features appear as controls. Needs
  `ddcutil`, I²C access, and a DDC-capable display (full HDMI cable).
- **Video** — video playback on/off, maximum duration (0 = full length), and
  transcoding options.
- **Image** — whether to auto-optimise/resize photos, and size limits.
- **Local Folders** — which folders the frame watches.
- **Timezone & Clock** — set your timezone (used by the clock and sleep schedule).
- **Security** — three independent, optional credentials:
  - **Web Dashboard Password** — protects the dashboard + API. Empty = no
    login. Also sets the **session timeout** (forever, or 15 min – 2 h).
  - **Device Password** — the SSH + Samba password, kept in sync. Changing it
    updates both stores. Separate from the web password.
  - **Screen PIN** — an optional PIN for the future on-screen UI on the frame
    (4–6 digits, unlock timeout up to 24 h). Separate from the web password
    and device password.

### Network page

Shows connectivity and the current IP. Use it to scan for and switch Wi-Fi
networks, or forget a saved network.

### Advanced page

- **System** — Pi model, OS, kernel, Python, GPU memory, and hostname.
- **HTTPS & Certificates** — serve the dashboard over HTTPS (nginx reverse
  proxy) and trust self-signed sync servers (see
  [section 10](#10-https--certificates)).
- **Updates** — check for and install updates (see [section 9](#9-ota-updates)).
- **Keyboard / Remote Control** — map a remote (see [section 8](#8-keyboard--remote-control)).
- **MQTT / Home Assistant** — connect the frame to your smart-home hub (see [section 7](#7-mqtt--home-assistant-detailed)).
- **Reboot / Shutdown** — restart or power off the frame cleanly.

#### Screenshots

**Take Screenshot** captures whatever the frame is showing at that moment and
saves it as a PNG. This is handy for a bug report — it records the real output,
including video and screen rotation, exactly as the panel rendered it.

Screenshots go to the folder set in **Screenshot Dir**, which defaults to
`media/screenshots/`. That folder sits inside the media share, so you can
collect the files over Samba from the same network location as your photos
(see [section 3](#3-adding-your-own-photos)). Names are timestamped, e.g.
`screenshot-20260915-143012.png`.

Nothing deletes screenshots automatically — use **Clear Screenshots** when you
want the space back.

> **Note:** do not point **Screenshot Dir** at a folder the frame watches for
> media, or the screenshots will start appearing in your slideshow. The default
> location is safe because `media/screenshots/` is not a watch path.

---

## 5. Immich Sync (detailed)

### What it does

[Immich](https://immich.app) is a self-hosted photo library. Instead of copying
photos onto the frame by hand, Metixel can **download new photos automatically**
from your Immich server — great if you already organise your photos there.

You pick which **albums** to sync. Each album lands in its own folder on the
frame (`media/sync/immich/album_<id>/`) and is picked up by the slideshow
automatically.

### Before you start

You need:

- An Immich server you can reach from your network (or the internet), and
- An **Immich account** on that server (any account with access to the albums
  you want).

### Step 1 — Generate an Immich API key

The API key is how Metixel proves it's allowed to read your photos.

1. Log in to the **Immich web app** in your browser.
2. Click your **profile picture / avatar** (top-right) to open your account menu.
3. Open **Account Settings** → **API Keys**.
4. Click **New API Key**.
5. Give it a name (e.g. `Metixel Photo Frame`).
6. **Select the required permissions (scopes).** Metixel needs these four to
   list and download your albums and their photos — select **all** of them:
   - `asset.read`
   - `asset.download`
   - `album.read`
   - `album.download`
7. Click **Create**.
8. **Copy the key immediately** — it is shown only once, and you can't see it again later.
9. Store it somewhere safe (a password manager is ideal).

![Screenshot: Immich account settings — API Keys, creating a new key](images/immich-api-key.png)

> If you lose the key, delete it in Immich and generate a new one — then update
> the key in Metixel.

### Step 2 — Find your server URL

The server URL is the address you use to open Immich in your browser, including
the scheme and port. Examples:

- `https://immich.example.com` — if you use a domain name
- `http://192.168.1.50:2283` — if it's on your local network (note the port, commonly `2283`)

### Step 3 — Enter the details in Metixel

1. Open the dashboard → **Image Sync** page.
2. Turn on **Enable Immich sync**.
3. Paste the **Server URL**.
4. Paste the **API key**.
5. Click **Test Connection** — it should confirm the connection works.

![Screenshot: Image Sync page with server URL, API key, and Test Connection](images/immich-settings.png)

### Step 4 — Choose albums to sync

1. Click **Fetch Albums** to load your albums from the server.
2. Pick an album from the list and click **Add Album**.
3. Repeat for any other albums. They appear in the **Synced Albums** list.
4. To stop syncing an album, click **Remove** (this also deletes its downloaded
   folder from the frame).

### Step 5 — Set the schedule

- **Sync interval** — how often the frame checks for new photos (default every
  **1 hour**).
- **Strict sync** (optional) — when on, the local folder mirrors the album
  exactly: photos removed from the album on Immich are also removed from the
  frame. When off (default), Metixel only downloads new photos and never
  deletes anything.

### Step 6 — Sync now & monitor

Use **Sync Now** to trigger an immediate download instead of waiting for the
schedule. The **Sync Status** card (dashboard) shows the last result — how many
photos were downloaded, skipped, or failed.

### Troubleshooting

| Problem | What to check |
|---------|---------------|
| **Server unreachable** | Is the URL correct (scheme + host + port)? Can your phone open it from the same network? |
| **Wrong API key** | Regenerate the key in Immich and update it in Metixel. |
| **Nothing syncs** | Is *Enable Immich sync* on? Did you add at least one album? Check the sync interval and use **Sync Now**. |
| **Server was down** | Metixel retries automatically with backoff and keeps the slideshow running from local photos in the meantime. |

---

## 6. Google Photos Sync (detailed)

The frame mirrors **every Google Photos album you add — all of it**. You share
each album by link, paste the link into a row in Metixel and save it; every
sync re-reads each album: photos you add to them arrive by themselves, and
with **Strict sync** on, photos you remove from them leave the frame too. Each
album lives in its own folder (`album_<album key>/`) under the sync directory.

No Google account sign-in, OAuth client or token is involved — the frame never
gets access to the rest of your library. That is also why it works the way it
does: in **March 2025 Google removed the API scopes** that let apps read albums,
so Metixel reads the album's public share page instead.

> **Good to know.** Google publishes no API for shared albums, so the frame
> reads the album's web page the way a browser does. That means it **can stop
> working without warning** if Google changes that page — the sync then reports
> a clear error until Metixel is updated. The album must be **shared by link,
> so anyone who gets the link can see the photos**. **Videos may fail to
> download.** Very large albums are paged in, up to 200 pages (50,000 photos).

### Step 1 — Share the album by link

In Google Photos, open the album → **Share** → **Create link** → **Copy**. You
do not need to share it with anyone; the link itself is what Metixel reads. A
link looks like `https://photos.app.goo.gl/XXXX` or
`https://photos.google.com/share/XXXX?key=YYYY` — both work.

> Treat the link like a password: anyone who has it can view the album. If you
> ever want to cut access off, use **Remove link** in Google Photos (Metixel
> will then report that the album is no longer shared).

### Step 2 — Point the frame at it

In the dashboard, go to **Sources → Google Photos Sync**, click **+ Add Album**,
paste the link into the row and press **Save**. Metixel reads the first page of
the album and reports the album name and how many photos it found; on success
the row is saved. Repeat for as many albums as you like — each one mirrors
into its own folder.

### Step 3 — Sync

Click **Sync Now** for the first run, and turn on **Enable scheduled sync** so
the frame re-reads every album on the interval. Large albums are
fetched page by page; progress shows the running count.

To make the frame show **exactly** your albums — nothing more — also turn on
**Strict sync**.

### Settings

- **Enable scheduled sync** — re-reads every album on the interval and
  downloads anything new. Turn it on to keep the frame up to date.
- **Sync interval** — how often the albums are re-read. Default 6 hours.
- **Strict sync** (on by default) — each album's folder mirrors its album
  exactly: files that are no longer in the album are deleted. As a safeguard,
  nothing is deleted after a sync that could only read part of an album (the
  status then says *Strict sync skipped this cycle*), and album folders no row
  references are removed. Turn it off to keep every photo the frame has
  downloaded, even after it leaves the album.
- **Sync Now** — re-read every album immediately.
- **Save** (on an album row) — tests that row's share link and saves it.
- **X** (on an album row) — for a saved album, removes it after a
  confirmation and deletes only its downloaded photos; on an unsaved row it
  simply discards the row.

### Troubleshooting

| Problem | What to check |
|---------|---------------|
| **Nothing appears in the library** | Check that `media/sync/google_photos/` is in **Sources → Local Folders** (Metixel adds it after the first successful download). |
| **"No photos found on the album page"** | The album is probably not shared by link — check the link opens in a private browser window. If it does, Google has changed the page format and Metixel needs updating; please report it. |
| **"Only the first N photos could be read"** | The album is bigger than the page limit, or Google stopped paging mid-album. The photos that were read are still downloaded; the next sync picks up where it can. |
| **"Strict sync skipped this cycle"** | The album could only be partly read, so Metixel deleted nothing rather than risk removing photos it simply did not see. The next complete sync mirrors the album again. |
| **"Google refused the download … link may have been turned off"** | The album's share link was removed in Google Photos. Create a new link and paste it in. |
| **Videos missing** | Known limitation of reading the share page. |

---

## 7. MQTT / Home Assistant (detailed)

### What MQTT is and what it does here

MQTT is a lightweight messaging system that smart-home hubs use to talk to
devices. By connecting Metixel to an **MQTT broker**, you can:

- **Control the frame from Home Assistant** (or any MQTT tool): next, previous,
  pause/resume, and screen power on/off.
- **See what it's doing**: current media, playback state, screen power, and
  system health.

Metixel publishes a handful of status topics and subscribes to a few control
topics, all scoped to a per-frame ID so **multiple frames on one broker never
collide**.

### Prerequisites

- An **MQTT broker** — e.g. [Mosquitto](https://mosquitto.org), the Home
  Assistant add-on, or a hosted broker. *(Optional but recommended: Home
  Assistant, so the frame appears automatically.)*

### Step 1 — Create an MQTT username/password for the frame

It's good practice to give the frame its own login rather than using the broker
admin account.

- **Mosquitto (via Home Assistant add-on):** open the add-on **Configuration**
  tab, find the `mosquitto` section (or an *extra users* area), and add a user
  such as `metixel` with a password.
- **Standalone Mosquitto:** create a password file and user, for example:

  ```bash
  # On the broker machine, as root
  touch /etc/mosquitto/passwd
  mosquitto_passwd -c /etc/mosquitto/passwd metixel
  # (it will prompt for a password, then add to mosquitto.conf:)
  #   allow_anonymous false
  #   password_file /etc/mosquitto/passwd
  ```

> **Advanced:** the exact steps depend on your broker. The key outcome is a
> username + password the frame can log in with, and that the broker allows
> that user to publish/subscribe to topics under `metixel/<device_id>/#`.

### Step 2 — Enter the settings in Metixel

Open the dashboard → **Advanced** → **MQTT / Home Assistant**:

| Setting | What to enter |
|---------|---------------|
| **Enable MQTT** | Turn on. |
| **Broker** | The broker's hostname or IP (e.g. `192.168.1.20`, or `localhost` if running on the frame itself). |
| **Port** | Usually `1883` (default). |
| **Username / Password** | The credentials you created in Step 1. Leave blank if your broker allows anonymous access. |
| **Device ID** | Optional. Leave empty to auto-generate a unique per-frame ID (recommended for multiple frames). |
| **Discovery** | *Home Assistant discovery* — leave on to auto-add the frame to HA. |

Click **Save**. The page should show a **Connected** status.

![Screenshot: Advanced page — MQTT settings form](images/mqtt-settings.png)

### Step 3 — Understand the topics

All topics are prefixed with `metixel/<device_id>/`. The frame:

**Publishes (status):**

| Topic | Payload | Meaning |
|-------|---------|---------|
| `…/status` | `online` / `offline` (retained) | Whether the frame is connected. |
| `…/health` | JSON | System health (CPU, memory, disk, temperature…). |
| `…/current_media` | JSON | Current file, title, media type, paused state. |
| `…/state` | `playing` / `paused` / `off` | Playback state. |
| `…/screen` | `ON` / `OFF` | Screen power state. |

**Subscribes (control — send these to control the frame):**

| Topic | Payload | Effect |
|-------|---------|--------|
| `…/cmd` | `next` | Skip to next item. |
| `…/cmd` | `prev` | Go to previous item. |
| `…/cmd` | `pause` | Pause playback. |
| `…/cmd` | `resume` | Resume playback. |
| `…/cmd` | `toggle_pause` | Pause or resume. |
| `…/cmd` | `power_on` | Turn the screen on. |
| `…/cmd` | `power_off` | Turn the screen off. |
| `…/album/set` | an album ID | Switch to that album. |
| `…/screen/set` | `ON` / `OFF` | Turn the screen on/off. |

Where `…` is `metixel/<device_id>` — e.g. `metixel/abcd1234/cmd`.

### Step 4 — Add Metixel to Home Assistant

If **Discovery** is on (default), Home Assistant auto-discovers the frame and
creates these entities:

| Entity | Type | What it does |
|--------|------|--------------|
| Metixel Next / Previous / Pause/Resume | Buttons | Control playback. |
| Metixel Screen Power | Switch | Turn the screen on/off (shows real state). |
| Metixel Playback State | Sensor | Playing / paused / off. |
| Metixel Current Media | Sensor (diagnostic, disabled by default) | The file currently playing. |

Give Home Assistant a few minutes (or restart it) after enabling MQTT on the
frame. If discovery doesn't pick it up, check the broker is reachable and that
the frame shows **Connected**.

![Screenshot: Metixel in Home Assistant MQTT](images/home-assistant-device.png)

> **Manual setup (advanced):** if you prefer not to use discovery, create MQTT
> entities in Home Assistant pointing at the topics in the table above using the
> payloads listed.

### Troubleshooting

| Problem | What to check |
|---------|---------------|
| **Status shows not connected** | Broker address/port correct? Is the broker running? |
| **Authentication error** | Wrong username/password. Re-check Step 1. |
| **Frame connects but HA shows nothing** | Discovery on? Broker reachable from HA? Try restarting HA. |
| **Multiple frames** | Leave **Device ID** empty so each gets a unique ID — otherwise they share topics. |

---

## 8. Keyboard & Remote Control

You can map buttons on a **USB wireless remote** or a **keyboard** to frame
controls (next, previous, pause, power, etc.).

1. Open the dashboard → **Advanced** → **Keyboard / Remote Control**.
2. Click **Learn**.
3. Press the key on your remote/keyboard that you want to map.
4. Choose the action for that key (e.g. Next, Previous, Pause, Power On/Off).
5. Repeat for each button, then **Save**.

![Screenshot: Advanced page — Keyboard / Remote Control mapping table](images/keyboard-map.png)

The frame responds to your remote immediately. (HDMI-CEC support for TV remotes
uses libcec — the `cec-utils` + `libcec-dev` system packages from
`requirements-system.txt` and the PyPI `cec` package from `requirements-pip.txt`,
all installed by the bootstrap installer. The Debian `python3-libcec` package
does not exist on Trixie and is not used — see `docs/INSTALLATION.md`.)

---

## 9. OTA Updates

Metixel checks for updates automatically (default every 6 hours) and shows when
a new version is available.

1. Open the dashboard → **Advanced** → **Updates**.
2. Choose your **Update Channel**:
   - **Stable** — fully tested releases. Best for most users.
   - **Beta** — early access to new features. May have rough edges.
3. Click **Check for Updates** to see what's available.
4. Click **Install Update** to apply it. The frame updates and reboots
   automatically; the slideshow resumes once it's back.

![Screenshot: Advanced page — Updates card](images/updates.png)

You can also toggle **automatically check for updates**.

### Hardware requirement for 2.0.0 and later

**Metixel 2.0.0 runs best on a Raspberry Pi 4 or newer.** A Pi 2, Pi 3, or
Pi Zero 2 W does not have the memory or graphics performance to run it well.

Because of that, the **automatic** update will not install 2.0.0 or later on
those boards. When such an update is waiting, the Updates card shows an amber
notice naming the version:

> **Automatic update paused.** Metixel 2.0.0 runs best on a Raspberry Pi 4 or
> newer, and this device reports 'pi3' — so it will not install automatically.
> **Read the [changelog](https://github.com/dennisadvani/metixel-photoframe/blob/main/docs/CHANGELOG.md)
> before installing.**

What this means in practice:

- **Nothing breaks and nothing is skipped.** Your frame keeps working on the
  version it is running, and it continues to receive *automatic* updates for
  every release below 2.0.0 (i.e. all 1.x updates, including fixes).
- **You can still upgrade by hand.** The **Install Update** button and the
  release selector are never blocked — the notice only explains why the
  unattended path stopped. Read `docs/CHANGELOG.md` first, then install
  manually if you accept the trade-off.
- **The schedule is not consumed.** A withheld update does not mark the week
  as "done", so your auto-update slot is not silently used up.

If you see the notice and want 2.0.0, move the SD card to a Pi 4 or Pi 5 —
the frame's data lives in `/opt/metixel/data/`, so it moves with the card.

---

## 10. HTTPS & Certificates

Two independent TLS features, both under **System → Security → HTTPS &
Certificates**:

### Serving the dashboard over HTTPS

Turning on **Enable HTTPS** starts a minimal nginx reverse proxy in front of
the dashboard:

- **Ports 80 and 443 both stay open.** By default port 80 keeps serving plain
  HTTP alongside HTTPS; tick **Redirect HTTP → HTTPS** if you would rather
  have port 80 answer with a redirect to `https://`. (With the redirect on,
  some phones/laptops may briefly report the network as "captive portal" —
  their probes expect a plain page on port 80 and get a redirect instead.
  Harmless; the dashboard itself works.)
- **Self-signed certificate + redirect:** with a self-signed certificate and
  the redirect on, open `https://<frame>/` once in each browser you use and
  accept the certificate warning. Until you do, the dashboard session's own
  requests (which now follow the redirect into HTTPS) are rejected and the
  dashboard may show a "reconnecting" overlay — the frame is fine; the
  browser just doesn't trust the certificate yet. With a CA-issued
  certificate this never happens.
- **A certificate is needed.** If you don't upload one, Metixel generates a
  **self-signed certificate** automatically (common name `metixel.local`,
  valid for localhost and the frame's addresses). Browsers will show a
  security warning for self-signed certificates — that's expected; accept it
  once per device, or upload a certificate from your own CA (or a free
  internal ACME) instead. Note the generated certificate also embeds the
  frame's **current** LAN address — if the frame later gets a new DHCP
  address, browsers may warn again until you press **Generate Self-Signed**.
- **Uploading your own:** choose the certificate file (`.crt`/`.pem`) and the
  private key file (`.key`), then **Install Certificate** — or paste the PEM
  text instead. The pair is validated on the frame: certificate and key must
  match, encrypted keys are rejected, and an expired or self-signed
  certificate is flagged with a warning (but still installable).
- **Generate Self-Signed** replaces the current certificate with a fresh one
  (e.g. after changing the common name).
- nginx is installed with Metixel but **only runs while HTTPS is enabled** —
  disabling HTTPS stops it and restores the plain port-80 behaviour. The
  whole setup survives updates and reboots.

### Trusting your own servers (CA certificates)

If your **Immich** server (or any HTTPS endpoint the frame talks to) uses a
**self-signed or private-CA certificate**, the frame would normally refuse
the connection. Fix:

1. Upload the server's **CA certificate** here (the `.pem`/`.crt` that signed
   it — not the server's own certificate). The file name becomes its name.
2. Go to **Sources**, open the Immich (or Google Photos) card, and pick that
   name from the **CA Certificate** dropdown. **Test Connection** and every
   sync then verify against it.

Uploading happens in one place; selecting happens per source. Removing a CA
here resets any source that selected it to normal system verification and
tells you which ones.

---

## 11. Everyday Use & Care

- **Pause / resume:** use the pause/play button on the dashboard, the on-screen
  remote, or an MQTT command.
- **Skip:** the **next** button advances immediately.
- **Overnight sleep:** the screen dims/turns off during the **sleep schedule**
  you set under **Settings → Display** (default off-hours are 22:00–07:00).
- **Reboot / shutdown:** use **Advanced → Reboot** or **Shutdown** to turn the
  frame off cleanly (important for the SD card's health). Never just pull the
  power.

---

## 12. Troubleshooting

Quick fixes for common issues. See also `docs/FAQ.md` for more.

| Symptom | Likely fix |
|---------|-----------|
| **Frame won't turn on** | Check the power supply (Pi 4/5 need 5 V/3 A). Ensure HDMI is connected before powering on. |
| **Can't find the IP** | The frame shows it on screen. Or try `http://metixel.local`. |
| **Photos not appearing** | Give it ~30 s after adding. Check the Background Processing bars aren't stuck. |
| **Videos don't play** | Check *Video playback* is on (Settings → Video) and it's finished transcoding. |
| **Screen black during the day** | Check the sleep schedule (Settings → Display) isn't covering now. |
| **Dashboard won't load** | Same network as the frame? Correct IP? The frame shows a PIN setup screen if it's offline. |
| **Dashboard flickers, reconnects or reloads repeatedly** | Usually a stale tab: one left open across an update or a frame restart keeps a half-old module graph and reloads into bad states. Close the tab and reopen it (or hard-refresh) — a fresh tab always loads cleanly. If it persists, check the address bar is the frame's IP and try a fresh private window. |
| **Forget everything (factory reset)** | See `docs/FAQ.md` — an advanced, command-line step. |

---

## Appendix — Where your files live

- **Photos you upload / drop in:** the watched local folders (see **Settings →
  Local Folders**).
- **Immich downloads:** `/opt/metixel/data/media/sync/immich/album_<id>/` on the frame.
- **Google Photos downloads:** `/opt/metixel/data/media/sync/google_photos/album_<album key>/`
  on the frame — one subfolder per album, keyed on Google's immutable album id
  (the same convention Immich uses).
- **Optimised/thumbnail cache:** `/opt/metixel/data/cache/` — safe to clear if
  you ever need space (the frame regenerates it).
- **HTTPS certificate + uploaded CA certificates:** `/opt/metixel/data/certs/`
  (see [section 10](#10-https--certificates)) — persist across updates.
- **Screenshots:** `/opt/metixel/data/media/screenshots/` by default — inside the
  media share, so they are reachable over Samba. Change the location with
  **Advanced → System → Screenshot Dir**.

For advanced setup and hardware notes, see `docs/INSTALLATION.md`.
