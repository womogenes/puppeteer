import asyncio
import io
import itertools
import unittest
from struct import pack
from unittest.mock import AsyncMock, Mock, call, patch

from PIL import Image

import vnc


def screenshot():
    buffer = io.BytesIO()
    image = Image.new("RGB", (3, 2))
    image.putpixel((2, 1), (10, 20, 30))
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class PixelsTests(unittest.TestCase):
    def test_channel_order_and_crop(self):
        for shifts in itertools.permutations((0, 8, 16)):
            for endian in (0, 1):
                with self.subTest(shifts=shifts, endian=endian):
                    fmt = pack(vnc.FORMAT, 32, 24, endian, 1, 255, 255, 255, *shifts)
                    data = vnc.pixels(screenshot(), (3, 2), fmt, (2, 1, 1, 1))
                    pixel = int.from_bytes(data, "big" if endian else "little")
                    self.assertEqual(len(data), 4)
                    self.assertEqual([pixel >> s & 255 for s in shifts], [10, 20, 30])

    def test_rotation(self):
        with self.assertRaisesRegex(ValueError, "Reconnect"):
            vnc.pixels(screenshot(), (2, 3), vnc.DEFAULT, (0, 0, 1, 1))

    def test_low_color(self):
        with self.assertRaisesRegex(ValueError, "full color"):
            vnc.pixels(screenshot(), (3, 2), bytes(16), (0, 0, 1, 1))


class ViewerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = asyncio.StreamReader()
        self.writer = Mock(drain=AsyncMock())
        self.camera = Mock(get_screenshot=AsyncMock(return_value=screenshot()))
        self.reader.feed_data(vnc.VERSION + b"\x01\x01")

    async def test_handshake_and_raw_update(self):
        sent = asyncio.Event()
        self.writer.drain.side_effect = sent.set
        self.reader.feed_data(pack(">BBHHHH", 3, 0, 2, 1, 1, 1))
        # A new pixel format must only affect subsequent requests.
        self.reader.feed_data(bytes(4) + pack(vnc.FORMAT, 32, 24, 1, 1, 255, 255, 255, 16, 8, 0))
        task = asyncio.create_task(vnc.session(self.reader, self.writer, self.camera))
        try:
            await asyncio.wait_for(sent.wait(), 2)
            stream = b"".join(write.args[0] for write in self.writer.write.call_args_list)
            handshake = vnc.VERSION + b"\x01\x01" + bytes(4)
            desktop = pack(">HH", 3, 2) + vnc.DEFAULT + pack(">I", 6) + b"iPhone"
            update = pack(">BBHHHHHi", 0, 0, 1, 2, 1, 1, 1, 0) + bytes([30, 20, 10, 0])
            self.assertEqual(stream, handshake + desktop + update)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_reject_out_of_bounds_update(self):
        self.reader.feed_data(pack(">BBHHHH", 3, 0, 2, 1, 2, 1))
        with self.assertRaises(ExceptionGroup) as caught:
            await vnc.session(self.reader, self.writer, self.camera)
        self.assertRegex(str(caught.exception.exceptions[0]), "Invalid framebuffer")

    @patch("vnc.hid")
    async def test_command_key_and_release(self, hid):
        inputs = vnc.Input(100, 200)
        await inputs.key(True, 0xffeb)
        await inputs.key(True, ord("c"))
        await inputs.key(False, ord("c"))
        await inputs.key(False, 0xffeb)
        await inputs.key(True, ord("c"))
        self.assertEqual(hid.await_args_list, [call("KEY 8 6"), call("KEY 0 6")])

    @patch("vnc.hid")
    async def test_shifted_punctuation(self, hid):
        inputs = vnc.Input(100, 200)
        await inputs.key(True, ord("+"))
        await inputs.key(True, ord("|"))
        await inputs.key(True, ord("?"))
        self.assertEqual(hid.await_args_list, [call("KEY 2 46"), call("KEY 2 49"), call("KEY 2 56")])

    @patch("vnc.asyncio.sleep")
    @patch("vnc.hid")
    async def test_drag_and_reposition(self, hid, sleep):
        inputs = vnc.Input(101, 201)
        await inputs.pointer(1, 0, 0)
        await inputs.pointer(1, 100, 200)
        await inputs.pointer(0, 100, 200)
        await inputs.pointer(0, 100, 200)
        self.assertEqual(hid.await_args_list, [
            call("MOVETO 0 0"), call("MOUSEDOWN LEFT"), call("MOVE 76 152"),
            call("MOUSEUP LEFT"), call("MOVETO 32767 32767"),
        ])
