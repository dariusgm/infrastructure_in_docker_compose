#!/usr/bin/env bash
# Installs SANE and the AirScan (eSCL) backend on the host, for a test of the Brother scanner over the
# network. Used only to compare a second eSCL client with scan-bridge/pull_scan.py. It is not part of
# the stack. Needs root and is run once:
#
#   sudo bash scan-bridge/install-sane-test.sh
#
# Undo: sudo apt-get remove sane-utils sane-airscan
set -euo pipefail

SCANNER_NAME="Brother MFC-L2710DW"
SCANNER_URL="${SCANNER_URL:-http://192.168.178.60/eSCL}"
CONF=/etc/sane.d/airscan.conf

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo bash scan-bridge/install-sane-test.sh" >&2
  exit 1
fi

echo "==> Installing sane-utils and sane-airscan"
apt-get update -qq
apt-get install -y -qq --no-install-recommends sane-utils sane-airscan

echo "==> Adding the scanner to $CONF"
if [ ! -f "$CONF" ]; then
  echo "$CONF not found after installing sane-airscan" >&2
  exit 1
fi
if grep -qF "$SCANNER_URL" "$CONF"; then
  echo "already configured"
elif grep -q '^\[devices\]' "$CONF"; then
  # Insert the scanner as a manual device right after the [devices] header.
  sed -i "/^\[devices\]/a \"$SCANNER_NAME\" = $SCANNER_URL" "$CONF"
  echo "added: \"$SCANNER_NAME\" = $SCANNER_URL"
else
  echo "no [devices] section in $CONF; add this line by hand under [devices]:" >&2
  echo "\"$SCANNER_NAME\" = $SCANNER_URL" >&2
  exit 1
fi

echo "==> Done. Test as your normal user (not root):"
echo "    scanimage -L"
echo "Then scan one page from the feeder:"
echo "    scanimage -d 'airscan:e0:$SCANNER_NAME' --source ADF --mode Gray --resolution 300 > ~/feeder-test.pnm"
echo "Check the result before it goes anywhere, for example by opening ~/feeder-test.pnm."
