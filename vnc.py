"""Local, single-viewer RFB 3.8 server for an iPhone."""
import argparse
import asyncio
import base64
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
MODS = {0xffe1: "SHIFT", 0xffe2: "SHIFT", 0xffe3: "CTRL", 0xffe4: "CTRL",
        0xffe7: "CMD", 0xffe8: "CMD", 0xffe9: "ALT", 0xffea: "ALT",
        0xffeb: "CMD", 0xffec: "CMD"}
KEYS = {0xff08: "BACKSPACE", 0xff09: "TAB", 0xff0d: "ENTER", 0xff1b: "ESC",
        0xffff: "DELETE", 0xff8d: "ENTER", 32: "SPACE",
        **dict(enumerate("HOME LEFT UP RIGHT DOWN PAGEUP PAGEDOWN END".split(), 0xff50)),
        **{0xffbd + n: f"F{n}" for n in range(1, 13)}}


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
        if symbol in MODS:
            (self.mods.add if down else self.mods.discard)(symbol)
            return
        if not down:
            return
        mods = {MODS[key] for key in self.mods}
        key = KEYS.get(symbol)
        if 33 <= symbol <= 126:
            key = chr(symbol)
            if not mods:
                encoded = base64.b64encode(key.encode()).decode()
                await hid(f"TYPE64 8 {encoded}")
                return
            if key == "+":
                mods.add("SHIFT")
                key = "="
            if key.isupper():
                mods.add("SHIFT")
            key = key.lower()
        if key:
            await hid("CHORD " + "+".join([*sorted(mods), key]))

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
        return image.crop((x, y, x+w, y+h)).convert("RGB").tobytes("raw", mode)


async def session(reader, writer, camera):
    read = reader.readexactly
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
    fmt = DEFAULT
    updates = asyncio.Queue(maxsize=2)

    async def frames():
        nonlocal png
        while True:
            rect = await updates.get()
            if png is None:
                png = await asyncio.wait_for(camera.get_screenshot(), 6)
            data = await asyncio.to_thread(pixels, png, size, fmt, rect)
            png = None
            writer.write(pack(">xxHHHHHi", 1, *rect, 0))
            writer.write(data)
            await writer.drain()

    async def messages():
        nonlocal fmt
        while True:
            kind = (await read(1))[0]
            if kind == 0:
                fmt = (await read(19))[3:]
            elif kind == 2:
                count, = unpack(">xH", await read(3))
                await read(count * 4)
            elif kind == 3:
                x, y, w, h = unpack(">xHHHH", await read(9))
                if not w or not h or x+w > size[0] or y+h > size[1]:
                    raise ValueError("Invalid framebuffer request")
                await updates.put((x, y, w, h))
            elif kind == 4:
                await inputs.key(*unpack(">BxxI", await read(7)))
            elif kind == 5:
                await inputs.pointer(*unpack(">BHH", await read(5)))
            elif kind == 6:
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
        print(f"Listening on 127.0.0.1:{port}")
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
