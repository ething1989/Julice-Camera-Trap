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

## Offline visits

On the paired Windows laptop open Juara Field, select Julice, then Connect if
already on the same network, or Field Wi-Fi if the station is isolated. Only
the verified link reports current observations. The Files view retrieves
five-minute spreadsheets directly from SD. It does not need a mounted USB.

Pair a phone privately from Phone on the laptop. Join the station's own
Wi-Fi, stay connected without internet and open the second QR link in the
normal browser. The phone interface is deliberately unavailable over home
Wi-Fi or NetworkPi. It serves data only to the paired client on the field
network. Do not publish the codes or rely on a cloud bookmark to pair again.

Prepare a signed Julice package on the paired laptop before leaving. A
package contains Git commits after the existing station baseline, not
credentials or model weights. Offline acceptance requires the station's
trusted signing key, an unbroken fast-forward and the same startup checks
as the automatic Git path. An upload acknowledgement alone is not proof of
activation. Refresh and compare the active revision and live probe. Changes
to the recorder may shorten the current row. A failed transfer can be resent.
