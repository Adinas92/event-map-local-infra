# Lokalny wystawca tokenów S2S (ADR 0025), tylko dla stacku LOCAL.
# Wyłącznie biblioteka standardowa Pythona: obraz nie pobiera pakietów z PyPI.
FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e

WORKDIR /app
COPY issuer.py smoke.py ./
# Bez USER: pliki sekretów operatora mają tryb 0600 i właściciela hosta; na Linuksie
# inny UID w kontenerze nie odczytałby ich z montowania tylko do odczytu.
EXPOSE 9400
HEALTHCHECK --interval=10s --timeout=3s --retries=6 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9400/health', timeout=2)"]
CMD ["python", "/app/issuer.py"]
