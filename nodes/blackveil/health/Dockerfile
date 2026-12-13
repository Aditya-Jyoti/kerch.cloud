FROM python:3.12.16-slim-trixie
RUN pip install --no-cache-dir httpx==0.29.0 mcp==2.3.0
WORKDIR /app
COPY app/ .
USER 1000:1000
CMD ["python", "health.py"]
