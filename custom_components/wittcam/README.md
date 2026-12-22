# Balcony WittCam

Open **Cameras → Balcony** for the live picture and camera settings. The preview refreshes about every ten seconds while you watch, including at night.

## Daylight recordings

The [WittCam app](https://github.com/JaneJeon/homeassistant-apps/tree/master/wittcam) saves a JPEG every five minutes from sunrise to sunset. It runs independently of Core. **Last capture** on the device shows the latest saved slot. The camera uses Pacific time even when you travel.

Open **Media → My media → WittCam** after midnight for the previous day’s recordings.

- **Daily** plays twelve photos per second. An hour of daylight takes one second to watch. Green keeps the last 30 days of clips.
- **Plant growth** plays the last eight weeks at four days per second. Each day contributes the photo closest to noon within two hours. Days without a qualifying photo are skipped.

Green sends the photos to a renderer on the Kubernetes cluster, which makes the video and checks its frame count. Green replaces the old video only after the new one has arrived complete. If the cluster is down, videos wait on Green and start by themselves when it is back. The camera keeps taking photos the whole time. Home Assistant notifies you if a video fails, or if videos have waited for more than a day.

## Watch a day or a range

Open **Cameras → Balcony** and tap **Time-lapse** beside **Recordings**, just below the preview. In the dialog, **First day** and **Last day** both start on the latest day with daylight photos. Select the first day, then tap the last day in the calendar. Tap the same date twice for a single day. The calendar uses Pacific dates, even if your phone is abroad.

Dates with daylight originals or recovered footage are selectable. An asterisk identifies days recovered from a saved video. Frame order is preserved, but the original capture times are unavailable, so daylight is estimated using brightness. For one photo per day, these dates use the retained original near-noon photo. The summary shows the photo count, estimated playback length and any days skipped. For a longer range, **One photo per day** picks each available day’s photo closest to noon.

Choose **Create time-lapse**. You can close the dialog while the video renders. Home Assistant sends a notification when it finishes. Reopen **Time-lapse** and choose **Watch latest time-lapse**, or open **Recordings → Custom → Latest.mp4**.

The button shows where the video is:

- **Waiting for the renderer** means that the cluster cannot be reached. The video starts by itself when it is back.
- **Queued** means that your video is next. Another one may have to finish first.
- **Rendering** means that it is being made.

To choose other dates while it waits, tap **Cancel this time-lapse** first. It cannot be cancelled once it renders.

A successful export replaces the last custom video. Save a copy first if you want to keep it. Until then you can still watch the previous one. A failed or cancelled export leaves it intact. Only one export can run at a time.

## Set up the dashboard

Install WittCam 1.1.0 or later before updating the integration. Waiting and cancelling need WittCam 1.3.0. Add `/local/wittcam-calendar.js` as a JavaScript module in the dashboard resources and put this card below the camera. Use the device’s **Last capture** entity if its ID differs.

```yaml
type: custom:wittcam-calendar
entity: sensor.balcony_wittcam_last_capture
grid_options:
  columns: 12
  rows: auto
```

The card calls `wittcam.available_days`, `wittcam.render_timelapse` and `wittcam.cancel_timelapse` through Home Assistant. `render_timelapse` requires both `start_date` and `end_date` as YYYY-MM-DD dates. The optional `daily` flag defaults to false. The calendar replaces the old script and its time fields.

## Installation and storage

Follow the [archive handoff](https://github.com/JaneJeon/homeassistant-apps/blob/master/wittcam/DOCS.md) before switching an existing installation. The app owns the only connection to the HP10. Home Assistant uses its internal address and the matching `wittcam_api_token` in `secrets.yaml`. Restart Core to load the Python integration. It reuses the camera MAC so existing entities and dashboard controls keep their identities.

The app keeps today’s photos and the previous 365 local dates under `/data/wittcam/originals` in its own container. Include the app in backups. The old `.storage/wittcam` folder is a historical copy and no longer receives new photos.
