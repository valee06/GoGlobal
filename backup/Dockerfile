ARG PG_MAJOR=17
FROM postgres:${PG_MAJOR}-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       python3 gnupg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/goglobal-backup
COPY backup.py ./backup.py

ENTRYPOINT ["python3", "/opt/goglobal-backup/backup.py"]
CMD ["--schedule"]
