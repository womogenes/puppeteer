# Puppeteer

Control one iPhone from a Linux laptop. USB carries screen captures. The
laptop advertises a Bluetooth LE keyboard and mouse through BlueZ. Both
connections are required. No ESP32, AirPlay or iPhone app is needed.

## Prepare the laptop

Use Ubuntu 24.04 with a BLE adapter that supports peripheral mode and
advertising. Run as your desktop user. The default adapter is hci0.
The USB tunnel targets recent iOS versions with CoreDeviceProxy support
(iOS 17.4+). The original setup used iOS 18.

```sh
sudo apt install bluez python3-dbus python3-gi python3-venv usbmuxd libimobiledevice-utils tigervnc-viewer
sudo systemctl enable --now bluetooth
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Connect USB

Connect only the intended iPhone with a data cable. Unlock it, run
`idevicepair pair`, accept **Trust** on the phone and repeat if prompted.
Enable **Settings → Privacy & Security → Developer Mode**, restart and
confirm on the phone. If the switch is missing, first run
`.venv/bin/pymobiledevice3 amfi reveal-developer-mode`.

```sh
idevice_id -l
.venv/bin/pymobiledevice3 mounter auto-mount
```

Save the USB identifier (UDID) printed by the first command. The second
may download a developer disk image. Repeat the mount after a phone reboot
if capture fails.

## Pair Bluetooth once

Enable **Settings → Accessibility → Touch → AssistiveTouch** on the phone.
In a laptop terminal start `bluetoothctl` and enter these commands. Keep it
open to confirm the pairing request.

```text
power on
agent on
default-agent
pairable on
discoverable on
```

In a second terminal run the following from this directory.

```sh
/usr/bin/python3 bluez_hid.py --pair --name Puppeteer
```

On the iPhone select **Puppeteer** under Bluetooth or AssistiveTouch →
Devices → Bluetooth Devices. Confirm only the intended pairing. In
bluetoothctl run `devices Bonded` and record the iPhone's Bluetooth address.
Run `discoverable off` and `pairable off`, then quit bluetoothctl.
Stop pairing mode with Ctrl+C. It accepts new subscriptions but has no
input socket. Normal mode permits only the specified bonded device.

## Run

Replace both placeholders with the identifiers for the same phone.
Keep it unlocked for capture. If needed, tap the laptop in iPhone
Bluetooth settings to reconnect. Normal mode advertises the laptop hostname.

```sh
./run AA:BB:CC:DD:EE:FF YOUR_USB_UDID
```

Once all three HID reports are subscribed, open another terminal and run
`vncviewer -FullColor 127.0.0.1::5900`. Use Ctrl+C in the first terminal to
stop both processes. The daemon re-advertises if two checks five seconds
apart find missing subscriptions. If you killed it abruptly, check that
no daemon is running before removing a stale
`/run/user/$(id -u)/puppeteer-hid.sock`.

For optional browser access, install `novnc websockify` with apt and run
`websockify --web=/usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900`.
Open [noVNC](http://127.0.0.1:6080/vnc.html) and click Connect. Stop
websockify when done. Both listeners are unauthenticated. Keep them on
loopback and use only on a trusted laptop.

The server supports one RFB 3.8 viewer, raw full-color frames, US keyboard
taps and shortcuts (Super maps to Command), clicks, drags and wheel input.
Clipboard sync is disabled. Reconnect after rotation or a USB interruption.
Drag scaling is approximate and was tuned for an iPhone XR. A Bluetooth
“Connected” label alone does not guarantee all three input subscriptions.
