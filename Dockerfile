FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY pyproject.toml README.md ./
COPY src ./src
COPY scripts ./scripts
RUN pip install .

RUN useradd --create-home gateway && mkdir -p /data && chown gateway:gateway /data
USER gateway

EXPOSE 8000
CMD ["uvicorn", "proxy.server:app", "--host", "0.0.0.0", "--port", "8000"]
