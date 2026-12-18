FROM postgres:16-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip python3-venv gettext-base curl \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3]==4.0.6' 'psycopg[binary]==3.2.3' \
    && apt-get purge -y python3-pip \
    && rm -rf /var/lib/apt/lists/*
ENV PATH="/opt/patroni/bin:$PATH"
# data dir mode 0700: PostgreSQL refuses to start on a replica whose pg_basebackup target keeps a 0755 directory
# ("data directory has invalid permissions"); initdb on the first node chmods it itself, so only replicas were affected.
RUN install -d -m 0700 -o postgres -g postgres /var/lib/postgresql/data \
    && install -d -o postgres -g postgres /var/lib/postgresql/wal-archive /var/log/patroni
COPY entrypoint.sh /usr/local/bin/patroni-entrypoint
COPY post-init.sh /usr/local/bin/post-init.sh
RUN chmod 0755 /usr/local/bin/patroni-entrypoint /usr/local/bin/post-init.sh
USER postgres
ENTRYPOINT ["/usr/local/bin/patroni-entrypoint"]
CMD ["/etc/patroni.yml"]
