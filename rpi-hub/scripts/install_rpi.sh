#!/usr/bin/env bash
set -euo pipefail

# Xteink X4C Raspberry Pi Hub installer (Raspberry Pi OS / Debian 12+)
# Usage: sudo bash scripts/install_rpi.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TARGET_USER="${SUDO_USER:-$(id -un)}"
SERVICE_NAME="rpi-hub"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root: sudo bash ${BASH_SOURCE[0]}" >&2
  exit 1
fi

if ! id "${TARGET_USER}" >/dev/null 2>&1; then
  echo "Target user '${TARGET_USER}' does not exist" >&2
  exit 1
fi

TARGET_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6)"

echo "[1/6] Installing system packages (bluez, network-manager, python3-venv, dbus)..."
apt-get update -qq
apt-get install -y --no-install-recommends \
  bluez \
  network-manager \
  dbus \
  python3 \
  python3-venv \
  python3-pip \
  libxml2-dev \
  libxslt1-dev

echo "[2/6] Configuring Bluetooth and NetworkManager permissions for '${TARGET_USER}'..."
usermod -aG bluetooth,netdev "${TARGET_USER}" || true

# Allow target user to manage NetworkManager connections headlessly (Wi-Fi & Hotspot)
cat >/etc/polkit-1/rules.d/50-x4c-rpi-hub-nm.rules <<EOF
polkit.addRule(function(action, subject) {
  if (action.id.indexOf("org.freedesktop.NetworkManager.") === 0 &&
      (subject.user === "${TARGET_USER}" || subject.isInGroup("netdev"))) {
    return polkit.Result.YES;
  }
});
EOF

# Allow target user to register BlueZ GATT application & LE advertisement
cat >/etc/dbus-1/system.d/x4c-rpi-hub.conf <<EOF
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="${TARGET_USER}">
    <allow send_destination="org.bluez"/>
    <allow send_interface="org.bluez.GattManager1"/>
    <allow send_interface="org.bluez.LEAdvertisingManager1"/>
    <allow send_interface="org.bluez.GattCharacteristic1"/>
    <allow send_interface="org.bluez.GattService1"/>
    <allow send_interface="org.bluez.LEAdvertisement1"/>
    <allow send_interface="org.freedesktop.DBus.ObjectManager"/>
    <allow send_interface="org.freedesktop.DBus.Properties"/>
  </policy>
</busconfig>
EOF

# Ensure Bluetooth adapter supports LE peripheral / dual mode cleanly
BT_CONF="/etc/bluetooth/main.conf"
if [[ -f "${BT_CONF}" ]]; then
  BT_CHANGED="$(python3 - "${BT_CONF}" <<'PY'
import pathlib, re, sys

path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
orig = text

def ensure_general_key(src: str, key: str, value: str) -> str:
    pattern = re.compile(rf"^[#\s]*{re.escape(key)}\s*=.*$", re.MULTILINE)
    replacement = f"{key} = {value}"
    if pattern.search(src):
        return pattern.sub(replacement, src, count=1)
    if "[General]" in src:
        return src.replace("[General]", f"[General]\n{replacement}", 1)
    return src.rstrip() + f"\n\n[General]\n{replacement}\n"

text = ensure_general_key(text, "ControllerMode", "dual")
text = ensure_general_key(text, "FastConnectable", "true")
if text != orig:
    path.write_text(text, encoding="utf-8")
    print("changed")
else:
    print("unchanged")
PY
)"
else
  BT_CHANGED="unchanged"
fi

systemctl enable NetworkManager bluetooth
systemctl restart NetworkManager || true
if [[ "${BT_CHANGED}" == "changed" ]]; then
  systemctl restart bluetooth || true
else
  systemctl start bluetooth || true
fi

echo "[3/6] Creating Python virtual environment and installing dependencies..."
sudo -u "${TARGET_USER}" bash -c "
  set -euo pipefail
  cd '${APP_DIR}'
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
  fi
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e .
"

echo "[4/6] Preparing config.yaml and data directories..."
sudo -u "${TARGET_USER}" mkdir -p "${TARGET_HOME}/.cache/x4c-rpi-hub" "${TARGET_HOME}/.local/share/x4c-rpi-hub"
if [[ ! -f "${APP_DIR}/config.yaml" && -f "${APP_DIR}/config.example.yaml" ]]; then
  cp "${APP_DIR}/config.example.yaml" "${APP_DIR}/config.yaml"
  chown "${TARGET_USER}:${TARGET_USER}" "${APP_DIR}/config.yaml"
  chmod 600 "${APP_DIR}/config.yaml"
  echo "Created ${APP_DIR}/config.yaml from config.example.yaml (chmod 600)"
fi

echo "[5/6] Installing systemd service '${SERVICE_NAME}.service'..."
python3 - "${APP_DIR}/systemd/rpi-hub.service" "/etc/systemd/system/${SERVICE_NAME}.service" "${TARGET_USER}" "${APP_DIR}" "${TARGET_HOME}" <<'PY'
import pathlib, sys

src, dst, user, app_dir, home_dir = sys.argv[1:6]
text = pathlib.Path(src).read_text(encoding="utf-8")
text = (
    text.replace("__USER__", user)
        .replace("__APP_DIR__", app_dir)
        .replace("__HOME__", home_dir)
)
pathlib.Path(dst).write_text(text, encoding="utf-8")
PY

systemctl reload dbus || true
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"

echo "[6/6] Installation complete!"
echo "Next steps:"
echo "  1. Edit ${APP_DIR}/config.yaml (set auth_token, telegram api_id/api_hash, files.roots, sites)."
echo "  2. Login Telegram once (optional):"
echo "       cd '${APP_DIR}' && .venv/bin/python -m rpi_hub.tg_login"
echo "  3. Start service:"
echo "       sudo systemctl start ${SERVICE_NAME}"
echo "  4. Check status / logs:"
echo "       sudo systemctl status ${SERVICE_NAME}"
echo "       journalctl -u ${SERVICE_NAME} -f"
