#!/usr/bin/env bash
# Añade una impresora de red a la cola CUPS del contenedor facturas-cups,
# usando IPP Everywhere (sin driver específico). La mayoría de impresoras
# de red de los últimos ~10 años lo soportan (AirPrint / Mopria).
#
# Uso:
#   ./add-printer.sh <nombre_cola> <ip_impresora>
#
# Ejemplo:
#   ./add-printer.sh oficina-1 192.168.10.50

set -euo pipefail

QUEUE_NAME="${1:?Uso: ./add-printer.sh <nombre_cola> <ip_impresora>}"
PRINTER_IP="${2:?Uso: ./add-printer.sh <nombre_cola> <ip_impresora>}"

echo "Añadiendo cola '$QUEUE_NAME' -> ipp://${PRINTER_IP}/ipp/print ..."

docker exec facturas-cups lpadmin \
  -p "$QUEUE_NAME" \
  -E \
  -v "ipp://${PRINTER_IP}/ipp/print" \
  -m everywhere

docker exec facturas-cups cupsenable "$QUEUE_NAME"
docker exec facturas-cups cupsaccept "$QUEUE_NAME"

echo "Cola '$QUEUE_NAME' creada y activada."
echo
echo "Impresión de prueba:"
echo "  docker exec facturas-cups lpinfo -v              # lista impresoras detectadas"
echo "  docker exec facturas-cups lpstat -p \"$QUEUE_NAME\"  # estado de la cola"
echo "  docker cp archivo.pdf facturas-cups:/tmp/test.pdf && docker exec facturas-cups lp -d \"$QUEUE_NAME\" /tmp/test.pdf"
