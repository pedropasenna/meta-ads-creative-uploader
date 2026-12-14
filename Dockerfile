# upload_meta — serviço Python sem porta (ver deploy/upload-meta.yaml).
# Construída na própria VPS, sem registry, como a imagem do mcp-clickup.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=America/Sao_Paulo
# uv.lock e src ficam em /app também para a VPS servir o próprio código ao PC (atualização automática).
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN pip install --no-cache-dir .
CMD ["python", "-m", "upload_meta.servico"]
