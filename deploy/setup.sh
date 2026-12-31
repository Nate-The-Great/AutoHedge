#!/usr/bin/env bash
# Installs the Alpaca paper trading program on Ubuntu or Debian, and keeps it
# running after crashes and restarts. Run it as root. It is safe to run again,
# which also updates the program to the latest version.
set -euo pipefail

REPO=https://github.com/Nate-The-Great/AutoHedge.git
APP=/opt/autohedge
DATA=/var/lib/autohedge
KEYS=/etc/autohedge.env

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this as root: sudo bash $0" >&2
    exit 1
fi

echo "Installing system packages..."
# A new server may still be updating itself, so wait for that to finish.
apt-get -o DPkg::Lock::Timeout=300 update -qq
apt-get -o DPkg::Lock::Timeout=300 install -y -qq git python3-venv >/dev/null

id autohedge >/dev/null 2>&1 ||
    useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin autohedge
install -d -o autohedge -g autohedge -m 700 "$DATA"

echo "Installing the program..."
if [ -d "$APP/.git" ]; then
    git -C "$APP" pull --quiet --ff-only
else
    git clone --quiet "$REPO" "$APP"
fi
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --quiet --disable-pip-version-check \
    -r "$APP/requirements-engine.txt"

if [ ! -s "$KEYS" ]; then
    echo
    echo "Enter the API keys of your Alpaca PAPER account."
    read -rp "Key ID: " key_id </dev/tty
    read -rsp "Secret key (hidden as you type): " secret_key </dev/tty
    echo
    # Only root can read this file. systemd hands it to the program.
    (
        umask 077
        printf 'ALPACA_PAPER_KEY_ID=%s\nALPACA_PAPER_SECRET_KEY=%s\n' \
            "$key_id" "$secret_key" >"$KEYS"
    )
fi

cat >/etc/systemd/system/autohedge.service <<UNIT
[Unit]
Description=AutoHedge paper trading
Wants=network-online.target
After=network-online.target

[Service]
User=autohedge
WorkingDirectory=$APP
EnvironmentFile=$KEYS
ExecStart=$APP/.venv/bin/python -m autohedge.engine.run start --db $DATA/paper.db
Restart=always
RestartSec=30
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$DATA

[Install]
WantedBy=multi-user.target
UNIT

# "autohedge-paper status", "... halt" and "... resume", with the same keys
# and records as the running program.
cat >/usr/local/bin/autohedge-paper <<WRAPPER
#!/usr/bin/env bash
set -euo pipefail
[ "\$(id -u)" -eq 0 ] || exec sudo "\$0" "\$@"
case "\${1:-}" in
status | halt | resume) ;;
*) echo "Use: autohedge-paper status, halt or resume" >&2; exit 2 ;;
esac
set -a
. $KEYS
set +a
cd $APP
exec setpriv --reuid=autohedge --regid=autohedge --clear-groups \\
    $APP/.venv/bin/python -m autohedge.engine.run "\$1" --db $DATA/paper.db
WRAPPER
chmod 755 /usr/local/bin/autohedge-paper

echo "Checking the connection to Alpaca..."
if ! autohedge-paper status; then
    echo "Alpaca did not accept the keys. To enter them again:" >&2
    echo "  rm $KEYS && bash $APP/deploy/setup.sh" >&2
    exit 1
fi

systemctl daemon-reload
systemctl enable --quiet autohedge
systemctl restart autohedge
echo
echo "Paper trading is running, and starts again by itself after a restart."
echo "  autohedge-paper status      what it holds"
echo "  autohedge-paper halt        close everything and stop trading"
echo "  autohedge-paper resume      allow trading again"
echo "  journalctl -u autohedge -f  watch the log"
