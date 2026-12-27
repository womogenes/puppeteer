"""Serve the project's keyboard and mouse reports over the laptop's Bluetooth."""

import argparse
import base64
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import struct
import sys
import threading
import time

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

BLUEZ = "org.bluez"
PROPS = "org.freedesktop.DBus.Properties"
OBJECTS = "org.freedesktop.DBus.ObjectManager"
SERVICE = BLUEZ + ".GattService1"
CHAR = BLUEZ + ".GattCharacteristic1"
DESC = BLUEZ + ".GattDescriptor1"
AD = BLUEZ + ".LEAdvertisement1"
ROOT = "/org/local/iphone_hid"
AD_PATH = ROOT + "_advertisement"


def uuid(short):
    return f"0000{short:04x}-0000-1000-8000-00805f9b34fb"


# HID report IDs 1 (keyboard), 2 (relative mouse), 3 (absolute pointer).
REPORT_MAP = bytes.fromhex("""
05 01 09 06 a1 01 85 01 05 07 19 e0 29 e7 15 00 25 01 75 01 95 08 81 02
95 01 75 08 81 01 95 05 75 01 05 08 19 01 29 05 91 02 95 01 75 03 91 01
95 06 75 08 15 00 25 65 05 07 19 00 29 65 81 00 c0 05 01 09 02 a1 01 85
02 09 01 a1 00 05 09 19 01 29 05 15 00 25 01 95 05 75 01 81 02 95 01 75
03 81 01 05 01 09 30 09 31 09 38 15 81 25 7f 75 08 95 03 81 06 05 0c 0a
38 02 95 01 81 06 c0 c0 05 01 09 02 a1 01 85 03 09 01 a1 00 05 09 19 01
29 05 15 00 25 01 95 05 75 01 81 02 95 01 75 03 81 01 05 01 09 30 09 31
15 00 26 ff 7f 75 10 95 02 81 02 c0 c0
""")


class NotPermitted(dbus.DBusException):
    _dbus_error_name = BLUEZ + ".Error.NotPermitted"


class InvalidOffset(dbus.DBusException):
    _dbus_error_name = BLUEZ + ".Error.InvalidOffset"


class Attribute(dbus.service.Object):
    def __init__(self, app, path, interface, properties):
        super().__init__(app.bus, path)
        self.path = path
        self.app = app
        self.interface = interface
        self.properties = properties
        app.objects[path] = {interface: properties}

    @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return self.properties if interface == self.interface else {}


class Value(Attribute):
    def __init__(self, app, path, interface, number, parent, flags, value):
        properties = {"UUID": uuid(number), "Flags": dbus.Array(flags, signature="s")}
        properties["Service" if interface == CHAR else "Characteristic"] = dbus.ObjectPath(parent)
        if "notify" in flags:
            properties["NotifyAcquired"] = dbus.Boolean(False)
        super().__init__(app, path, interface, properties)
        self.value = value

    def read(self, options):
        self.app.check_peer(options)
        offset = int(options.get("offset", 0))
        if offset > len(self.value):
            raise InvalidOffset()
        return dbus.ByteArray(self.value[offset:])


class Descriptor(Value):
    @dbus.service.method(DESC, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return self.read(options)


class Characteristic(Value):
    def __init__(self, app, path, number, parent, flags, value):
        super().__init__(app, path, CHAR, number, parent, flags, value)
        self.channel = None

    @dbus.service.method(CHAR, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return self.read(options)

    @dbus.service.method(CHAR, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        self.app.check_peer(options)
        if options.get("offset", 0) or len(value) != 1:
            raise NotPermitted("Expected one byte")
        self.value = bytes(value)

    @dbus.service.method(CHAR, in_signature="a{sv}", out_signature="hq")
    def AcquireNotify(self, options):
        self.app.check_peer(options)
        local, remote = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with remote:
            fd = dbus.types.UnixFd(remote.fileno())
        local.setblocking(False)
        if self.channel is not None:
            self.channel.close()
        self.channel = local
        self.value = bytes(len(self.value))
        print(f"iPhone subscribed to {self.path.rsplit('/', 1)[-1]}", flush=True)
        return fd, dbus.UInt16(options["mtu"])

    @dbus.service.method(CHAR)
    def StartNotify(self):
        raise NotPermitted("A device-specific notification channel is required")

    @property
    def ready(self):
        if self.channel is None:
            return False
        try:
            data = self.channel.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return True
        except OSError:
            data = b""
        if data:
            return True
        self.channel.close()
        self.channel = None
        return False

    def send(self, report):
        if not self.ready:
            raise RuntimeError("iPhone has not subscribed to this HID report")
        self.channel.sendall(report)
        self.value = report


class HidApplication(dbus.service.Object):
    def __init__(self, bus, peer):
        super().__init__(bus, ROOT)
        self.bus = bus
        self.peer = peer
        self.objects = {}
        self.attributes = []
        self.buttons = 0
        self.position = None

        hid = self.service("hid", 0x1812)
        self.characteristic(hid, "information", 0x2A4A, ["encrypt-read"], b"\x11\x01\x00\x01")
        self.characteristic(hid, "report_map", 0x2A4B, ["encrypt-read"], REPORT_MAP)
        self.characteristic(hid, "control_point", 0x2A4C, ["write-without-response", "encrypt-write"], b"\0")

        self.keyboard = self.report(hid, "keyboard", 1, 1, 8)
        self.report(hid, "keyboard_leds", 1, 2, 1)
        self.relative = self.report(hid, "relative_pointer", 2, 1, 5)
        self.absolute = self.report(hid, "absolute_pointer", 3, 1, 5)

        battery = self.service("battery", 0x180F)
        self.characteristic(battery, "level", 0x2A19, ["read"], bytes([100]))

    def check_peer(self, options):
        if self.peer and options.get("device") != self.peer:
            raise NotPermitted("Unexpected Bluetooth peer")

    @dbus.service.method(OBJECTS, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        return self.objects

    def service(self, name, number):
        path = f"{ROOT}/{name}"
        self.attributes.append(Attribute(self, path, SERVICE, {
            "UUID": uuid(number), "Primary": dbus.Boolean(True),
        }))
        return path

    def characteristic(self, parent, name, number, flags, value):
        characteristic = Characteristic(self, f"{parent}/{name}", number, parent, flags, value)
        self.attributes.append(characteristic)
        return characteristic

    def report(self, parent, name, report_id, report_type, length):
        flags = ["encrypt-read", "notify", "encrypt-notify"] if report_type == 1 else [
            "encrypt-read", "write-without-response", "encrypt-write",
        ]
        report = self.characteristic(parent, name, 0x2A4D, flags, bytes(length))
        path = report.path
        self.attributes.append(Descriptor(self, f"{path}/reference", DESC, 0x2908,
                                          path, ["encrypt-read"], bytes((report_id, report_type))))
        return report

    def status(self):
        reports = {name: report.ready for name, report in (
            ("keyboard", self.keyboard), ("relative_pointer", self.relative),
            ("absolute_pointer", self.absolute),
        )}
        if not any(reports.values()):
            self.buttons = 0
            self.position = None
        return {"ok": True, "ble_connected": any(reports.values()), "reports": reports}

    def tap(self, modifier, usages):
        self.keyboard.send(bytes([modifier, 0, *usages]).ljust(8, b"\0"))
        try:
            time.sleep(0.022)
        finally:
            self.keyboard.send(bytes(8))

    def pointer(self, buttons, position):
        if position is None:
            self.relative.send(bytes([buttons, 0, 0, 0, 0]))
        else:
            self.absolute.send(struct.pack("<BHH", buttons, *position))
        self.buttons = buttons
        self.position = position

    def move(self, x=0, y=0, wheel=0, pan=0):
        remaining = [x, y, wheel, pan]
        while any(remaining):
            chunk = [max(-127, min(127, value)) for value in remaining]
            self.relative.send(struct.pack("<Bbbbb", self.buttons, *chunk))
            self.position = None
            remaining = [total - part for total, part in zip(remaining, chunk)]
            time.sleep(0.008)

    def command(self, command):
        verb, _, args = command.strip().partition(" ")
        if verb == "STATUS":
            return self.status()
        if verb == "TYPE64":
            interval, encoded = args.split()
            delay = max(8, min(1000, int(interval))) / 1000
            keys = [ascii_key(char) for char in base64.b64decode(encoded, validate=True).decode("ascii")]
            for modifier, usage in keys:
                self.tap(modifier, [usage])
                time.sleep(delay + 0.008)
        elif verb in {"TAP", "CHORD"}:
            modifier, usages = chord(args)
            self.tap(modifier, usages)
        elif verb == "MOVETO":
            x, y = map(int, args.split())
            if not (0 <= x <= 32767 and 0 <= y <= 32767):
                raise ValueError("Coordinates must be between 0 and 32767")
            self.pointer(self.buttons, (x, y))
        elif verb in {"MOVE", "SCROLL"}:
            first, second = map(int, args.split())
            if verb == "MOVE":
                self.move(x=first, y=second)
            else:
                self.move(wheel=first, pan=second)
        elif verb in {"CLICK", "MOUSEDOWN", "MOUSEUP"}:
            mask = BUTTONS.get(args.lower())
            if not mask:
                raise ValueError(f"Unknown button: {args}")
            if verb in {"CLICK", "MOUSEDOWN"}:
                self.pointer(self.buttons | mask, self.position)
            if verb == "CLICK":
                time.sleep(0.024)
            if verb in {"CLICK", "MOUSEUP"}:
                self.pointer(self.buttons & ~mask, self.position)
        elif verb == "RELEASE":
            if self.keyboard.ready:
                self.keyboard.send(bytes(8))
            if self.position is not None and self.absolute.ready:
                self.pointer(0, self.position)
            elif self.relative.ready:
                self.pointer(0, None)
        else:
            raise ValueError(f"Unknown command: {verb}")
        return {"ok": True}


MODIFIERS = {"CTRL": 1, "CONTROL": 1, "SHIFT": 2, "ALT": 4, "OPTION": 4,
             "GUI": 8, "CMD": 8, "COMMAND": 8, "META": 8}
KEYS = {"ENTER": 0x28, "RETURN": 0x28, "ESC": 0x29, "ESCAPE": 0x29,
        "BACKSPACE": 0x2A, "TAB": 0x2B, "SPACE": 0x2C, "CAPSLOCK": 0x39,
        **{f"F{number}": 0x39 + number for number in range(1, 13)},
        **dict(zip("HOME PAGEUP DELETE END PAGEDOWN RIGHT LEFT DOWN UP".split(), range(0x4A, 0x53)))}
BUTTONS = {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}
ASCII_KEYS = {
    **{key: (0, index) for index, key in enumerate("abcdefghijklmnopqrstuvwxyz", 4)},
    **{key: (2, index) for index, key in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ", 4)},
    **{key: (0, index) for index, key in enumerate("1234567890", 0x1E)},
    **{key: (2, index) for index, key in enumerate("!@#$%^&*()", 0x1E)},
    **{key: (0, index) for index, key in enumerate("-=[]\\", 0x2D)},
    **{key: (2, index) for index, key in enumerate("_+{}|", 0x2D)},
    **{key: (0, index) for index, key in enumerate(";'\x60,./", 0x33)},
    **{key: (2, index) for index, key in enumerate(':"~<>?', 0x33)},
    "\n": (0, 0x28), "\r": (0, 0x28), "\t": (0, 0x2B), " ": (0, 0x2C),
}


def ascii_key(key):
    try:
        return ASCII_KEYS[key]
    except KeyError:
        raise ValueError(f"Unsupported US keyboard character: {key!r}") from None


def chord(args):
    modifier = 0
    usages = []
    for raw in ("+",) if args == "+" else args.split("+"):
        key = raw.strip().upper()
        if key in MODIFIERS:
            modifier |= MODIFIERS[key]
        elif key in KEYS:
            usages.append(KEYS[key])
        else:
            shift, usage = ascii_key(raw.strip().lower())
            modifier |= shift
            usages.append(usage)
    if len(usages) > 6:
        raise ValueError("At most six non-modifier keys are allowed")
    return modifier, usages


class Advertisement(dbus.service.Object):
    def __init__(self, bus, name):
        super().__init__(bus, AD_PATH)
        self.name = name

    @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return {
            "Type": "peripheral", "ServiceUUIDs": dbus.Array([uuid(0x1812)], signature="s"),
            "LocalName": self.name, "Appearance": dbus.UInt16(0x03C1),
            "Discoverable": dbus.Boolean(True),
        } if interface == AD else {}

    @dbus.service.method(AD)
    def Release(self):
        pass


class Commands(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            request = self.rfile.readline(8193)
            if not request.endswith(b"\n"):
                return
            response = self.server.app.command(request.decode("utf-8"))
        except (OSError, RuntimeError, ValueError) as exc:
            response = {"ok": False, "error": str(exc)}
        with contextlib.suppress(OSError):
            self.wfile.write(json.dumps(response).encode() + b"\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pair", action="store_true", help="Advertise for first pairing with input disabled")
    mode.add_argument("--peer", help="Bluetooth address of the bonded iPhone")
    parser.add_argument("--adapter", default="hci0")
    parser.add_argument("--name", default=socket.gethostname().split(".", 1)[0])
    args = parser.parse_args()
    if args.peer and not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", args.peer):
        parser.error("--peer must be a Bluetooth address")

    runtime = Path(f"/run/user/{os.getuid()}")
    endpoint = runtime / "puppeteer-hid.sock"
    adapter_path = f"/org/bluez/{args.adapter}"
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    adapter = bus.get_object(BLUEZ, adapter_path)
    gatt = dbus.Interface(adapter, BLUEZ + ".GattManager1")
    advertising = dbus.Interface(adapter, BLUEZ + ".LEAdvertisingManager1")
    peer = None
    if args.peer:
        peer = f"{adapter_path}/dev_{args.peer.upper().replace(':', '_')}"
        peer_properties = dbus.Interface(bus.get_object(BLUEZ, peer), PROPS)
        if not peer_properties.Get(BLUEZ + ".Device1", "Bonded"):
            parser.error("--peer needs an existing Bluetooth bond")
    app = HidApplication(bus, peer)
    advertisement = Advertisement(bus, args.name)
    loop = GLib.MainLoop()
    options = dbus.Dictionary({}, signature="sv")
    failures = []
    registered = []

    def failed(error):
        failures.append(str(error))
        loop.quit()

    def advertising_ready():
        registered.append((advertising.UnregisterAdvertisement, AD_PATH))
        print(f"Advertising {args.name}. Waiting for the iPhone to subscribe.", flush=True)

    def gatt_ready():
        registered.append((gatt.UnregisterApplication, ROOT))
        advertising.RegisterAdvertisement(AD_PATH, options, reply_handler=advertising_ready,
                                          error_handler=failed)

    restart = False

    def check_reports():
        # Give a transient disconnect five seconds to recover before advertising anew.
        if not all(app.status()["reports"].values()):
            GLib.timeout_add_seconds(5, recheck)
        return True

    def recheck():
        nonlocal restart
        if not all(app.status()["reports"].values()):
            print("HID subscriptions lost. Restarting Bluetooth advertisement.", flush=True)
            restart = True
            loop.quit()
        return False

    def shutdown(*_):
        loop.quit()
        return False

    with contextlib.ExitStack() as cleanup:
        if peer:
            previous_umask = os.umask(0o077)
            try:
                server = socketserver.UnixStreamServer(str(endpoint), Commands)
            finally:
                os.umask(previous_umask)
            cleanup.callback(endpoint.unlink, missing_ok=True)
            cleanup.enter_context(server)
            server.app = app
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cleanup.callback(server.shutdown)
            GLib.timeout_add_seconds(60, check_reports)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, shutdown)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, shutdown)
        try:
            gatt.RegisterApplication(ROOT, options, reply_handler=gatt_ready, error_handler=failed)
            loop.run()
        finally:
            for unregister, path in reversed(registered):
                with contextlib.suppress(dbus.DBusException):
                    unregister(path)
    if restart:
        os.execv(sys.executable, [sys.executable, *sys.argv])
    if failures:
        raise SystemExit(failures[0])


if __name__ == "__main__":
    main()
