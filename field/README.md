# Julice Pi5

The live Pi runs `field/runtime` from this repository's main branch. The older
`src/` tree is not the active field logger. Site configuration, keys, credentials,
model assets and Python environment remain on the device. The camera is off.

The updater fetches a fast-forward revision, validates the staged runtime and
switches `/opt/julice-current` atomically. It restarts the AI worker for analysis
changes, and both services if the station package changes. A failed live probe
restores the previous release. An interrupted activation is checked again on
the next run. Inspect `/opt/julice-releases/accepted` and the service journal.
To undo code, push a revert commit, not a forced branch reset.

`field/ops` is the reference copy of locally installed operations scripts, not
an automatic root installer. Git changes under it do not replace system services,
radio credentials, site settings or the updater itself. Only runtime files are
activated. Maintain the two ten-minute timers and their cadence conditions locally.
Drive and USB use completed snapshots from the SD. The full daily spreadsheet
starts with `Julice-FIELD5-global-`. The source files and queue survive Wi-Fi
loss. Blank environmental values are missing readings, not zero.
