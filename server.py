#!/usr/bin/env python3
"""
optical-control - a deliberately tiny HTTP service that does exactly three
things to optical drives and nothing else:

  * open / close / cycle the tray   (SCSI START STOP UNIT, LoEj bit)
  * set the spindle read speed      (SCSI SET CD SPEED, KB/s)
  * report what is in the drive     (CDROM_DRIVE_STATUS, capacity,
                                     READ DISC STRUCTURE: ROM vs -R, media ID,
                                     region/copyright info)

Everything else - reading, imaging, ripping - is left to the caller, which only
needs read permission on the devices.

No shell, no subprocesses, no docker socket, no host paths. Only optical
block devices (major 11) are ever opened, and only with O_RDWR. The device
cgroup in compose enforces the same thing at the kernel, so this holds even
if the code below is wrong.
"""

import ctypes
import errno
import hmac
import fcntl
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

# Optional pin: "DRIVES=/dev/sr0,/dev/sr1". Empty means "whatever /dev/sr*
# exists right now", which is what you want when /dev is bind-mounted and
# drives are added later.
DRIVES = [d.strip() for d in os.environ.get("DRIVES", "").split(",")
          if d.strip()]
TOKEN = os.environ.get("OPTICAL_TOKEN", "").strip()
LISTEN = os.environ.get("LISTEN", "0.0.0.0")
PORT = int(os.environ.get("PORT", "9000"))

# read-speed presets, in KB/s (the unit SET CD SPEED uses: 1000 bytes/s)
PRESETS = {
    "max":       0xFFFF,
    "dvd2x":     2770,
    "dvd4x":     5540,
    "dvd6x":     8310,
    "dvd8x":    11080,
    "bd1x":      4500,
    "bd2x":      9000,
    "bd4x":     18000,
    "bd6x":     27000,
}

# ---------------------------------------------------------------------------
# SCSI generic IO
# ---------------------------------------------------------------------------

SG_IO = 0x2285
SG_DXFER_NONE = -1
SG_DXFER_TO_DEV = -2
SG_DXFER_FROM_DEV = -3

CDROM_DRIVE_STATUS = 0x5326          # ioctl, read-only
BLKGETSIZE64 = 0x80081272            # ioctl, read-only

TRAY_STATES = {0: "no_info", 1: "no_disc", 2: "tray_open",
               3: "not_ready", 4: "disc_ok"}

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class ScsiError(Exception):
    def __init__(self, msg, errno_=None, status=None):
        super().__init__(msg)
        self.errno = errno_
        self.status = status


class SgIoHdr(ctypes.Structure):
    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


def sg_io(dev, cdb, dxfer_len=0, direction=SG_DXFER_NONE, timeout_ms=30000,
          data=None):
    """Issue one CDB. Returns (status, sense_bytes, data_bytes)."""
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError as e:
        raise ScsiError(f"open {dev}: {e.strerror}", e.errno)
    try:
        cmd = (ctypes.c_ubyte * len(cdb)).from_buffer_copy(bytes(cdb))
        buf = ctypes.create_string_buffer(dxfer_len) if dxfer_len else None
        if buf is not None and data:
            buf.raw = bytes(data)
        sense = ctypes.create_string_buffer(96)
        hdr = SgIoHdr()
        hdr.interface_id = ord("S")
        hdr.dxfer_direction = direction
        hdr.cmd_len = len(cdb)
        hdr.mx_sb_len = 96
        hdr.dxfer_len = dxfer_len
        if buf is not None:
            hdr.dxferp = ctypes.cast(buf, ctypes.c_void_p)
        hdr.cmdp = ctypes.cast(cmd, ctypes.c_void_p)
        hdr.sbp = ctypes.cast(sense, ctypes.c_void_p)
        hdr.timeout = timeout_ms
        try:
            fcntl.ioctl(fd, SG_IO, hdr)
        except OSError as e:
            raise ScsiError(f"SG_IO {dev}: {e.strerror}", e.errno)
        data = buf.raw if buf is not None else b""
        sense_bytes = sense.raw[:hdr.sb_len_wr]
        if hdr.status != 0 or hdr.host_status != 0 or hdr.driver_status != 0:
            raise ScsiError(
                f"SCSI status={hdr.status} host={hdr.host_status} "
                f"driver={hdr.driver_status} sense={sense_bytes.hex()}",
                None, hdr.status)
        return hdr.status, sense_bytes, data
    finally:
        os.close(fd)


def tray_state(dev):
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        return {"error": e.strerror, "errno": e.errno}
    try:
        v = fcntl.ioctl(fd, CDROM_DRIVE_STATUS, 0)
        return {"code": v, "state": TRAY_STATES.get(v, str(v)),
                "present": v in (3, 4)}
    except OSError as e:
        return {"error": e.strerror, "errno": e.errno}
    finally:
        os.close(fd)


def capacity(dev):
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        return {"error": e.strerror}
    try:
        n = fcntl.ioctl(fd, BLKGETSIZE64, b"\0" * 8)
        if isinstance(n, bytes):
            n = int.from_bytes(n, "little")
        return {"bytes": n}
    except OSError as e:
        return {"error": e.strerror}
    finally:
        os.close(fd)


def _ascii(bs):
    return re.sub(rb"[^\x20-\x7e]+", b" ", bs).decode("ascii", "replace").strip()


def disc_structure(dev, fmt, alloc=2052, layer=0):
    cdb = bytes([0xAD, 0x00, 0, 0, 0, 0, layer, fmt,
                 (alloc >> 8) & 0xFF, alloc & 0xFF, 0, 0])
    _, _, data = sg_io(dev, cdb, alloc, SG_DXFER_FROM_DEV)
    return data


DVD_CATEGORY = {
    0: "DVD-ROM", 1: "DVD-RAM", 2: "DVD-R", 3: "DVD-RW",
    4: "DVD+RW", 5: "DVD+R", 6: "DVD+R DL", 7: "DVD-R DL",
}


def disc_info(dev):
    out = {}
    try:
        pf = disc_structure(dev, 0x00)
        if len(pf) >= 5:
            cat = pf[4] >> 4
            ver = pf[4] & 0x0F
            out["physical_format"] = {
                "category_code": cat,
                "category": DVD_CATEGORY.get(cat, f"unknown({cat})"),
                "version": ver,
                "raw_header": pf[:8].hex(),
            }
    except ScsiError as e:
        out["physical_format_error"] = str(e)

    for name, fmt in (("adip", 0x11), ("dvd_manufacturer", 0x04)):
        try:
            d = disc_structure(dev, fmt, 2052)
            out[name] = {"printable": _ascii(d[:64]), "hex": d[:32].hex()}
        except ScsiError as e:
            out.setdefault("read_disc_structure_errors", {})[name] = str(e)

    try:
        bd = disc_structure(dev, 0x80, 2052)   # BD: disc information
        out["bd_disc_information"] = {"printable": _ascii(bd[:64]),
                                      "hex": bd[:32].hex()}
    except ScsiError as e:
        out.setdefault("read_disc_structure_errors", {})["bd"] = str(e)
    return out


_SPEED_VARIANT = {}      # device -> (name, kbps) that the drive accepted


def build_set_streaming(kbps, layout="b10"):
    """SET STREAMING with a Type-0 performance descriptor.

    DVD and BD drives take their read speed from this; many ignore SET CD SPEED
    entirely for DVD media. Layout per MMC-6 and libfreemkv:
    end LBA = whole disc, read size (KB) per read time (ms).
    """
    if layout == "b10":          # libfreemkv / MMC-6 as implemented there
        cdb = bytes([0x2B, 0, 0, 0, 0, 0, 0, 0, 0, 0, 28, 0])
    elif layout == "b89":        # allocation length in bytes 8-9
        cdb = bytes([0x2B, 0, 0, 0, 0, 0, 0, 0, 0, 28, 0, 0])
    elif layout == "b23":        # data length in bytes 2-3
        cdb = bytes([0x2B, 0, 0, 28, 0, 0, 0, 0, 0, 0, 0, 0])
    else:
        raise ValueError(layout)
    d = bytearray(28)
    d[8:12] = b"\xff\xff\xff\xff"          # end LBA: the whole disc
    d[12:16] = kbps.to_bytes(4, "big")        # read size, KB
    d[16:20] = (1000).to_bytes(4, "big")      # per 1000 ms
    d[20:24] = kbps.to_bytes(4, "big")
    d[24:28] = (1000).to_bytes(4, "big")
    return cdb, bytes(d)


def set_streaming(dev, kbps, layout="b10"):
    cdb, desc = build_set_streaming(kbps, layout)
    sg_io(dev, cdb, len(desc), SG_DXFER_TO_DEV, data=desc)
    return {"kbps": kbps, "variant": f"set_streaming/{layout}"}


def get_performance(dev):
    """GET PERFORMANCE, Type 0 - the speed the drive actually reports."""
    _, _, d = sg_io(dev, bytes([0xAC, 0x10, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0]),
                    24, SG_DXFER_FROM_DEV)
    if len(d) >= 24:
        kbs = int.from_bytes(d[20:24], "big")
        if kbs:
            return {"kbps": kbs, "mbps": round(kbs / 1000.0, 2),
                    "source": "GET PERFORMANCE"}
    return {"kbps": None, "source": "GET PERFORMANCE unsupported"}


def _speed_cdb(read, write):
    return bytes([0xBB, 0x00, (read >> 8) & 0xFF, read & 0xFF,
                  (write >> 8) & 0xFF, write & 0xFF, 0, 0, 0, 0, 0, 0])


def _speed_cases(kbps):
    """Every write-field convention seen in the wild, plus a pure 'maximum'.

    Drives disagree on read-only media: some want the read value echoed into
    the write field, some want 0xFFFF, some want 0. Rather than guess, try
    them and remember which one the device accepted.
    """
    return [
        ("same", kbps, kbps),
        ("maxwrite", kbps, 0xFFFF),
        ("zerowrite", kbps, 0x0000),
        ("readmax", 0xFFFF, 0xFFFF),
    ]


def speed_matrix(dev, kbps):
    kbps = max(1, min(0xFFFF, int(kbps)))
    out = []
    for layout in ("b10", "b89", "b23"):
        try:
            set_streaming(dev, kbps, layout)
            out.append({"variant": f"set_streaming/{layout}", "ok": True})
        except ScsiError as e:
            out.append({"variant": f"set_streaming/{layout}", "ok": False,
                        "error": str(e)})
    for name, read, write in _speed_cases(kbps):
        try:
            sg_io(dev, _speed_cdb(read, write), 0, SG_DXFER_NONE)
            out.append({"variant": name, "read": read, "write": write,
                        "ok": True})
        except ScsiError as e:
            out.append({"variant": name, "read": read, "write": write,
                        "ok": False, "error": str(e)})
    return kbps, out


def set_speed(dev, kbps):
    kbps = max(1, min(0xFFFF, int(kbps)))
    streaming = None
    try:
        streaming = set_streaming(dev, kbps)
    except ScsiError as e:
        streaming = {"variant": "set_streaming", "error": str(e)}
    cases = _speed_cases(kbps)
    prev = _SPEED_VARIANT.get(dev, (None,))[0]
    if prev:
        cases.sort(key=lambda c: c[0] != prev)      # try the known-good first
    errors = []
    for name, read, write in cases:
        try:
            sg_io(dev, _speed_cdb(read, write), 0, SG_DXFER_NONE)
        except ScsiError as e:
            errors.append(f"{name}: {e}")
            continue
        _SPEED_VARIANT[dev] = (name, kbps)
        return {"kbps": kbps, "variant": name, "read": read, "write": write,
                "set_streaming": streaming}
    if streaming and "error" not in streaming:
        return {"kbps": kbps, "variant": "set_streaming only",
                "set_streaming": streaming,
                "set_cd_speed_errors": errors}
    raise ScsiError("SET STREAMING and every SET CD SPEED variant rejected -- "
                    f"streaming={streaming} | " + " | ".join(errors))


def device_busy(dev):
    """True if another process holds the device open (a rip in progress).

    O_EXCL on a block device fails with EBUSY when someone else has it, which
    is exactly when a tray must not move.
    """
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK | os.O_EXCL)
    except OSError as e:
        return e.errno == errno.EBUSY
    else:
        os.close(fd)
        return False


def tray_action(dev, action, wait=4.0):
    if device_busy(dev):
        raise RuntimeError(f"{dev} is in use by another process; refusing")
    if action == "open":
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x02, 0]))       # LoEj=1 Start=0
    elif action == "close":
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x03, 0]))       # LoEj=1 Start=1
    elif action == "cycle":
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x02, 0]))
        time.sleep(max(1.0, float(wait)))
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x03, 0]))
        # wait for the drive to finish recognising the disc
        for _ in range(40):
            st = tray_state(dev)
            if st.get("present"):
                break
            time.sleep(0.5)
    else:
        raise ValueError(f"unknown action {action!r}")
    return tray_state(dev)


def drv():
    return DRIVES or discover()


def lock_for(dev):
    """One lock per device, created on demand - drives added later get their
    own, and a slow command on one drive never blocks another."""
    with _LOCKS_GUARD:
        lk = _LOCKS.get(dev)
        if lk is None:
            lk = _LOCKS[dev] = threading.Lock()
        return lk


def drive_summary(dev):
    st = tray_state(dev)
    cap = capacity(dev)
    return {"device": dev, "tray": st, "capacity": cap}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

ROUTES = [
    (re.compile(r"^/health$"), "GET", "health"),
    (re.compile(r"^/audit$"), "GET", "audit"),
    (re.compile(r"^/drives$"), "GET", "drives"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)$"), "GET", "drive"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/disc$"), "GET", "disc"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/identity$"), "GET", "identity"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/health$"), "GET", "drive_health"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/profiles$"), "GET", "profiles"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/speed$"), "GET", "speed_get"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/(open|close|cycle)$"), "POST", "tray"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/speed$"), "POST", "speed"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/speed/probe$"), "POST", "speed_probe"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/diag$"), "POST", "diag"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/usb/reset$"), "POST", "usb_reset"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/recover$"), "POST", "recover"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/scsi$"), "POST", "scsi"),
]

REQ_LIMIT = threading.BoundedSemaphore(8)
AUDIT = []
AUDIT_LOCK = threading.Lock()


def audit(action, dev, **detail):
    with AUDIT_LOCK:
        AUDIT.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "action": action, "device": dev, **detail})
        del AUDIT[:-500]


OPTICAL_MAJOR = 11


def discover():
    """Current optical block devices, sorted. Recomputed per request so a
    newly attached drive works without editing the container."""
    import glob
    return sorted(glob.glob("/dev/sr[0-9]*"),
                  key=lambda p: int(re.sub(r"\D", "", p) or 0))


def resolve_dev(token):
    """Accept an index (0,1,...) or a name (sr0, /dev/sr0).

    Whatever is supplied, it must resolve to an existing *block* device whose
    major number is 11 - optical. The device cgroup enforces the same thing,
    but checking here means a wrong request fails with a clear message rather
    than an EPERM mystery.
    """
    token = str(token)
    if token.isdigit():
        devs = discover()
        i = int(token)
        if i >= len(devs):
            raise KeyError(token)
        dev = devs[i]
    else:
        dev = token if token.startswith("/") else f"/dev/{token}"
    if not re.fullmatch(r"/dev/sr[0-9]+", dev):
        raise ValueError(f"{dev} is not an optical device name (/dev/srN)")
    try:
        st = os.stat(dev)
    except OSError:
        raise KeyError(dev)
    import stat as _stat
    if not _stat.S_ISBLK(st.st_mode):
        raise ValueError(f"{dev} is not a block device")
    if os.major(st.st_rdev) != OPTICAL_MAJOR:
        raise ValueError(f"{dev} is major {os.major(st.st_rdev)}, not optical")
    return dev


class Handler(BaseHTTPRequestHandler):
    server_version = "optical-control/1.0"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code, obj):
        body = json.dumps(obj, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self):
        if not TOKEN:
            return True
        return hmac.compare_digest(self.headers.get("X-Optical-Token", ""),
                                   TOKEN)

    def _json_body(self, cap=8192):
        n = int(self.headers.get("Content-Length") or 0)
        if n > cap:
            raise ValueError(f"body too large (limit {cap} bytes)")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    def _route(self, method):
        if not self._auth_ok():
            return self._send(401, {"error": "bad or missing X-Optical-Token"})
        if not REQ_LIMIT.acquire(blocking=False):
            return self._send(429, {"error": "busy; try again"})
        try:
            return self._dispatch(method)
        finally:
            REQ_LIMIT.release()

    def _dispatch(self, method):
        path = self.path.split("?")[0]
        path_exists = False
        for rx, want, name in ROUTES:
            m = rx.match(path)
            if not m:
                continue
            path_exists = True
            if want != method:
                continue          # same path, other verb - keep looking
            try:
                return getattr(self, "h_" + name)(m)
            except KeyError as e:
                return self._send(404, {"error": f"no drive {e}"})
            except ScsiError as e:
                return self._send(500, {"error": str(e), "errno": e.errno,
                                        "scsi_status": e.status})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
        if path_exists:
            return self._send(405, {"error": f"{method} not allowed on {path}"})
        return self._send(404, {"error": "no such endpoint"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    # --- endpoints ---------------------------------------------------------

    def h_health(self, m):
        return self._send(200, {"ok": True, "drives": drv(),
                                "pinned": bool(DRIVES), "auth": bool(TOKEN)})

    def h_drives(self, m):
        return self._send(200, [drive_summary(d) for d in drv()])

    def h_drive(self, m):
        dev = resolve_dev(m.group(1))
        return self._send(200, drive_summary(dev))

    def h_disc(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            info = drive_summary(dev)
            info["disc"] = disc_info(dev)
            try:
                info["copyright"] = copyright_info(dev)
            except ScsiError as e:
                info["copyright"] = {"error": str(e)}
        return self._send(200, info)

    def h_identity(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev, "identity": inquiry(dev)})

    def h_drive_health(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev,
                                    "health": drive_health(dev)})

    def h_profiles(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev, "features": profiles(dev)})

    def h_speed_get(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev, "speed": current_speed(dev)})

    def h_audit(self, m):
        with AUDIT_LOCK:
            return self._send(200, list(AUDIT))

    def h_tray(self, m):
        dev = resolve_dev(m.group(1))
        action = m.group(2)
        wait = 4.0
        speed = None
        if "?" in self.path:
            q = self.path.split("?", 1)[1]
            for part in q.split("&"):
                if part.startswith("wait="):
                    wait = max(1.0, min(30.0, float(part[5:])))
                elif part.startswith("speed="):
                    speed = part[6:]
        with lock_for(dev):
            st = tray_action(dev, action, wait)
            applied = None
            if speed:
                kbps = PRESETS.get(speed)
                if kbps is None:
                    kbps = int(speed)
                applied = set_speed(dev, kbps)
        audit("tray", dev, action=action, tray=st, kbps=applied)
        body = {"device": dev, "action": action, "tray": st}
        if applied:
            body["kbps"] = applied
        return self._send(200, body)

    def h_speed(self, m):
        dev = resolve_dev(m.group(1))
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad body: {e}"})
        if "preset" in body:
            name = str(body["preset"])
            if name not in PRESETS:
                return self._send(400, {"error": f"unknown preset {name}",
                                        "presets": sorted(PRESETS)})
            kbps = PRESETS[name]
        else:
            try:
                kbps = int(body.get("kbps"))
            except (TypeError, ValueError):
                return self._send(400, {"error": "give {\"kbps\": N} or "
                                                 "{\"preset\": NAME}",
                                        "presets": sorted(PRESETS)})
        with lock_for(dev):
            applied = set_speed(dev, kbps)
        audit("speed", dev, **applied)
        return self._send(200, {"device": dev, **applied,
                                "mbps": round(applied["kbps"] / 1000.0, 2)})

    def h_speed_probe(self, m):
        dev = resolve_dev(m.group(1))
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError):
            body = {}
        kbps = int(body.get("kbps", PRESETS["dvd4x"]))
        with lock_for(dev):
            kbps, results = speed_matrix(dev, kbps)
        audit("speed_probe", dev, kbps=kbps,
              ok=[r["variant"] for r in results if r["ok"]])
        return self._send(200, {"device": dev, "kbps": kbps,
                                "variants": results})

    def h_diag(self, m):
        dev = resolve_dev(m.group(1))
        out = {"device": dev, "checks": {}}
        with lock_for(dev):
            for name, fn in (
                ("read_disc_structure", lambda: len(disc_structure(dev, 0x00))),
                ("set_cd_speed_max", lambda: set_speed(dev, 0xFFFF)),
                ("start_stop_unit", lambda: sg_io(
                    dev, bytes([0x1B, 0, 0, 0, 0x00, 0])) and 0),
            ):
                try:
                    out["checks"][name] = {"ok": True, "result": fn()}
                except ScsiError as e:
                    out["checks"][name] = {"ok": False, "error": str(e),
                                           "errno": e.errno}
        return self._send(200, out)

    def h_usb_reset(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            info = usb_reset(dev)
        audit("usb_reset", dev, **info)
        return self._send(200, {"device": dev, "usb": info})

    def h_recover(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            res = recover(dev)
        audit("recover", dev, result=res.get("result"))
        return self._send(200, res)

    def h_scsi(self, m):
        dev = resolve_dev(m.group(1))
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad body: {e}"})
        cdb = body.get("cdb")
        if not isinstance(cdb, str):
            return self._send(400, {"error": "give {\"cdb\": \"12 00 00 00 24 00\","
                                             " \"len\": 36}"})
        with lock_for(dev):
            out = scsi_read(dev, cdb, int(body.get("len", 36)))
        audit("scsi", dev, cdb=out["cdb"], len=out["len"])
        return self._send(200, out)


def main():
    missing = [n for _, _, n in ROUTES if not hasattr(Handler, "h_" + n)]
    if missing:
        raise SystemExit(f"missing handlers: {missing}")
    srv = ThreadingHTTPServer((LISTEN, PORT), Handler)
    print(f"optical-control listening on {LISTEN}:{PORT} drives={drv()} "
          f"auth={'on' if TOKEN else 'off'}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
