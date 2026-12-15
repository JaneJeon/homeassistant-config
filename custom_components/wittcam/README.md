# Balcony WittCam

Open **Cameras → Balcony** for the live picture and camera settings. The preview refreshes about every ten seconds while you watch, including at night.

## Daylight recordings

Green saves the original JPEG every five minutes while Home Assistant’s `sun.sun` is above the horizon. It uses the time zone at home, even when you’re traveling. You can close the dashboard. If the sun state is missing or unavailable, Green skips that capture and shows a notification.

Open **Media → My media → WittCam** after midnight for the previous day’s recordings.

- **Daily** plays twelve photos per second. An hour of daylight takes one second to watch. Green keeps the last 30 days of clips.
- **Plant growth** plays the last eight weeks at four days per second. Each day contributes the photo closest to noon within two hours. Days without a qualifying photo are skipped.

Green verifies the frame count before replacing a video. If encoding fails, it reports the failure and retries later. The camera can keep taking photos during an encode.

## Original photos

Green keeps today’s JPEGs and the previous 365 local dates under `.storage/wittcam/originals/YYYY-MM-DD` in the Home Assistant configuration directory. Each filename starts with the five-minute slot’s Unix timestamp, followed by its local clock time. Green pauses new captures if the write would leave less than 5 GiB free. Allow for the photos when sizing configuration backups.

On upgrade, Green imports pending JPEGs from `.storage/wittcam/frames`. If two photos in the same slot differ, it keeps both and reports the conflict. Existing daily videos and noon photos remain available under their previous rules. Previously deleted originals cannot be recovered from an MP4 at their original quality.

## Installation

The tracked `wittcam.host` setting in `configuration.yaml` points to the HP10’s reserved address. Restart Home Assistant Core after installing or updating the integration. No camera credential is required. Home Assistant manages the image settings. OpenTofu manages the camera’s own capture interval, firmware updates and setup access point.
