FROM python:3.12-slim
WORKDIR /app
COPY . /app
RUN useradd --create-home stockvault && mkdir -p /data && chown -R stockvault:stockvault /app /data
USER stockvault
ENV PORT=8000 STOCKVAULT_DB=/data/stockvault.db
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"
CMD ["python3", "-m", "stockvault.app"]
