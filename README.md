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

`{n}` is the index in `DRIVES` (default `/dev/sr0 … /dev/sr3`), not the device
number.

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

`compose.example.yaml` gives the container **four device nodes** (`:rwm`),
`cap_drop: ALL`, `read_only: true`, no docker socket, no host bind mounts, no
published ports. It attaches to an existing Docker network so other containers
can reach it by name.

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
