"""ADALM-Pluto: find it, tell which firmware it runs, and flash the F5OEO PlutoDVB2 or the Analog Devices firmware.

A Pluto shows up as a USB drive ("PlutoSDR") holding info.html and config.txt. Its firmware writes them at every boot:
info.html has a table with the model (from the device tree, e.g. "Analog Devices PlutoSDR Rev.C (Z7010-AD9363A)"), the
serial number and the build ("v0.40" for Analog Devices, "0.5.16.7" for PlutoDVB2); config.txt has the IP address under
[NETWORK]. PlutoDVB2 also runs an MQTT broker on port 1883 (its DATV modulator is controlled through it); the Analog Devices
firmware does not.

Flashing is the documented mass-storage update: copy pluto.frm to the drive, eject it, and the Pluto writes it to its flash
(the blue LED flashes rapidly, up to about two minutes) and reboots. A .frm is the firmware image followed by 33 bytes: the
MD5 of everything before them and a newline. The Pluto checks that itself; this module checks it, and the SHA-256 of the
pinned download, before anything is copied. Only a genuine ADALM-Pluto (Rev.B/Rev.C, which includes Rev.D) is flashed:
Pluto+, LibreSDR, AntSDR and other clones need other images and could be left unbootable.
"""
import ctypes
import hashlib
import html
import io
import os
import re
import shutil
import socket
import string
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import paths

FIRMWARES = {
    "plutodvb2": {
        "label": "F5OEO PlutoDVB2 0.5.16.7 (DATV)",
        "build": "0.5.16.7",
        "url": "https://github.com/F5OEO/plutosdr-fw/releases/download/PlutoDVB2_0.5.16.7/plutosdr-fw-0.5.16.7.zip",
        "zip_sha256": "a657c650ba01223dcf3c45af344856923fdb9cdfdafab58bd881649c51b827b5",
        "frm_sha256": "22f55d322770e6789ec865cf18c2b37a898ce0e3011e29a2bb50800cd83fecaf",
    },
    "adi": {
        "label": "Analog Devices v0.40 (standard)",
        "build": "v0.40",
        "url": "https://github.com/analogdevicesinc/plutosdr-fw/releases/download/v0.40/plutosdr-fw-v0.40.zip",
        "zip_sha256": "b8a4ff9f4a8483e09f205925f75769b9dfea03e50a3e8da2f317539905658bb6",
        "frm_sha256": "78a50850b4ad4a4b59b967efae40c8eaa4cac4acfaca21e8ec464894af67978a",
    },
}
GENUINE = re.compile(r"Analog Devices PlutoSDR Rev\.[BC] \(Z7010-AD936[34]A?\)")
MQTT_PORT = 1883
FLASH_MINUTES = 6          # copy + eject + writing (about 2 min) + reboot, with room to spare
CACHE = paths.DATA / "firmware-downloads"

_lock = threading.Lock()
flash = {"state": "idle", "firmware": "", "drive": "", "serial": "", "percent": 0, "message": "", "error": ""}


# ---------------------------------------------------------------- what is plugged in

def parse_info(text):
    """{model, serial, build} from info.html (empty strings for what is not there)."""
    def cell(pattern):
        m = re.search(pattern, text, re.S | re.I)
        return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
    return {"model": cell(r"<th>\s*Model\s*</th>\s*<th>(.*?)</th>"),
            "serial": cell(r"<td>\s*Serial\s*</td>\s*<td>(.*?)</td>"),
            "build": cell(r"<td>\s*Build\s*</td>\s*<td>(.*?)</td>")}


def parse_ip(config_text):
    """The Pluto's own address: "ipaddr = ..." (not ipaddr_host / _eth / _wlan), default 192.168.2.1."""
    m = re.search(r"^\s*ipaddr\s*=\s*([0-9]{1,3}(?:\.[0-9]{1,3}){3})\s*$", config_text, re.M)
    return m.group(1) if m else "192.168.2.1"


def firmware_kind(build):
    """'adi' (v0.xx), 'plutodvb2' (0.5.x and later), 'tezuka', or 'unknown'."""
    b = build.strip().lower()
    if "tezuka" in b:
        return "tezuka"
    if re.fullmatch(r"v\d+\.\d+.*", b):
        return "adi"
    m = re.fullmatch(r"(\d+)\.(\d+)(?:\.\d+)*.*", b)
    if m and (int(m.group(1)), int(m.group(2))) >= (0, 5):
        return "plutodvb2"
    return "unknown"


def _roots():
    """Drive roots that could be a Pluto (Windows: every drive letter that exists)."""
    if os.name == "nt":
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        return [f"{letter}:\\" for i, letter in enumerate(string.ascii_uppercase) if mask >> i & 1 and letter not in "AB"]
    return []


def _mqtt_up(ip, timeout=0.6):
    try:
        with socket.create_connection((ip, MQTT_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def describe(root, info_text, config_text, mqtt):
    info = parse_info(info_text)
    kind = firmware_kind(info["build"])
    genuine = bool(GENUINE.fullmatch(info["model"]))
    ip = parse_ip(config_text)
    if kind == "plutodvb2":
        summary = "PlutoDVB2: DATV transmit possible" + ("" if mqtt else " (MQTT not answering yet)")
    elif kind == "adi":
        summary = "Analog Devices firmware: receive only; flash PlutoDVB2 to transmit DATV"
    elif kind == "tezuka":
        summary = "Tezuka firmware: no DATV on a PlutoSDR; flash PlutoDVB2 to transmit DATV"
    else:
        summary = "unknown firmware"
    return {"drive": root, "model": info["model"], "serial": info["serial"], "build": info["build"], "kind": kind,
            "ip": ip, "mqtt": mqtt, "genuine": genuine, "datv_tx": kind == "plutodvb2", "summary": summary,
            "flashable": genuine, "why_not": "" if genuine else "not a genuine ADALM-Pluto: flash it with its own maker's tool"}


def find(roots=None, mqtt_check=True):
    """Every Pluto drive that is plugged in, described."""
    found = []
    for root in roots if roots is not None else _roots():
        base = Path(root)
        try:
            info = (base / "info.html").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "ADALM-PLUTO" not in info and "PlutoSDR" not in info:
            continue
        try:
            config = (base / "config.txt").read_text(encoding="utf-8", errors="replace")
        except OSError:
            config = ""
        ip = parse_ip(config)
        found.append(describe(str(root), info, config, _mqtt_up(ip) if mqtt_check else False))
    return found


# ---------------------------------------------------------------- firmware files

def check_frm(data):
    """True if the .frm's own MD5 trailer matches its contents (what the Pluto checks before writing)."""
    if len(data) < 1024 or not data.endswith(b"\n"):
        return False
    return hashlib.md5(data[:-33]).hexdigest().encode() == data[-33:-1]


def fetch(kind, progress=lambda done, total: None, opener=urllib.request.urlopen):
    """The pinned firmware zip (downloaded once, then kept in firmware-downloads/) -> verified pluto.frm bytes."""
    fw = FIRMWARES[kind]
    CACHE.mkdir(parents=True, exist_ok=True)
    zip_path = CACHE / fw["url"].rsplit("/", 1)[1]
    if not zip_path.is_file() or hashlib.sha256(zip_path.read_bytes()).hexdigest() != fw["zip_sha256"]:
        partial = zip_path.with_suffix(".part")
        with opener(fw["url"], timeout=60) as response, open(partial, "wb") as out:
            total, done = int(response.headers.get("Content-Length") or 0), 0
            while True:
                block = response.read(1 << 16)
                if not block:
                    break
                out.write(block)
                done += len(block)
                progress(done, total)
        if hashlib.sha256(partial.read_bytes()).hexdigest() != fw["zip_sha256"]:
            partial.unlink()
            raise ValueError("the downloaded firmware does not match its pinned SHA-256: nothing was copied")
        partial.replace(zip_path)
    with zipfile.ZipFile(zip_path) as z:
        frm = z.read("pluto.frm")
    if hashlib.sha256(frm).hexdigest() != fw["frm_sha256"] or not check_frm(frm):
        raise ValueError("pluto.frm in the firmware zip failed its check: nothing was copied")
    return frm


# ---------------------------------------------------------------- eject (Windows)

def eject(root):
    """Lock, dismount and eject the drive, as Explorer's Eject does: the Pluto starts writing its flash only then."""
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    k.CreateFileW.restype = wintypes.HANDLE
    k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.CreateFileW("\\\\.\\" + root[0] + ":", 0xC0000000, 3, None, 3, 0, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise OSError("cannot open the drive to eject it (error %d)" % ctypes.get_last_error())
    returned = wintypes.DWORD()
    io_ = lambda code, buf=None, size=0: k.DeviceIoControl(handle, code, buf, size, None, 0, ctypes.byref(returned), None)
    try:
        for _ in range(20):                           # FSCTL_LOCK_VOLUME: wait until nothing holds a file open
            if io_(0x00090018):
                break
            time.sleep(0.5)
        else:
            raise OSError("the drive is in use: close Explorer windows on it, then eject it by hand")
        io_(0x00090020)                               # FSCTL_DISMOUNT_VOLUME (writes everything out)
        allow = ctypes.c_ubyte(0)
        io_(0x002D4804, ctypes.byref(allow), 1)       # IOCTL_STORAGE_MEDIA_REMOVAL: allow removal
        if not io_(0x002D4808):                       # IOCTL_STORAGE_EJECT_MEDIA
            raise OSError("eject refused (error %d): eject the PlutoSDR drive in Explorer now" % ctypes.get_last_error())
    finally:
        k.CloseHandle(handle)


# ---------------------------------------------------------------- flashing

def snapshot():
    with _lock:
        return dict(flash)


def _set(**changes):
    with _lock:
        flash.update(changes)


def start(kind, drive, finder=find, fetcher=fetch, ejector=eject, wait=time.sleep):
    """Check everything, then flash in a background thread. Raises ValueError with a message for the page."""
    if kind not in FIRMWARES:
        raise ValueError("unknown firmware")
    with _lock:
        if flash["state"] in ("downloading", "copying", "ejecting", "flashing"):
            raise ValueError("a Pluto is already being flashed")
    pluto = next((p for p in finder(mqtt_check=False) if p["drive"] == drive), None)
    if pluto is None:
        raise ValueError("that Pluto drive is not there any more: press Check again")
    if not pluto["genuine"]:
        raise ValueError("not flashed: '%s' is %s" % (pluto["model"] or "this device", pluto["why_not"]))
    _set(state="downloading", firmware=kind, drive=drive, serial=pluto["serial"], percent=0, error="",
         message="downloading " + FIRMWARES[kind]["label"])
    threading.Thread(target=_run, args=(kind, pluto, finder, fetcher, ejector, wait), daemon=True).start()


def _run(kind, pluto, finder, fetcher, ejector, wait):
    fw, drive = FIRMWARES[kind], pluto["drive"]
    try:
        frm = fetcher(kind, progress=lambda done, total: _set(percent=round(40 * done / total) if total else 10))
        need = len(frm) + (1 << 20)
        if shutil.disk_usage(drive).free < need:
            raise ValueError("not enough room on the Pluto drive (%d MB needed): unplug and replug the Pluto, then try again"
                             % (need >> 20))
        _set(state="copying", percent=45, message="copying pluto.frm to the Pluto")
        with open(Path(drive) / "pluto.frm", "wb") as out:
            for i in range(0, len(frm), 1 << 20):
                out.write(frm[i:i + (1 << 20)])
                _set(percent=45 + round(25 * (i + (1 << 20)) / len(frm)))
            out.flush()
            os.fsync(out.fileno())
        _set(state="ejecting", percent=72, message="ejecting the Pluto drive")
        ejector(drive)
        _set(state="flashing", percent=75,
             message="the Pluto is writing its flash: DO NOT UNPLUG while the blue LED flashes rapidly (up to 2 minutes)")
        started = time.monotonic()
        deadline, gone = started + FLASH_MINUTES * 60, False
        while time.monotonic() < deadline:
            wait(3)
            _set(percent=75 + min(24, round(24 * (time.monotonic() - started) / 150)))
            back = [p for p in finder(mqtt_check=False) if p["serial"] == pluto["serial"]]
            if not back:
                gone = True                             # ejected / rebooting
                continue
            if gone:                                    # only a Pluto that went away and came back has been flashed
                if back[0]["build"] == fw["build"]:
                    _set(state="done", percent=100, message="done: the Pluto now runs " + fw["label"])
                else:
                    _set(state="error", error="the Pluto rebooted but still reports '%s': the update did not take. "
                         "Unplug it, plug it in again and retry; if it keeps failing see the DFU recovery note" % back[0]["build"])
                return
        _set(state="error", error="the Pluto did not come back within %d minutes. If its LED stopped flashing, unplug "
             "and replug it, then press Check again" % FLASH_MINUTES)
    except Exception as error:                          # shown on the page; the Pluto is untouched unless ejected
        _set(state="error", error=str(error))
