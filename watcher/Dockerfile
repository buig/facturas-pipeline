# Contexto de build: la raíz del proyecto (ver docker-compose.yml),
# para poder copiar common/ además del propio módulo.
FROM python:3.12-slim

WORKDIR /app

# sqlite3: solo el CLI, para poder inspeccionar/arreglar el registro a
# mano cuando haga falta (docker exec -it facturas-watcher sqlite3 ...)
RUN apt-get update && apt-get install -y --no-install-recommends \
        sqlite3 \
    && rm -rf /var/lib/apt/lists/*

COPY watcher/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ ./common/
COPY watcher/watcher.py .

CMD ["python", "-u", "watcher.py"]
