"""
Local, single-viewer RFB 3.8 server for an iPhone.
"""

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
from struct import pack, unpack

from PIL import Image
from pymobiledevice3.exceptions import PasswordRequiredError
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot

SOCKET = f"/run/user/{os.getuid()}/puppeteer-hid.sock"
VERSION = b"RFB 003.008\n"
FORMAT = ">BBBBHHHBBB3x"
DEFAULT = pack(FORMAT, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)

# RFB uses X11 keysyms. The iPhone expects USB HID usages and a modifier byte.
CTRL, SHIFT, ALT, COMMAND = 1, 2, 4, 8
MODIFIERS = {
    0xFFE1: SHIFT, 0xFFE2: SHIFT,
    0xFFE3: CTRL, 0xFFE4: CTRL,
    0xFFE7: COMMAND, 0xFFE8: COMMAND,  # Meta
    0xFFE9: ALT, 0xFFEA: ALT,
    0xFFEB: COMMAND, 0xFFEC: COMMAND,  # Super
}
KEYS = {
    0xFF08: 0x2A,  # Backspace
    0xFF09: 0x2B,  # Tab
    0xFF0D: 0x28,  # Return
    0xFF8D: 0x28,  # Keypad Enter
    0xFF1B: 0x29,  # Escape
    0xFFFF: 0x4C,  # Delete
    0x20: 0x2C,    # Space
    **dict(enumerate(range(0x3A, 0x46), 0xFFBE)),  # F1–F12
    # Home, Left, Up, Right, Down, Page Up, Page Down, End
    **dict(enumerate((0x4A, 0x50, 0x52, 0x4F, 0x51, 0x4B, 0x4E, 0x4D), 0xFF50)),
}
SHIFTED = set()
for start, plain, shifted in (
    (0x04, "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
    (0x1E, "1234567890", "!@#$%^&*()"),
    (0x2D, "-=[]\\", "_+{}|"),
    (0x33, ";'`,./", ':"~<>?'),
):
    for usage, (key, alt) in enumerate(zip(plain, shifted, strict=True), start):
        KEYS[ord(key)] = KEYS[ord(alt)] = usage
        SHIFTED.add(ord(alt))


async def hid(command):
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_unix_connection(SOCKET)
        try:
            writer.write(command.encode() + b"\n")
            reply = json.loads(await reader.readline())
            if not reply["ok"]:
                raise RuntimeError(reply["error"])
            return reply
        finally:
            writer.close()
            await writer.wait_closed()


class Input:
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.mods = set()
        self.pressed_at = 0
        self.buttons = 0
        self.position = None

    async def key(self, down, symbol):
        if symbol in MODIFIERS:
            if down:
                self.mods.add(symbol)
            else:
                self.mods.discard(symbol)
        elif down and symbol in KEYS:
            modifier = SHIFT if symbol in SHIFTED else 0
            for key in self.mods:
                modifier |= MODIFIERS[key]
            await hid(f"KEY {modifier} {KEYS[symbol]}")
            if not self.mods and 33 <= symbol <= 126:
                await asyncio.sleep(0.016)

    async def pointer(self, mask, x, y):
        point = min(x, self.width - 1), min(y, self.height - 1)
        if self.position != point:
            if self.buttons & 1:
                # AssistiveTouch tracks relative movement while dragging.
                dx = round((point[0] - self.position[0]) * 0.76)
                dy = round((point[1] - self.position[1]) * 0.76)
                await hid(f"MOVE {dx} {dy}")
            else:
                ax = round(point[0] * 32767 / (self.width - 1))
                ay = round(point[1] * 32767 / (self.height - 1))
                await hid(f"MOVETO {ax} {ay}")
            self.position = point
        for bit, button in ((1, "LEFT"), (2, "MIDDLE"), (4, "RIGHT")):
            if (mask ^ self.buttons) & bit:
                if bit == 1:
                    loop = asyncio.get_running_loop()
                    if mask & bit:
                        await asyncio.sleep(0.09)
                        self.pressed_at = loop.time()
                    else:
                        await asyncio.sleep(max(0, self.pressed_at + 0.12 - loop.time()))
                await hid(("MOUSEDOWN " if mask & bit else "MOUSEUP ") + button)
        if mask & ~self.buttons & 24:
            for _ in range(3):
                await hid(f"SCROLL {3 if mask & 8 else -3} 0")
        if self.buttons & 1 and not mask & 1:
            self.position = None
        self.buttons = mask


def pixels(png, size, fmt, rect):
    bits, _, endian, true, r, g, b, rs, gs, bs = unpack(FORMAT, fmt)
    if not true or bits != 32 or (r, g, b) != (255, 255, 255) or sorted((rs, gs, bs)) != [0, 8, 16]:
        raise ValueError("Select full color (32 bits per pixel) in the viewer")
    order = "".join(channel for _, channel in sorted(zip((rs, gs, bs), "RGB")))
    mode = "X" + order[::-1] if endian else order + "X"
    x, y, w, h = rect
    with Image.open(io.BytesIO(png)) as image:
        if image.size != size:
            raise ValueError("Screen size changed. Reconnect the viewer.")
        rgb = image.crop((x, y, x + w, y + h)).convert("RGB")
        if mode in {"BGRX", "RGBX", "XRGB", "XBGR"}:
            return rgb.tobytes("raw", mode)
        # Pillow has no raw packer for layouts with red or blue in the middle.
        channels = dict(zip("RGB", rgb.split()))
        channels["X"] = Image.new("L", rgb.size)
        return Image.merge("RGBA", [channels[c] for c in mode]).tobytes()


async def session(reader, writer, camera):
    read = reader.readexactly
    # A stalled handshake would otherwise monopolize the single viewer slot.
    async with asyncio.timeout(10):
        writer.write(VERSION)
        if await read(12) != VERSION:
            raise ValueError("RFB 3.8 required")
        writer.write(b"\x01\x01")
        if await read(1) != b"\x01":
            return
        writer.write(bytes(4))
        await read(1)
    png = await asyncio.wait_for(camera.get_screenshot(), 6)
    with Image.open(io.BytesIO(png)) as image:
        size = image.size
    inputs = Input(*size)
    writer.write(pack(">HH", *size) + DEFAULT + pack(">I", 6) + b"iPhone")
    updates = asyncio.Queue(maxsize=2)

    async def frames():
        nonlocal png
        while True:
            rect, fmt = await updates.get()
            if png is None:
                png = await asyncio.wait_for(camera.get_screenshot(), 6)
            data = await asyncio.to_thread(pixels, png, size, fmt, rect)
            png = None
            writer.write(pack(">xxHHHHHi", 1, *rect, 0))
            writer.write(data)
            await writer.drain()

    async def messages():
        fmt = DEFAULT
        while True:
            kind = (await read(1))[0]
            if kind == 0:  # SetPixelFormat
                fmt = (await read(19))[3:]
            elif kind == 2:  # SetEncodings (raw is always available)
                count, = unpack(">xH", await read(3))
                await read(count * 4)
            elif kind == 3:  # FramebufferUpdateRequest
                x, y, w, h = unpack(">xHHHH", await read(9))
                if not w or not h or x + w > size[0] or y + h > size[1]:
                    raise ValueError("Invalid framebuffer request")
                await updates.put(((x, y, w, h), fmt))
            elif kind == 4:
                await inputs.key(*unpack(">BxxI", await read(7)))
            elif kind == 5:
                await inputs.pointer(*unpack(">BHH", await read(5)))
            elif kind == 6:  # Discard clipboard data
                length, = unpack(">xxxI", await read(7))
                if length > 1048576:
                    raise ValueError("Clipboard too large")
                await read(length)
            else:
                raise ValueError(f"Unsupported RFB message {kind}")

    async with asyncio.TaskGroup() as group:
        group.create_task(frames())
        group.create_task(messages())


async def main(udid, port):
    lock = asyncio.Lock()

    async def client(reader, writer):
        if lock.locked():
            writer.close()
            return
        async with lock:
            try:
                async with UserspaceRsdTunnel(serial=udid, autopair=False,
                                              remotepairing_fallback=False) as rsd:
                    async with DvtProvider(rsd) as dvt, Screenshot(dvt) as camera:
                        await session(reader, writer, camera)
            except* (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            except* PasswordRequiredError:
                logging.error("Unlock the iPhone and reconnect the viewer.")
            except* Exception:
                logging.exception("VNC connection ended")
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await hid("RELEASE")

    print("Waiting for Bluetooth keyboard and pointer subscriptions...")
    for _ in range(60):
        try:
            status = await hid("STATUS")
            if all(status["reports"].values()):
                break
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        await asyncio.sleep(1)
    else:
        raise SystemExit("Check the HID daemon and reconnect the iPhone in Bluetooth settings.")
    async with await asyncio.start_server(client, "127.0.0.1", port) as server:
        print(f"Ready. Connect with: vncviewer -FullColor 127.0.0.1::{port}")
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", required=True)
    parser.add_argument("--port", type=int, default=5900)
    args = parser.parse_args()
    try:
        asyncio.run(main(args.udid, args.port))
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        raise SystemExit(f"VNC startup failed: {exc}") from None
