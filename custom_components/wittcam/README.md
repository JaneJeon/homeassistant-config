# Balcony WittCam

Open **Cameras → Balcony** for the live picture and camera settings. The preview refreshes about every ten seconds while you watch, including at night.

## Daylight recordings

The [WittCam app](https://github.com/JaneJeon/homeassistant-apps/tree/master/wittcam) saves a JPEG every five minutes from sunrise to sunset. It runs independently of Core. **Last capture** on the device shows the latest saved slot. The camera uses Pacific time even when you travel.

Open **Media → My media → WittCam** after midnight for the previous day’s recordings.

- **Daily** plays twelve photos per second. An hour of daylight takes one second to watch. Green keeps the last 30 days of clips.
- **Plant growth** plays the last eight weeks at four days per second. Each day contributes the photo closest to noon within two hours. Days without a qualifying photo are skipped.

Green verifies the frame count before replacing a video. If encoding fails, it reports the failure and retries later. The camera can keep taking photos during an encode.

## Watch a particular time or several days

Open **Settings → Automations & scenes → Scripts**. Next to **Create a WittCam time-lapse**, open the three-dot menu and choose **Run**.

1. Choose the first day. For a single day, leave the last day blank.
2. Optionally set the start time on the first day and the end time on the last day. Both use Pacific time. For example, Friday at 3 p.m. through Sunday at 10 a.m. includes all of Saturday’s daylight.
3. Leave **One photo per day** off to watch every available daylight frame. Turn it on to pick the photo nearest noon within each day’s selected hours.
4. Choose **Run**. You can close the form. Home Assistant sends a notification with the result and a link to **Media → My media → WittCam → Custom**.

Each successful export replaces `Latest.mp4`. Save a copy before making another if you want to keep it. Missing frames and days are skipped. An empty range or failed export leaves the previous video intact. Only one custom export can run at a time. Long ranges can take hours on Green.

The script calls `wittcam.render_timelapse`. For example, this action includes daylight photos from the afternoon of one day through the morning of the next.

```yaml
action: wittcam.render_timelapse
data:
  start_date: "2026-12-13"
  start_time: "15:00:00"
  end_date: "2026-12-14"
  end_time: "10:00:00"
```

## Installation and storage

Follow the [archive handoff](https://github.com/JaneJeon/homeassistant-apps/blob/master/wittcam/DOCS.md) before switching an existing installation. The app owns the only connection to the HP10. Home Assistant uses its internal address and the matching `wittcam_api_token` in `secrets.yaml`. Restart Core to load the Python integration. It reuses the camera MAC so existing entities and dashboard controls keep their identities.

The app keeps today’s photos and the previous 365 local dates under `/data/wittcam/originals` in its own container. Include the app in backups. The old `.storage/wittcam` folder is a historical copy and no longer receives new photos.
