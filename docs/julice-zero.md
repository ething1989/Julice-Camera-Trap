# Camera-free Julice unit (julice-pi5, Zero 2 W)

This is an upgrade for the already provisioned station, not a card image.
Keep the local TOML, network profiles, model files, Drive credentials and /etc/fstab
out of Git. Run the recorder and worker as juara2026pi5. Use the existing
BirdNET 2.4 checkpoint and labels plus the YAMNet TFLite virtual environment.
Use the station's own location and USB UUID, never the lodge unit's.

## Live profile

- SD root: /var/lib/juara-station/local; SQLite: /var/lib/juara-station/state/station.sqlite3.
  Set storage.daily_csv=true, require_usb=false. Under schedule use 300 s intervals,
  20 s samples, audio_recording_disabled_start_hour=-1, audio_backlog_purge_hour=-1,
  usb_missing_reboot_seconds=0. Use S16_LE mono, 48 kHz day and 24 kHz night.
- BME280 and VEML7700. Do not enable SCD41, UART CO2, or PMS without a hardware test.
  The time.coordinate_max_distance_from_fallback_km setting is a sanity bound around
  the configured deployment, not the species radius. Use a 100 km species query.
  The offline pack uses coarse cells, not a precise occurrence checklist.
- birdnet.python: /opt/juara-yamnet-venv/bin/python. Set lite_model_path and
  lite_labels_path to the installed BirdNET_GLOBAL_6K_V2.4_Model_FP16.tflite and
  BirdNET_GLOBAL_6K_V2.4_Labels.txt paths. Use no overlap; batch_max_files=1.
  BirdNET and YAMNet process the same recording sequentially to limit peak memory.
- Install scripts/julice-sd-summary.py, juara_networkpi_maintenance, juara_gdrive_sync
  and julice-network-selector in /usr/local/bin. Install julice-safe-update as
  /usr/local/sbin/juara-safe-git-update. Use the matching systemd timers and services,
  juara-ai-quota.conf as a juara-ai-worker.service drop-in, plus the existing
  juara-station, juara-ai-worker and daily reboot services. Disable the legacy
  juara-git-update, juara-wifi-watchdog and hourly service reboot timers. The updater
  uses a dedicated Git checkout, a verified baseline SHA in
  /var/lib/juara-station/julice-code.commit, and updates only src/juara_station.
  Changes to units and system scripts require explicit installation.
- Mount /mnt/juara_usb by UUID with noauto,nofail, no automount. Check the
  juara-networkpi-maintenance journal for verification after a read-only remount.
  SD exports use Julice-YYYY-MM-DD.csv. Only these files are backed up to USB and
  Drive once daily mode is running. The SD-only state/environment-5min folder
  independently records valid sample counts and means, even with AI stopped.

## Acceptance check

Verify new sensor_samples and audio_events rows, completed BirdNET windows in
the AI journal, YAMNet labels, acoustic duration, and the latest daily CSV. Verify
USB comparison and unmount, and compare the Drive checksum with the same SD revision.
Do not interpret blanks as zero or a partial window as five minutes of effort.
