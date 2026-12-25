FROM python:3.12.16-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ANONYMIZED_TELEMETRY=False

COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY app.py texts.py ./
COPY texts ./texts
COPY LICENSE NOTICE ./

# The version of a published image (its tag), said by /health; empty when built from source.
ARG AIRANIS_VERSION=""
ENV AIRANIS_VERSION=$AIRANIS_VERSION
# Runs without root, always as 10001: a folder mounted there must belong to it (chown -R 10001:10001).
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /app --shell /usr/sbin/nologin airanis \
 && mkdir -p /data/chroma /data/files && chown -R airanis:airanis /data
USER airanis
CMD ["python", "app.py"]
