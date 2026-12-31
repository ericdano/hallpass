#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Hall Pass kiosk setup
#
# Turns a Raspberry Pi / Rock Pi / Orange Pi / any Linux box running
# Raspberry Pi OS, Debian 12+ or Ubuntu 22.04+ into a dedicated hall pass kiosk:
# it boots straight into a full-screen browser showing the room screen.
# On first start the screen shows a pairing code; an admin pairs it to a room.
#
# Usage (as root):
#   install.sh SERVER_URL [options]      e.g. install.sh https://hallpass.example.org
# Options:
#   --rotate 0|90|180|270   rotate the screen (portrait monitors)
#   --reboot-at HH:MM       reboot every night at this time (e.g. 03:30)
#   --keep-desktop          don't disable an existing desktop/login screen
#   --no-start              set everything up but don't start the kiosk now
#
# After install:
#   hallpass-kiosk-uninstall      undo everything this script set up
#   Ctrl+Alt+F2                    switch to a text console (Ctrl+Alt+F1 to go back)
# ---------------------------------------------------------------------------
set -euo pipefail

KIOSK_USER=hallpass
STATE_DIR=/var/lib/hallpass-kiosk
CONF=/etc/hallpass-kiosk.conf
SERVICE=hallpass-kiosk.service

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
usage() {
  cat <<'EOT'
Usage: sudo bash install.sh SERVER_URL [options]

  SERVER_URL              the Hall Pass address, e.g. https://hallpass.example.org
  --rotate 0|90|180|270   rotate the screen (portrait monitors)
  --reboot-at HH:MM       reboot every night at this time, e.g. 03:30
  --keep-desktop          don't turn off an existing desktop/login screen
  --no-start              set up, but don't start the kiosk now
EOT
  exit "${1:-0}"
}

# ---------------------------------------------------------------- arguments
SERVER="" ROTATE=0 REBOOT_AT="" KEEP_DESKTOP=0 NO_START=0
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage 0 ;;
    --server) SERVER="${2:-}"; shift 2 ;;
    --rotate) ROTATE="${2:-}"; shift 2 ;;
    --reboot-at) REBOOT_AT="${2:-}"; shift 2 ;;
    --keep-desktop) KEEP_DESKTOP=1; shift ;;
    --no-start) NO_START=1; shift ;;
    http://*|https://*) SERVER="$1"; shift ;;
    *) die "Unknown option: $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "Run as root, e.g.: sudo bash install.sh ..."

[ -n "$SERVER" ] || die "Give the Hall Pass address, e.g. https://hallpass.example.org"
SERVER="${SERVER%/}"
SERVER="${SERVER%/device}"
case "$SERVER" in http://*|https://*) ;; *) die "--server must start with https:// or http://" ;; esac
case "$ROTATE" in 0|90|180|270) ;; *) die "--rotate must be 0, 90, 180 or 270" ;; esac
if [ -n "$REBOOT_AT" ] && ! [[ "$REBOOT_AT" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
  die "--reboot-at must look like 03:30"
fi

HAVE_SYSTEMD=0
[ -d /run/systemd/system ] && HAVE_SYSTEMD=1

# ---------------------------------------------------------------- OS detection
[ -r /etc/os-release ] || die "Can't read /etc/os-release; only Debian-based systems are supported."
# shellcheck disable=SC1091
. /etc/os-release
OS_ID="${ID:-unknown}"; OS_LIKE="${ID_LIKE:-}"
case " $OS_ID $OS_LIKE " in
  *" debian "*|*" ubuntu "*|*" raspbian "*) ;;
  *) die "Unsupported OS '$OS_ID'. Use Raspberry Pi OS, Debian or Ubuntu." ;;
esac
IS_UBUNTU=0
case " $OS_ID $OS_LIKE " in *" ubuntu "*) IS_UBUNTU=1 ;; esac
log "Setting up kiosk for $SERVER on ${PRETTY_NAME:-$OS_ID} ($(uname -m))"

# ---------------------------------------------------------------- packages
export DEBIAN_FRONTEND=noninteractive
log "Installing packages (this can take a few minutes)…"
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  cage wlr-randr curl ca-certificates dbus libpam-systemd \
  fonts-dejavu-core fonts-noto-color-emoji >/dev/null

# (no pipe into grep -q: with pipefail its early exit counts as a failure)
has_candidate() { [[ "$(apt-cache policy "$1" 2>/dev/null)" =~ Candidate:\ [0-9] ]]; }

BROWSER="" BROWSER_KIND=""
if [ "$IS_UBUNTU" -eq 0 ]; then
  # Debian / Raspberry Pi OS ship a real Chromium .deb. On Raspberry Pi OS prefer the
  # Pi's own build (chromium-browser; on newer releases it just pulls in chromium).
  PKGS="chromium chromium-browser"
  grep -rqs "raspberrypi" /etc/apt/sources.list /etc/apt/sources.list.d/ && PKGS="chromium-browser chromium"
  for pkg in $PKGS; do
    if has_candidate "$pkg"; then
      apt-get install -y -qq --no-install-recommends "$pkg" >/dev/null
      for bin in /usr/bin/chromium /usr/bin/chromium-browser; do
        [ -x "$bin" ] && { BROWSER="$bin"; BROWSER_KIND=deb; break; }
      done
      [ -n "$BROWSER" ] && break
    fi
  done
else
  # On Ubuntu, Chromium is only available as a snap
  command -v snap >/dev/null || apt-get install -y -qq snapd >/dev/null
  if [ "$HAVE_SYSTEMD" -eq 1 ]; then
    snap list chromium >/dev/null 2>&1 || snap install chromium
    [ -x /snap/bin/chromium ] && { BROWSER=/snap/bin/chromium; BROWSER_KIND=snap; }
  fi
fi
[ -n "$BROWSER" ] || die "Couldn't install Chromium on this system."
log "Browser: $BROWSER ($BROWSER_KIND)"

# ---------------------------------------------------------------- kiosk user
if ! id "$KIOSK_USER" >/dev/null 2>&1; then
  log "Creating user '$KIOSK_USER' (no password, no sudo)"
  useradd --create-home --home-dir "/home/$KIOSK_USER" --shell /usr/sbin/nologin \
          --comment "hallpass kiosk" "$KIOSK_USER"
fi
for grp in video render input audio; do
  getent group "$grp" >/dev/null && usermod -aG "$grp" "$KIOSK_USER"
done
install -d -m 0750 -o "$KIOSK_USER" -g "$KIOSK_USER" "$STATE_DIR"

# ---------------------------------------------------------------- config
log "Writing $CONF"
cat >"$CONF" <<EOF
# hallpass kiosk settings. After editing: sudo systemctl restart $SERVICE
SERVER="$SERVER"
BROWSER="$BROWSER"
BROWSER_KIND="$BROWSER_KIND"
ROTATE="$ROTATE"
EOF
chmod 0644 "$CONF"

# ---------------------------------------------------------------- session script
cat >/usr/local/bin/hallpass-kiosk-session <<'EOF'
#!/bin/sh
# Runs inside cage as the kiosk user: rotate screen, wait for server, launch browser.
. /etc/hallpass-kiosk.conf
STATE=/var/lib/hallpass-kiosk

if [ "${ROTATE:-0}" != 0 ] && command -v wlr-randr >/dev/null; then
  for out in $(wlr-randr 2>/dev/null | awk '/^[^ ]/{print $1}'); do
    wlr-randr --output "$out" --transform "$ROTATE" || true
  done
fi

# Wait (up to ~2 minutes) for the network and the Hall Pass server.
i=0
while [ "$i" -lt 60 ] && ! curl -fsS -o /dev/null --max-time 3 "$SERVER/health"; do
  sleep 2; i=$((i + 1))
done

URL="$SERVER/device"

if [ "$BROWSER_KIND" = deb ]; then
  PROFILE="$STATE/chromium"
  # After a power cut, don't show "Restore pages?" or a crash bubble.
  PREFS="$PROFILE/Default/Preferences"
  [ -f "$PREFS" ] && sed -i 's/"exited_cleanly":false/"exited_cleanly":true/; s/"exit_type":"[^"]*"/"exit_type":"Normal"/' "$PREFS"
  set -- --user-data-dir="$PROFILE"
else
  set --   # snap: must use its default profile inside the snap's home folder
fi

exec "$BROWSER" "$@" \
  --kiosk --no-first-run --noerrdialogs --disable-infobars \
  --disable-session-crashed-bubble --disable-features=Translate,TranslateUI,MediaRouter \
  --overscroll-history-navigation=0 --disable-pinch --password-store=basic \
  --check-for-update-interval=31536000 --ozone-platform=wayland \
  "$URL"
EOF
chmod 0755 /usr/local/bin/hallpass-kiosk-session

# ---------------------------------------------------------------- uninstall helper
cat >/usr/local/bin/hallpass-kiosk-uninstall <<EOF
#!/bin/sh
# Removes the kiosk setup. Add --purge to also delete the kiosk user and browser profile.
set -e
[ "\$(id -u)" -eq 0 ] || { echo "Run with sudo." >&2; exit 1; }
systemctl disable --now $SERVICE hallpass-kiosk-reboot.timer 2>/dev/null || true
rm -f /etc/systemd/system/$SERVICE /etc/systemd/system/hallpass-kiosk-reboot.timer \\
      /etc/systemd/system/hallpass-kiosk-reboot.service /etc/pam.d/hallpass-kiosk
if [ -f $STATE_DIR/display-manager-was-enabled ]; then
  systemctl enable display-manager.service 2>/dev/null || true
  systemctl set-default graphical.target
fi
systemctl daemon-reload
systemctl start getty@tty1.service 2>/dev/null || true
if [ "\$1" = --purge ]; then
  userdel -r $KIOSK_USER 2>/dev/null || true
  rm -rf $STATE_DIR
fi
rm -f $CONF /usr/local/bin/hallpass-kiosk-session /usr/local/bin/hallpass-kiosk-activate
rm -f /usr/local/bin/hallpass-kiosk-uninstall
echo "Kiosk removed. Reboot to get the normal login back."
EOF
chmod 0755 /usr/local/bin/hallpass-kiosk-uninstall

# ---------------------------------------------------------------- systemd: cage on tty1
cat >/etc/pam.d/hallpass-kiosk <<'EOF'
auth     required pam_unix.so nullok
account  required pam_unix.so
session  required pam_unix.so
session  required pam_systemd.so
EOF

cat >/etc/systemd/system/$SERVICE <<EOF
[Unit]
Description=hallpass kiosk (full-screen browser on tty1)
After=systemd-user-sessions.service plymouth-quit-wait.service getty@tty1.service
After=dbus.socket systemd-logind.service network-online.target
Wants=dbus.socket systemd-logind.service network-online.target
Conflicts=getty@tty1.service
ConditionPathExists=/dev/tty0

[Service]
Type=simple
User=$KIOSK_USER
PAMName=hallpass-kiosk
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=yes
StandardInput=tty-fail
StandardOutput=journal
StandardError=journal
UtmpIdentifier=tty1
UtmpMode=user
Environment=XDG_SESSION_TYPE=wayland
# -d: no window decorations  -s: allow Ctrl+Alt+F<n> to reach a text console
ExecStart=/usr/bin/cage -d -s -- /usr/local/bin/hallpass-kiosk-session
Restart=always
RestartSec=3

[Install]
WantedBy=graphical.target
EOF

if [ -n "$REBOOT_AT" ]; then
  cat >/etc/systemd/system/hallpass-kiosk-reboot.service <<'EOF'
[Unit]
Description=Nightly reboot of the hallpass kiosk

[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl reboot
EOF
  cat >/etc/systemd/system/hallpass-kiosk-reboot.timer <<EOF
[Unit]
Description=Nightly reboot of the hallpass kiosk at $REBOOT_AT

[Timer]
OnCalendar=*-*-* $REBOOT_AT:00

[Install]
WantedBy=timers.target
EOF
fi

# ---------------------------------------------------------------- enable
if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  systemctl daemon-reload
  if [ "$KEEP_DESKTOP" -eq 0 ] && systemctl is-enabled display-manager.service >/dev/null 2>&1; then
    log "Turning off the desktop login screen (use --keep-desktop to keep it)"
    touch "$STATE_DIR/display-manager-was-enabled"
    systemctl disable display-manager.service >/dev/null 2>&1 || true
  fi
  systemctl set-default graphical.target >/dev/null
  systemctl enable "$SERVICE" >/dev/null
  [ -n "$REBOOT_AT" ] && systemctl enable --now hallpass-kiosk-reboot.timer >/dev/null
  if [ "$NO_START" -eq 0 ]; then
    if systemctl is-active --quiet display-manager.service; then
      log "A desktop is still running. Reboot to start the kiosk: sudo reboot"
    else
      log "Starting the kiosk on the screen now…"
      systemctl restart "$SERVICE"
    fi
  fi
else
  warn "systemd isn't running (container?), so the kiosk service wasn't enabled."
fi

cat <<EOF

$(printf '\033[1;32m')Kiosk installed.$(printf '\033[0m')
  Server:       $SERVER
  Pairing:      the screen shows a code; pair it in Hall Pass under Setup > Kiosk devices
  Rotation:     $ROTATE°$([ -n "$REBOOT_AT" ] && echo "
  Nightly reboot: $REBOOT_AT")

  Settings:     $CONF  (then: sudo systemctl restart $SERVICE)
  Logs:         journalctl -u $SERVICE -f
  Console:      Ctrl+Alt+F2  (Ctrl+Alt+F1 returns to the kiosk)
  Undo:         sudo hallpass-kiosk-uninstall
EOF
