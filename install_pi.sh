#!/usr/bin/env bash
# Provisioning & durcissement anti-usure microSD pour Raspberry Pi Téléinfo Linky
# Compatible Raspberry Pi OS Lite (64-bit) — Bookworm & Trixie
set -euo pipefail

APP_USER="${SUDO_USER:-rasp}"
if [[ "${APP_USER}" == "root" || -z "${APP_USER}" ]]; then
    APP_USER="rasp"
fi
INSTALL_DIR=""
STATIC_IP=""
GATEWAY_IP="192.168.2.1"
DNS_IPS="192.168.2.1,1.1.1.1"
APPLY_NETWORK_NOW="false"

usage() {
    cat <<'EOF'
Usage: sudo ./install_pi.sh [options]

Options:
  --user <username>         Utilisateur système (défaut: rasp)
  --install-dir <path>      Dossier d'installation (défaut: /home/<user>/teleinfo)
  --static-ip <ip/cidr>     Configure une IP Ethernet fixe via NetworkManager (ex: 192.168.2.199/24)
  --gateway <ip>            Passerelle IPv4 pour --static-ip (défaut: 192.168.2.1)
  --dns <ip1,ip2>           Serveurs DNS pour --static-ip (défaut: 192.168.2.1,1.1.1.1)
  --apply-network-now       Active immédiatement la nouvelle IP Ethernet (attention: coupe le SSH en cours)
  -h, --help                Affiche cette aide
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user)
            APP_USER="$2"
            shift 2
            ;;
        --install-dir)
            INSTALL_DIR="$2"
            shift 2
            ;;
        --static-ip)
            STATIC_IP="$2"
            shift 2
            ;;
        --gateway)
            GATEWAY_IP="$2"
            shift 2
            ;;
        --dns)
            DNS_IPS="$2"
            shift 2
            ;;
        --apply-network-now)
            APPLY_NETWORK_NOW="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "[ERREUR] Option inconnue: $1" >&2
            usage
            exit 1
            ;;
    esac
done

if [[ "${EUID}" -ne 0 ]]; then
    echo "[ERREUR] Ce script doit être exécuté avec sudo : sudo ./install_pi.sh" >&2
    exit 1
fi

if ! id "${APP_USER}" >/dev/null 2>&1; then
    echo "[ERREUR] L'utilisateur '${APP_USER}' n'existe pas sur ce système." >&2
    exit 1
fi

if [[ -z "${INSTALL_DIR}" ]]; then
    INSTALL_DIR="/home/${APP_USER}/teleinfo"
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> [1/5] Copie des fichiers applicatifs dans ${INSTALL_DIR} (avant montage tmpfs /tmp)..."
mkdir -p "${INSTALL_DIR}"
if [[ "${SRC_DIR}" != "${INSTALL_DIR}" ]]; then
    for f in teleinfo_standard.py teleinfo.ini liste_champs_mode_standard.txt liste_fabriquants_linky.txt requirements.txt run_teleinfo.sh teleinfo.service install_pi.sh; do
        if [[ -f "${SRC_DIR}/${f}" ]]; then
            cp -f "${SRC_DIR}/${f}" "${INSTALL_DIR}/${f}"
        fi
    done
    if [[ -d "${SRC_DIR}/tests" ]]; then
        mkdir -p "${INSTALL_DIR}/tests"
        cp -rf "${SRC_DIR}/tests/." "${INSTALL_DIR}/tests/"
    fi
fi
chmod +x "${INSTALL_DIR}/teleinfo_standard.py" "${INSTALL_DIR}/run_teleinfo.sh"

echo "==> [2/5] Durcissement anti-usure microSD (journald RAM, swap off, tmpfs, noatime)..."

# 1.a Logs systemd exclusivement en RAM (/run/log/journal, max 32 Mio)
mkdir -p /etc/systemd/journald.conf.d
cat >/etc/systemd/journald.conf.d/99-teleinfo-volatile.conf <<'EOF'
[Journal]
Storage=volatile
RuntimeMaxUse=32M
ForwardToSyslog=no
EOF
systemctl restart systemd-journald

# 1.b Désactivation complète du swap sur carte microSD (Bookworm dphys-swapfile & Trixie rpi-swap)
swapoff -a || true
if systemctl list-unit-files | grep -q '^dphys-swapfile\.service'; then
    systemctl disable --now dphys-swapfile.service || true
    rm -f /var/swap
fi
if [[ -d /etc/rpi ]] || dpkg -l rpi-swap >/dev/null 2>&1; then
    mkdir -p /etc/rpi/swap.conf.d
    cat >/etc/rpi/swap.conf.d/99-no-disk-swap.conf <<'EOF'
[Main]
Mechanism=none
EOF
fi

# 1.c Montage /tmp et /var/tmp en RAM + options ext4 noatime,commit=600 avec validation fstab
cp /etc/fstab /etc/fstab.teleinfo.bak
python3 - <<'PYEOF'
import pathlib
import re

fstab_path = pathlib.Path("/etc/fstab")
lines = fstab_path.read_text(encoding="utf-8").splitlines()
new_lines = []
has_tmp = False
has_vartmp = False

for line in lines:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        new_lines.append(line)
        continue
    cols = re.split(r"\s+", stripped)
    if len(cols) >= 4:
        mountpoint, fstype, opts = cols[1], cols[2], cols[3]
        if mountpoint == "/tmp":
            has_tmp = True
        elif mountpoint == "/var/tmp":
            has_vartmp = True
        elif mountpoint == "/" and fstype == "ext4":
            opt_list = [o for o in opts.split(",") if o and not o.startswith("commit=")]
            if "noatime" not in opt_list:
                opt_list.append("noatime")
            opt_list.append("commit=600")
            cols[3] = ",".join(opt_list)
            line = "\t".join(cols)
    new_lines.append(line)

if not has_tmp:
    new_lines.append("tmpfs\t/tmp\ttmpfs\tdefaults,noatime,nosuid,nodev,size=64m\t0\t0")
if not has_vartmp:
    new_lines.append("tmpfs\t/var/tmp\ttmpfs\tdefaults,noatime,nosuid,nodev,size=32m\t0\t0")

fstab_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
PYEOF

if ! mount -a --fake >/dev/null 2>&1; then
    echo "[WARN] Validation fstab en échec, restauration de /etc/fstab.teleinfo.bak"
    cp /etc/fstab.teleinfo.bak /etc/fstab
else
    mount -o remount / || true
    mount /tmp 2>/dev/null || true
    mount /var/tmp 2>/dev/null || true
fi

echo "==> [3/5] Installation des paquets système Python & accès série (dialout)..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip python3-serial python3-requests ca-certificates
usermod -aG dialout "${APP_USER}"

echo "==> [4/5] Création du virtualenv Python & service systemd teleinfo.service..."
python3 -m venv --system-site-packages "${INSTALL_DIR}/venv"
"${INSTALL_DIR}/venv/bin/pip" install --quiet --no-cache-dir -r "${INSTALL_DIR}/requirements.txt" || \
    echo "[INFO] Utilisation des paquets apt python3-serial / python3-requests déjà présents dans le venv."

chown -R "${APP_USER}:${APP_USER}" "${INSTALL_DIR}"

sed \
    -e "s|^User=.*|User=${APP_USER}|" \
    -e "s|^Group=.*|Group=${APP_USER}|" \
    -e "s|/home/rasp/teleinfo|${INSTALL_DIR}|g" \
    "${INSTALL_DIR}/teleinfo.service" >/etc/systemd/system/teleinfo.service

systemctl daemon-reload
systemctl enable teleinfo.service
systemctl restart teleinfo.service

if [[ -n "${STATIC_IP}" ]]; then
    echo "==> [5/5] Configuration IPv4 Ethernet fixe (${STATIC_IP}, gw ${GATEWAY_IP}) via NetworkManager..."
    ETH_UUID="$(nmcli -t -f UUID,TYPE connection show | awk -F: '$2=="802-3-ethernet"{print $1; exit}')"
    if [[ -z "${ETH_UUID}" ]]; then
        echo "[ERREUR] Aucune connexion Ethernet NetworkManager trouvée." >&2
        exit 1
    fi
    nmcli connection modify "${ETH_UUID}" \
        ipv4.method manual \
        ipv4.addresses "${STATIC_IP}" \
        ipv4.gateway "${GATEWAY_IP}" \
        ipv4.dns "${DNS_IPS}"
    if [[ "${APPLY_NETWORK_NOW}" == "true" ]]; then
        nmcli connection up "${ETH_UUID}"
    else
        echo "[OK] Profil Ethernet enregistré pour le prochain démarrage sur le VLAN 2 (${STATIC_IP})."
    fi
else
    echo "==> [5/5] Réseau conservé en DHCP (aucune option --static-ip fournie)."
fi

echo ""
echo "=================================================================="
echo " Installation Téléinfo Linky HA terminée avec succès !"
echo " Dossier : ${INSTALL_DIR}"
echo " Service : systemctl status teleinfo.service"
echo " Logs    : journalctl -u teleinfo.service -f"
echo "=================================================================="
systemctl status teleinfo.service --no-pager -l || true
