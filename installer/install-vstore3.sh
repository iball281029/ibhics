#!/bin/bash
# Application-only upgrade. Does not stop libvirt, reboot hosts or create storage.
set -Eeuo pipefail
wheel=$(realpath "${1:?wheel required}")
role=${2:?compute or witness required}
[[ $role == compute || $role == witness ]] || exit 2
# An agent-only compute node (setup role 2) has the manager disabled: never start it there.
manager=no
if [[ $role == compute && $(systemctl is-enabled ibhics-manager 2>/dev/null) == enabled ]]; then manager=yes; fi
venv=/opt/ibhics/venv
current=$("$venv/bin/python" -c 'import ibhics; print(ibhics.__version__)')
case "$current" in
    1.3.0b2+vstore3.105|1.3.0b2+vstore3.104|1.3.0b2+vstore3.103|1.3.0b2+vstore3.102|1.3.0b2+vstore3.101|1.3.0b2+vstore3.100|1.3.0b2+vstore3.99|1.3.0b2+vstore3.98|1.3.0b2+vstore3.97|1.3.0b2+vstore3.96|1.3.0b2+vstore3.95|1.3.0b2+vstore3.94|1.3.0b2+vstore3.93|1.3.0b2+vstore3.92|1.3.0b2+vstore3.91|1.3.0b2+vstore3.90|1.3.0b2+vstore3.89|1.3.0b2+vstore3.88|1.3.0b2+vstore3.87|1.3.0b2+vstore3.86|1.3.0b2+vstore3.85|1.3.0b2+vstore3.84|1.3.0b2+vstore3.83|1.3.0b2+vstore3.82|1.3.0b2+vstore3.81|1.3.0b2+vstore3.80|1.3.0b2+vstore3.79|1.3.0b2+vstore3.78|1.3.0b2+vstore3.77|1.3.0b2+vstore3.76|1.3.0b2+vstore3.75|1.3.0b2+vstore3.74|1.3.0b2+vstore3.73|1.3.0b2+vstore3.72|1.3.0b2+vstore3.71|1.3.0b2+vstore3.70|1.3.0b2+vstore3.69|1.3.0b2+vstore3.68|1.3.0b2+vstore3.67|1.3.0b2+vstore3.66|1.3.0b2+vstore3.65|1.3.0b2+vstore3.64|1.3.0b2+vstore3.63|1.3.0b2+vstore3.62|1.3.0b2+vstore3.61|1.3.0b2+vstore3.60|1.3.0b2+vstore3.59|1.3.0b2+vstore3.58|1.3.0b2+vstore3.57|1.3.0b2+vstore3.56|1.3.0b2+vstore3.55|1.3.0b2+vstore3.54|1.3.0b2+vstore3.53|1.3.0b2+vstore3.52|1.3.0b2+vstore3.51|1.3.0b2+vstore3.50|1.3.0b2+vstore3.49|1.3.0b2+vstore3.48|1.3.0b2+vstore3.47|1.3.0b2+vstore3.46|1.3.0b2+vstore3.45|1.3.0b2+vstore3.44|1.3.0b2+vstore3.43|1.3.0b2+vstore3.42|1.3.0b2+vstore3.41|1.3.0b2+vstore3.40|1.3.0b2+vstore3.39|1.3.0b2+vstore3.38|1.3.0b2+vstore3.37|1.3.0b2+vstore3.36|1.3.0b2+vstore3.35|1.3.0b2+vstore3.34|1.3.0b2+vstore3.33|1.3.0b2+vstore3.32) ;;
    1.3.0b2+vstore3.31|1.3.0b2+vstore3.30|1.3.0b2+vstore3.29|1.3.0b2+vstore3.28|1.3.0b2+vstore3.27|1.3.0b2+vstore3.26|1.3.0b2+vstore3.25|1.3.0b2+vstore3.24|1.3.0b2+vstore3.23|1.3.0b2+vstore3.22|1.3.0b2+vstore3.21|1.3.0b2+vstore3.20|1.3.0b2+vstore3.19|1.3.0b2+vstore3.18|1.3.0b2+vstore3.17|1.3.0b2+vstore3.16|1.3.0b2+vstore3.15|1.3.0b2+vstore3.14|1.3.0b2+vstore3.13|1.3.0b2+vstore3.12|1.3.0b2+vstore3.11|1.3.0b2+vstore3.10|1.3.0b2+vstore3.9|1.3.0b2+vstore3.8|1.3.0b2+vstore3.7|1.3.0b2+vstore3.6|1.3.0b2+vstore3.5|1.3.0b2+vstore3.4|1.3.0b2+vstore3.3|1.3.0b2+vstore3.2|1.3.0b2+vstore3.1|1.3.0b2+vstore3|1.3.0b2+vstore2|1.3.0b2+vstore1|1.3.0b2+arbiterfix1) ;;
    *) echo "Unexpected installed release: $current"; exit 1;;
esac
# Restarting the services stops a running VM import: wait until none runs.
if pgrep -x virt-v2v >/dev/null && [[ ${IBHICS_UPGRADE_FORCE:-} != 1 ]]; then
    echo "A VM import (virt-v2v) is running on this node; upgrade after it finishes" >&2
    exit 3
fi
# Backup, restore, verification and replication hold a shared lock through cleanup.
# Keep this exclusive lock until the upgrade exits to close the check/start race.
exec 9>/run/lock/ibhics-replication.lock
if ! flock -n -x 9; then
    echo "Backup/restore/verification or replication is active; waiting for completion" >&2
    flock -x 9
fi
# File shares need Samba on every compute node; new installs get it from prepare.sh.
# Best effort: an offline node still upgrades and the File shares page explains the fix.
if [[ $role == compute ]] && ! command -v smbd >/dev/null; then
    DEBIAN_FRONTEND=noninteractive timeout 600 apt-get install -y -q samba >/dev/null 2>&1 \
        && echo "Installed samba for File shares" \
        || echo "Could not install samba (offline?); File shares on this node need: apt install samba" >&2
fi
backup=/opt/ibhics/vstore3.26-backup-$(date +%Y%m%d-%H%M%S)
mkdir -m 700 "$backup"
cp -a "$venv" "$backup/venv"
services=(ibhics-agent)
if [[ $manager == yes ]]; then services+=(ibhics-manager); fi
if [[ $(systemctl show -p LoadState --value ibhics-arbiter-ui) == loaded ]]; then
    services+=(ibhics-arbiter-ui)
fi
rollback() {
    trap - ERR
    systemctl stop "${services[@]}" || true
    mv "$venv" "$backup/failed-venv"
    mv "$backup/venv" "$venv"
    systemctl start "${services[@]}"
    echo "Application upgrade rolled back; backup: $backup"
    exit 1
}
trap rollback ERR
systemctl stop "${services[@]}"
if [[ $manager == yes ]]; then
    # The manager VIP goes when the manager stops, however it stops.
    install -d /etc/systemd/system/ibhics-manager.service.d
    printf '[Service]\nExecStopPost=%s -m ibhics.manager.leader release-vip\n' "$venv/bin/python" \
        >/etc/systemd/system/ibhics-manager.service.d/vip.conf
    systemctl daemon-reload
fi
"$venv/bin/python" -m pip install --no-index --no-deps --force-reinstall "$wheel"
systemctl start "${services[@]}"
"$venv/bin/python" - "$([[ $manager == yes ]] && echo compute || echo agent)" <<'PY'
import json, ssl, sys, time, urllib.error, urllib.request
from pathlib import Path
env = {line.split('=', 1)[0]: line.split('=', 1)[1].strip().strip('"\'')
       for line in Path('/etc/ibhics/ibhics.env').read_text().splitlines()
       if '=' in line and not line.startswith('#')}
token = env['IBHICS_CLUSTER_TOKEN']
host = env.get('IBHICS_AGENT_HOST', '0.0.0.0')
if host == '0.0.0.0': host = '127.0.0.1'
agent_url = 'http://' + host + ':' + env.get('IBHICS_AGENT_PORT', '8007') + '/agent/v1/health'
context = ssl._create_unverified_context()
for _ in range(20):
    try:
        req = urllib.request.Request(agent_url, headers={'X-Ibhics-Token': token})
        with urllib.request.urlopen(req, timeout=3) as response:
            agent = json.load(response)
        assert agent['version'] == '1.3.0b2+vstore3.106'
        if sys.argv[1] == 'compute':
            try:
                with urllib.request.urlopen('https://127.0.0.1:8888/api/v1/health',
                                            context=context, timeout=3) as response:
                    manager = json.load(response)
                assert manager['status'] == 'ok' and manager['version'] == agent['version']
            except urllib.error.HTTPError as exc:
                # A standby manager answers 503 and names the active one.
                assert exc.code == 503 and json.load(exc)['status'] == 'standby'
                print('Manager is standby')
        print('Application health passed:', agent['name'], agent['role'], agent['version'])
        break
    except Exception:
        time.sleep(.5)
else:
    raise SystemExit('Application health check failed')
PY
systemctl is-active --quiet "${services[@]}"
trap - ERR
printf 'Application backup: %s\n' "$backup"
