# Puppeteer

Control an iPhone from a VNC viewer on Linux. USB carries screenshots.
Bluetooth LE carries keyboard and mouse input. Both connections are required.

```text
iPhone -- USB --> vnc.py -- localhost:5900 --> VNC viewer
iPhone <-- BLE -- bluez_hid.py <-- vnc.py <-- keys and pointer
```

## Setup

You need iOS 17.4 or later, a USB data cable, and a Bluetooth adapter
(`hci0`) that supports LE advertising in peripheral mode. The original
setup used iOS 18.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/).
On Ubuntu 24.04, run these commands from the repository root.

```sh
sudo apt install bluez python3-dbus python3-gi usbmuxd libimobiledevice-utils tigervnc-viewer
sudo systemctl enable --now bluetooth
./run check
```

`./run check` installs the locked Python dependencies through uv and checks
the host tools. BlueZ uses the system Python for D-Bus and GLib.

### USB

Connect only the intended phone. Unlock it, run `idevicepair pair`, tap
**Trust** and repeat the command if prompted.

Enable **Settings → Privacy & Security → Developer Mode**, restart and
confirm on the phone. If the switch is missing, first run
`uv run --locked pymobiledevice3 amfi reveal-developer-mode`.

```sh
idevice_id -l
uv run --locked pymobiledevice3 mounter auto-mount
```

Save the USB identifier (UDID) printed by the first command. The second
may download a developer disk image.

### Bluetooth

Enable **Settings → Accessibility → Touch → AssistiveTouch** on the phone.
Start `bluetoothctl` on the laptop and enter

```text
power on
agent on
default-agent
pairable on
discoverable on
```

Run `./run pair` in a second terminal. Select **Puppeteer** on the phone
under Bluetooth or **AssistiveTouch → Devices → Bluetooth Devices**.
Confirm only the intended pairing. Back in `bluetoothctl`, run

```text
devices Bonded
discoverable off
pairable off
quit
```

Save the iPhone's Bluetooth address. Stop `./run pair` with Ctrl+C.

## Connect

Use the Bluetooth address and USB UDID of the same phone. Keep it unlocked.

```sh
./run AA:BB:CC:DD:EE:FF 00008020-0000000000000000
```

Once the keyboard and both pointer reports are subscribed, the launcher
prints **Ready**. In another terminal, run

```sh
vncviewer -FullColor 127.0.0.1::5900
```

The server accepts one RFB 3.8 viewer on loopback without a password.
Use a trusted computer. Press Ctrl+C in the launcher terminal to stop.

Super maps to Command on a US keyboard. Click, drag and scroll use
AssistiveTouch. Drag scaling is approximate and tuned for an iPhone XR.
Clipboard sync is disabled.

For browser access, install `novnc` and `websockify`, then run
`websockify --web=/usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900`.
Open [noVNC](http://127.0.0.1:6080/vnc.html) and click **Connect**.
Stop this unauthenticated proxy separately with Ctrl+C.

## Troubleshooting

- **Waiting for subscriptions** — Reconnect to the laptop by hostname in
  iPhone Bluetooth settings. Restart the launcher if it timed out.
- **Capture stopped** — Reconnect the viewer after rotation or a USB
  interruption. Repeat the mount command after a phone reboot.
- **HID socket in use** — Check `pgrep -af bluez_hid.py` before removing
  a stale `/run/user/$(id -u)/puppeteer-hid.sock`.

Run `./tests/run` to test the VNC protocol and input reports without a phone.
