# Contexto de build: la raíz del proyecto (ver docker-compose.yml),
# para poder copiar common/ además del propio módulo.
FROM python:3.12-slim

WORKDIR /app

# cups-client: aporta el comando "lp" usado para mandar a imprimir
# contra el servicio "cups" de la red facturas-net (sin privileged ni
# docker.sock, solo red interna del compose).
RUN apt-get update && apt-get install -y --no-install-recommends cups-client \
    && rm -rf /var/lib/apt/lists/*

COPY mover/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ ./common/
COPY mover/mover.py .

CMD ["python", "-u", "mover.py"]
