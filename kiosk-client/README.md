# Kiosk client (Raspberry Pi / Linux)

`install.sh` turns a small Linux device with a screen into a dedicated Hall Pass room screen.
At power-on it boots straight into a full-screen browser showing the kiosk page, with no desktop, address bar or
mouse-driven menus.

Works on **Raspberry Pi OS** (Bookworm or newer, Lite recommended), **Debian 12+**, and **Ubuntu 22.04+**.
That covers Raspberry Pi 4/5, Rock Pi and Orange Pi boards running those systems, as well as ordinary PCs and thin clients.

## Set one up

1. Flash the OS. For Raspberry Pi, use Raspberry Pi Imager → *Raspberry Pi OS Lite*. In Imager's settings, set Wi-Fi and enable SSH.
2. On the device (over SSH or with a keyboard), run the command shown under **Setup → Kiosk devices**:

   ```bash
   curl -fsSL https://hallpass.yourdistrict.org/kiosk-client/install.sh \
     | sudo bash -s -- https://hallpass.yourdistrict.org
   ```

   (If `curl` is missing: `sudo apt install -y curl`.)
3. Within a minute the screen shows a pairing code. Scan its QR code with your phone, or enter the code under
   **Setup → Kiosk devices**, and pick the room. Reboots keep it paired.

### Options (add at the end of the command)

| Option | What it does |
|---|---|
| `--rotate 90` | Rotate the screen for portrait monitors (`0`, `90`, `180`, `270`) |
| `--reboot-at 03:30` | Reboot every night at that time |
| `--keep-desktop` | Don't turn off an existing desktop/login screen |
| `--no-start` | Set everything up but start the kiosk only at the next boot |

## What it sets up

- Packages: `cage` (a minimal Wayland compositor made for single-app kiosks), Chromium, `wlr-randr`, and fonts.
  Ubuntu gets Chromium as a snap; Debian and Raspberry Pi OS get the normal package.
- A locked-down user `hallpass` (no password, no sudo) that runs the browser.
- `hallpass-kiosk.service`, which starts the kiosk on the screen (tty1) at boot and restarts it if it ever closes.
  At start it waits up to 2 minutes for the network and the server. If the server goes down later, the kiosk page
  shows a "Can't reach the server" banner and keeps retrying.
- An existing desktop login screen is disabled (unless `--keep-desktop`), so the kiosk owns the screen.
- Settings live in `/etc/hallpass-kiosk.conf`; the browser profile and kiosk cookie in `/var/lib/hallpass-kiosk`.

## Day-to-day

| Task | How |
|---|---|
| Get to a text console on the device | `Ctrl+Alt+F2` (back to the kiosk: `Ctrl+Alt+F1`) |
| Restart the kiosk screen | `sudo systemctl restart hallpass-kiosk` |
| See its logs | `journalctl -u hallpass-kiosk -f` |
| Move it to another room | **Unpair** it under Setup → Kiosk devices, then pair it again |
| Change rotation | Edit `ROTATE=` in `/etc/hallpass-kiosk.conf`, then restart the kiosk |
| Remove everything | `sudo hallpass-kiosk-uninstall` (add `--purge` to also delete the kiosk user and profile), then reboot |

Keep the OS updated as usual (`sudo apt update && sudo apt full-upgrade`). Chromium security updates come
through the normal package updates.
