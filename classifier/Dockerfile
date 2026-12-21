# Contexto de build: la raíz del proyecto (ver docker-compose.yml),
# para poder copiar common/ además del propio módulo.
FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 \
    && rm -rf /var/lib/apt/lists/*

COPY classifier/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ ./common/
COPY classifier/classifier.py .

CMD ["python", "-u", "classifier.py"]
