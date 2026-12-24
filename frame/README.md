# AvianVisitors e-ink frame

*The last 24h of birds, framed on the wall by your window.*

A [Pimoroni Inky Impression 13.3"](https://amzn.to/4xlAWr3) (Spectra 6) mirroring the live collage. A Pi screenshots the site, mats it onto an A5 opening, and pushes to the panel, refreshing only when the birds change. Build one of your own at [theodore.net/projects/AvianVisitors#frame-ous](https://theodore.net/projects/AvianVisitors/#frame-ous).

![](https://theodore.net/assets/images/AvianVisitors/final.jpg)

---

### BOM

| Qty | Description | Price | Link |
|-----|-------------|-------|------|
| 1 | Raspberry Pi 3 A+ or Zero 2 W | ~$25-35 | [Amazon](https://amzn.to/49Xp58I) |
| 1 | 13.3" E Ink Display     | $299.99 | [Amazon](https://amzn.to/4xlAWr3) |
| 1 | A4 Wood Photo Frame    | $21.99 | [Amazon](https://amzn.to/3RWFbJE) |
| 1 | Long, Flat Micro USB Cable    | $7.99 | [Amazon](https://a.co/d/0a59rKSk) |
| 1 | Flat USB Brick    | $7.59 | [Amazon](https://amzn.to/3S4CtSs) |
| | **Total** | **~$365** | | |

The 3 A+ and Zero 2 W are both tested and set up identically; any Pi with the 40-pin header that runs 64-bit Raspberry Pi OS works. The printed backing pressure-fits either board.

CAD + 3d print files can be found in [`hardware/`](hardware/).

### Kits

I offer the frame and the bird mic as separate electronics kits. I put up a store for some of my open-source projects and will soon be able to offer kits cheaper than buying all the components individually, once I start buying in bulk.

- [Frame kit](https://theodore.net/store/avian-visitors/)
- [Bird mic kit](https://theodore.net/store/avian-mic/)

---

## 1. Flash the SD card

Flash an sd card with Raspberry Pi OS Lite (64-bit) via [Raspberry Pi Imager](https://www.raspberrypi.com/software/). In the customisation dialog set:

- Username
- WiFi SSID + password
- Hostname: `birdpic`
- Enable SSH with password auth

Then install in Pi and power up.

## 2. Run the installer

```bash
ssh <your-username>@birdpic.local
sudo apt update && sudo apt install -y git
git clone https://github.com/Twarner491/AvianVisitors
cd AvianVisitors/frame
```

Pick how the frame gets its birds:

```bash
# Pair with your bird mic on the same network (birdnet.local). The default.
./install.sh

# No microphone: draw the collage from BirdWeather for any ZIP code.
./install.sh --bird-weather --zip 94107

# No microphone: follow one public BirdWeather station exactly.
./install.sh --station-id 12345

# Bird mic hosted at a public URL: point the frame straight at it.
./install.sh --image-url https://bird.onethreenine.net/frame.png?k=YOUR_FRAME_KEY
```

Run `./install.sh` as your regular SSH user, without `sudo`; the installer asks
for elevation only for the system files and services it manages.
Reruns with an existing config require system Python 3.11 or newer, or a system
`tomli` package; the installer does not execute the prior virtual environment.

Each one enables SPI + I2C, installs the deps and a systemd timer, writes `~/.birdframe/config.toml`, and reboots once to bring SPI up. Full options live in [`config.example.toml`](config.example.toml). The station ID is the public number at the end of a BirdWeather station-page URL, not its upload token. ZIP mode summarizes nearby stations and can use fallbacks; station mode shows only that station and fails rather than substituting another source.

This fork's `birdnet` Pi is manually configured so `~/.birdframe/config.toml` links to [`config.pi.toml`](config.pi.toml), and a `birdnet` user cron job pulls the repo at midnight. Pulled config changes take effect on the next scheduled frame run. The installer does not set up this link or cron job on other Pis. Do not put credentials or secrets in the tracked file.

For a ZIP-based BirdWeather frame that shows only birds detected today, add `bw_since_midnight = true` to `~/.birdframe/config.toml`. It checks nearby detections' timestamps against the frame Pi's local midnight. Set the Pi's timezone to the ZIP's timezone with `sudo raspi-config` so its date matches the location. This setting ignores `bw_days` and does not fill an empty day with older eBird sightings; the collage may have fewer than ten birds until enough are detected. The exact mode can make many paginated BirdWeather requests in a busy area. A BirdWeather lookup failure keeps the previous frame and retries on the next timer run.

In this mode, each successful panel update adds at most one new bird by default. Set `max_birds_added_per_render = 3` to add up to three, or `0` to admit all available birds at once. Birds already on the panel stay in the collage for the rest of the day, even if their detection counts fall. A preview, skipped update, or failed render does not use an addition. The displayed list resets at local midnight or when the ZIP or country changes.

`max_birds_displayed = 0` leaves the total uncapped. A positive value limits new admissions once that many birds are displayed; lowering it does not remove birds already on the panel. The frame also retains the full daily detection list, so a bird can be admitted on a later update. These settings have no effect on other bird sources. Once the search expands beyond 15 miles, it keeps querying that wider area until midnight so displayed birds use current counts. Wider searches can take longer in busy areas.

For a daily rotating collage, set `fifo_rotation = true`, `daily_start_hour = 1`, `max_birds_displayed = 12`, and `max_birds_added_per_render = 1`. The frame holds the previous day's image before 1 AM. The first successful render after 1 AM starts with one bird. Each later hour can admit one bird; after twelve, a new bird replaces the one admitted longest ago. A second refresh in the same hour cannot admit another bird. New birds detected today take priority over birds previously rotated out; if none are new, a rotated-out bird can return. If no other bird is available, the collage stays as it is. This setting works only with ZIP-based `bw_since_midnight = true`.

On upgrade, an existing frame recovers today's displayed birds when its saved panel signature matches a prefix of its saved daily list. If the saved list changed after the last panel update, it cannot prove that prefix and starts a new displayed list on its next successful update.

The default layout matches the A5 opening in the frame listed above. If you use a different mat or a bare panel, set `opening` in `~/.birdframe/config.toml`; `0.7071` preserves the current A5 dimensions, while values up to about `0.98` use more of the panel. This one setting scales a fixed 1:sqrt(2) opening, not width and height independently. For a B5 opening, `0.84` is a useful starting point, but check it against your physical mat.

For a bare panel, set `opening = 1.0` and `zoom = 1.2` in `~/.birdframe/config.toml` to enlarge the entire layout. The zoom range is `1.0` to `2.0`. The image stays centred, and higher values can crop its edges. Keep `opening` at or below `1.0`.

Bird names are off on the frame by default. Turn them on or off at any time; the command saves the preference and requests an immediate refresh:

```bash
birdframe-names on
birdframe-names off
```

Set `shoot_title = ""` in `~/.birdframe/config.toml` if you want to hide only the frame title.

For an `--image-url` frame, the command adds `labels=1` or `labels=0` to the source URL. The source must honor that setting; otherwise its image will not change.

When updating a paired mic and frame, update both. The frame waits for the mic's collage to finish loading before capturing it. An older mic frontend cannot confirm this, so the frame keeps its previous image and logs an update reminder. Capture now requires Pillow as well as Playwright, including standalone `shoot.py` use.

Update the mic through **Tools > Pull latest**. On the frame Pi, pull the update and request a fresh capture:

```bash
cd ~/AvianVisitors/frame && git pull --ff-only && \
  .venv/bin/python display.py --config ~/.birdframe/config.toml --force
```

If Git reports local edits, preserve them and resolve that before updating.

Slow, incomplete, or corrupt artwork and a changing collage leave the last good frame and refresh state untouched. Capture validates the exact PNG/WebP responses used by the browser, then combines their artwork with small transparent captures of the titles and labels. If artwork validation repeatedly fails, check the source illustration before retrying; preserve custom artwork and do not delete the previous frame. Desktop and container tests do not replace a capture check on the frame Pi.

### Change the illustration bundle

After SSHing into the frame, copy a bundle ID from [avianvisitors.com/bundles](https://avianvisitors.com/bundles) and run:

```bash
sudo avian-bundle use '<BUNDLE_ID>'
```

The command uses the mirrored station's location or the frame's configured BirdWeather ZIP or station to download that area's birds. It verifies every PNG, activates the selection atomically, and renders when the selection changes. If the download or render fails, the prior bundle stays active. Without a location, it installs the full bundle. Add `--all-species` to request the full bundle explicitly.

Bundle switching applies to local render and BirdWeather modes. An `--image-url` frame displays pixels rendered by its remote source, so select the illustration bundle on that source.

Without a selected bundle, BirdWeather mode renders on the Pi from this repo's illustrations on GitHub. A selected bundle replaces that source with its downloaded, verified illustrations. In ZIP mode, postal codes with no station nearby fall back to the closest ones. If you are far from any BirdWeather station, add `--ebird-key <key>` (a free key from [ebird.org/api/keygen](https://ebird.org/api/keygen)) and the frame fills from eBird sightings instead. Exact station mode has no geographic or eBird fallback.

The bundled illustrations center on the western U.S. If birds for your ZIP or station aren't in the set you cloned, the installer flags them and the frame skips them until they exist. To generate them, run [`generate_illustrations.py`](generate_illustrations.py) on a laptop or workstation (it uses the same rembg cutout as the rest of the pipeline, which the Pi can't fit in memory), passing your source and a paid Google Gemini key, then commit the new cutouts or copy them to the Pi:

```bash
python3 generate_illustrations.py --zip 10001 --gemini-key YOUR_GEMINI_KEY
# or for one station
python3 generate_illustrations.py --station-id 12345 --gemini-key YOUR_GEMINI_KEY
```

It generates only the species you're missing. `--country` supports non-US postcodes, and `--sample` controls how many top species are checked.
