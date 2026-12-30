import unittest
from unittest.mock import Mock, call, patch

import bluez_hid as hid


class ReportTests(unittest.TestCase):
    def test_shortcut_sends_press_and_release(self):
        app = Mock()
        hid.HidApplication.tap(app, 10, 6)
        self.assertEqual(app.keyboard.send.call_args_list, [
            call(bytes([10, 0, 6, 0, 0, 0, 0, 0])), call(bytes(8)),
        ])

    def test_invalid_key(self):
        with self.assertRaises(ValueError):
            hid.HidApplication.command(Mock(), "KEY 256 6")

    def test_bonded_peer_required(self):
        app = Mock(peer="/dev/expected")
        hid.HidApplication.check_peer(app, {"device": app.peer})
        for options in ({}, {"device": "/dev/other"}):
            with self.assertRaises(hid.NotPermitted):
                hid.HidApplication.check_peer(app, options)

    @patch("bluez_hid.time.sleep")
    def test_relative_motion_preserves_button_and_distance(self, sleep):
        app = Mock(buttons=1)
        hid.HidApplication.move(app, x=200, y=-150)
        reports = [args[0][0] for args in app.relative.send.call_args_list]
        self.assertEqual(reports, [bytes([1, 127, 129, 0, 0]), bytes([1, 73, 233, 0, 0])])

    def test_invalid_absolute_position(self):
        with self.assertRaises(ValueError):
            hid.HidApplication.command(Mock(), "MOVETO 32768 0")
