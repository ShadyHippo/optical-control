# optical-control

A ~250-line HTTP service that gives an agent exactly three powers over the
optical drives, and no others:

| Power | How |
|---|---|
| open / close / cycle the tray | SCSI `START STOP UNIT` (LoEj bit) |
| set the spindle read speed | SCSI `SET CD SPEED` (KB/s) |
| report what's in the drive | `CDROM_DRIVE_STATUS`, capacity, `READ DISC STRUCTURE` |

Everything else — reading, imaging, ripping — is done by the caller with plain
read access. This service never reads media data and never writes to a disc.

## Why it exists

A container with `CAP_SYS_ADMIN` can eject a tray, but it can also mount,
ptrace and a dozen other things. A container with the docker socket can do
anything at all. This service needs neither: it opens four device nodes
read-write and issues three SCSI commands through `SG_IO`.

Motorised trays (most 5.25" burners) close themselves on `LoEj=1, Start=1`.
Manual trays (most slimline drives) ignore it — they eject but still need a
hand to close.

## API

All responses are JSON. If `OPTICAL_TOKEN` is set, send it as
`X-Optical-Token: <token>`.

```
GET  /health                    liveness + configured drives
GET  /drives                    tray state + capacity for every drive
GET  /drive/{n}                 same, one drive
GET  /drive/{n}/disc            media type, ADIP/media ID, region + CSS flag
GET  /drive/{n}/identity        INQUIRY: vendor, model, firmware, serial
GET  /drive/{n}/health          LOG SENSE: read/write error counters, temperature
GET  /drive/{n}/profiles        GET CONFIGURATION: supported media profiles
GET  /drive/{n}/speed           current spindle speed (GET CD SPEED)
POST /drive/{n}/open            open the tray
POST /drive/{n}/close           close it (motorised trays)
POST /drive/{n}/cycle?wait=4    open, wait, close, then wait for the disc
                                (&speed=dvd4x re-applies a cap afterwards)
POST /drive/{n}/speed           {"kbps": 5540} or {"preset": "dvd4x"}
POST /drive/{n}/diag            run each command once, report EPERM/status
GET  /audit                     last 500 actions, with timestamps
```

`{n}` is either a drive name (`sr0`, `/dev/sr0`) or an index into the current
list (0, 1, …). The service re-discovers `/dev/sr*` on every request, so a drive
added later needs no redeploy — as long as the device cgroup allows major 11.

Every path is validated: it must be a block device whose major number is 11
(optical). `/dev/sda1` is refused with a clear error, not an EPERM mystery.

Presets (KB/s, the unit `SET CD SPEED` uses): `max`, `dvd2x`, `dvd4x`,
`dvd6x`, `dvd8x`, `bd1x`, `bd2x`, `bd4x`, `bd6x`.

### Examples

```sh
curl -s http://optical-control:9000/drives
curl -s -XPOST http://optical-control:9000/drive/1/cycle
curl -s -XPOST http://optical-control:9000/drive/1/speed -d '{"preset":"dvd4x"}'
curl -s -XPOST http://optical-control:9000/drive/1/speed -d '{"kbps":9000}'
curl -s http://optical-control:9000/drive/0/disc
```

## Permissions

`compose.example.yaml` mounts `/dev` so new drives are visible without an edit,
and then restricts what can be **opened** with device cgroup rules:

```
b 11:* rwm     optical block devices only
c 189:* rwm    usbfs, for USBDEVFS_RESET
```

The mount lets the container *see* nodes; the cgroup decides what it may open.
Array and pool disks are major 8 and are refused by the kernel, whatever the
API is asked for. `SYS_RAWIO` is granted for raw SCSI to those devices, there
is no docker socket, no host path mounts, and `read_only: true`.

USB reset resolves the usbfs node from `/dev/srN` at call time and refuses any
device that does not belong to an optical drive — so it can never reset the
Unraid boot flash or the UPS, even though `c 189:*` is broad at the kernel
level.

If `POST /drive/N/diag` reports `EPERM` for `set_cd_speed_max` or
`start_stop_unit`, the kernel's `SG_IO` command whitelist is refusing the CDB.
Only then add `cap_add: [SYS_RAWIO]`, which is narrow: it permits raw SCSI to
the devices this container already has, nothing else.

## Building

```sh
buildah bud -t ghcr.io/shadyhippo/optical-control:latest .
buildah push ghcr.io/shadyhippo/optical-control:latest
```

On the Unraid host, `docker compose up -d --build` works equally well.
