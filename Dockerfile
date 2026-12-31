FROM python:3.12-slim-bookworm

# Microsoft ODBC Driver 18 for SQL Server, plus tzdata so pass times show in local time.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl gnupg ca-certificates tzdata \
 && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
      | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
 && echo "deb [arch=amd64,arm64 signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" \
      > /etc/apt/sources.list.d/mssql-release.list \
 && apt-get update \
 && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc \
 && apt-get purge -y curl gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py chat.py eventlog.py aeries_sync.py aeries_api.py demo_data.py reports.py schema.sql schema_postgres.sql ./
COPY templates/ templates/
COPY static/ static/
COPY kiosk-client/ kiosk-client/

RUN useradd --create-home --uid 1000 hallpass
USER hallpass

# Release version (set by the release build from the git tag; "dev" for local builds).
ARG VERSION=dev
ENV PYTHONUNBUFFERED=1 PORT=5000 HALLPASS_VERSION=$VERSION
LABEL org.opencontainers.image.source="https://github.com/ericdano/hallpass" \
      org.opencontainers.image.licenses="MIT"
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=10s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/health')" || exit 1

CMD ["python", "app.py"]
