# Balcony WittCam

On Green, open **Cameras** in the sidebar and select **Balcony**. Under **WittCam**, you can mirror the picture horizontally, flip it vertically, select the resolution, and adjust brightness, contrast, and saturation. The camera supplies a new local JPEG about every ten seconds while you watch. Home Assistant reads the camera after each adjustment to show the value it accepted.

Open **Media → My media → WittCam** for recordings. Green takes one picture every five minutes with the dashboard closed. After local midnight it builds two videos:

- **Daily** has a dated clip for each of the last 30 days. A full 24 hours plays back in 24 seconds.
- **Plant growth** shows the last eight weeks at four days per second. Each day contributes the photograph closest to noon within two hours. A day without a capture in that window is skipped. Green retains the selected day photos in its private archive.

The first daily clip appears after the first midnight with captures. The growth clip appears after the first day with a qualifying daylight photograph. If saving or encoding fails, Home Assistant shows a WittCam time-lapse notification. Green keeps the pending pictures for retry and pauses additional captures at 1 GiB. It verifies a clip before removing the pictures used to build it.

The tracked `wittcam.host` setting in `configuration.yaml` points to the HP10's reserved address. On first install, pull the checked configuration and restart Core to load the component and register the device. No camera credential is required. Home Assistant manages the camera's image settings. OpenTofu manages the capture interval, firmware updates, and setup access point.
