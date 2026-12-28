FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Amsterdam

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 heatpilot \
    && mkdir -p /app/config /app/data \
    && chown -R heatpilot:heatpilot /app

COPY requirements.txt pyproject.toml README.md ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
RUN pip install --no-cache-dir --no-deps . \
    && chown -R heatpilot:heatpilot /app

USER heatpilot

EXPOSE 8090

CMD ["uvicorn", "heatpilot.main:app", "--host", "0.0.0.0", "--port", "8090"]
