FROM python:3.12-slim
WORKDIR /app

COPY dashboard/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ ./common/
COPY dashboard/app.py .
COPY dashboard/templates ./templates

# Antes corría como usuario sin privilegios ("dashboard") porque el panel
# era de solo lectura. Ahora necesita escribir en registry.db (tabla
# proveedores_impresion, pestaña "Proveedores"), y ese fichero lo crean
# los demás servicios (watcher/classifier/mover) corriendo como root, así
# que para evitar líos de permisos entre contenedores se deja como el
# resto: root dentro del contenedor, sin privileged ni acceso a nada
# fuera de /data y /nas (que ni siquiera monta).

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
