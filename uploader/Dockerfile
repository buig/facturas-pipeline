FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy

WORKDIR /app

COPY uploader/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# El resto de los módulos ya están instalados en la imagen base (Chromium
# + dependencias del sistema), asociados a la versión de playwright del
# requirements.txt. Si subes la versión de playwright, revisa que coincida
# con el tag de la imagen base.

COPY common/ ./common/
COPY uploader/ ./uploader/

CMD ["python", "-u", "uploader/uploader.py"]
