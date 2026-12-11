FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/data/filebot

ARG FILEBOT_VERSION=5.2.1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates wget amule-utils libatomic1 \
    && wget -O /tmp/filebot.deb "https://get.filebot.net/filebot/FileBot_${FILEBOT_VERSION}/FileBot_${FILEBOT_VERSION}_amd64.deb" \
    && apt-get install -y --no-install-recommends /tmp/filebot.deb \
    && rm -f /tmp/filebot.deb \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY core ./core
COPY api ./api
COPY templates ./templates
COPY static ./static
COPY main.py mcp_server.py process_supervisor.py ./
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN sed -i 's/\r$//' /usr/local/bin/docker-entrypoint.sh \
    && chmod +x /usr/local/bin/docker-entrypoint.sh

ARG MMC_REVISION=unknown
LABEL org.opencontainers.image.revision=$MMC_REVISION

EXPOSE 5000 5001

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["gunicorn", "-b", "0.0.0.0:5000", "main:app"]
