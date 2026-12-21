#!/usr/bin/env bash
# Ejecutar DIRECTAMENTE en buigserver (no dentro de un contenedor):
# localiza impresoras de red en la subred local por los puertos
# típicos de impresión (631 = IPP, 9100 = JetDirect/RAW, 515 = LPD).
#
# Requiere nmap: sudo apt install -y nmap
#
# Uso:
#   ./discover-printers.sh                # detecta la subred automáticamente
#   ./discover-printers.sh 192.168.1.0/24  # o indícala a mano (recomendado
#                                          # si el host tiene interfaces Docker)

set -euo pipefail

SUBNET="${1:-}"

if [ -z "$SUBNET" ]; then
  # Usamos la interfaz de la ruta por defecto (la que usarías para salir
  # a Internet / a tu LAN real), no la primera "scope link" de la tabla:
  # esa suele ser docker0 / br-xxxx si el host tiene contenedores.
  IFACE="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if ($i=="dev") print $(i+1)}')"

  if [ -z "$IFACE" ]; then
    echo "No he podido detectar la interfaz de red automáticamente."
    echo "Ejecuta: ip addr   y vuelve a llamar con ./discover-printers.sh <subred/CIDR>"
    exit 1
  fi

  ADDR_CIDR="$(ip -4 -o addr show dev "$IFACE" | awk '{print $4}' | head -n1)"

  if [ -z "$ADDR_CIDR" ]; then
    echo "No he podido leer la IP de la interfaz $IFACE."
    echo "Ejecuta: ip addr show dev $IFACE   y vuelve a llamar con ./discover-printers.sh <subred/CIDR>"
    exit 1
  fi

  SUBNET="$(python3 -c "import ipaddress,sys; print(ipaddress.ip_interface(sys.argv[1]).network)" "$ADDR_CIDR")"
  echo "Interfaz detectada: $IFACE ($ADDR_CIDR) -> subred $SUBNET"
fi

echo "Escaneando $SUBNET en busca de impresoras (puertos 631, 9100, 515)..."
echo

sudo nmap -p 631,9100,515 --open "$SUBNET" -oG - | \
  awk '/Up$/{ip=$2} /631\/open|9100\/open|515\/open/{print ip" -> "$0}' | \
  sort -u

echo
echo "Si no sale nada, prueba también avahi-browse (necesita 'avahi-utils'):"
echo "  avahi-browse -art | grep -i -A2 print"
