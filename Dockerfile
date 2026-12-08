FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --create-home app
USER app

ENV PYTHONUNBUFFERED=1
CMD ["guarded-api-demo"]
