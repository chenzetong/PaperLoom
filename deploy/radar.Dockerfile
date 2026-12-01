FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_DEV=1

RUN pip install --no-cache-dir uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

COPY run.py ./
COPY paperscroll ./paperscroll
COPY web ./web

RUN useradd --create-home --uid 10001 radaruser \
    && mkdir -p /data \
    && chown -R radaruser:radaruser /app /data

USER radaruser
EXPOSE 8765

CMD ["uv", "run", "--no-sync", "python", "run.py"]
