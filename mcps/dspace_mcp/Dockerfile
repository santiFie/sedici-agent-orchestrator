# Se construye desde la raíz del repo, para copiar el cliente compartido (spec 020):
#   docker build -f mcps/dspace_mcp/Dockerfile .
FROM python:3.11-slim

WORKDIR /app

COPY mcps/dspace_mcp/requirements.txt .
RUN pip install -r requirements.txt

COPY packages/__init__.py ./packages/__init__.py
COPY packages/clients ./packages/clients
COPY mcps/dspace_mcp/src ./src

# `packages` está en /app y las tools se importan como `tools` desde /app/src
ENV PYTHONPATH=/app:/app/src

EXPOSE 5000

CMD ["python", "src/main.py"]
