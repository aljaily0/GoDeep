FROM postgres:16-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip python3-venv gettext-base curl \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3]==4.0.6' 'psycopg[binary]==3.2.3' \
    && apt-get purge -y python3-pip \
    && rm -rf /var/lib/apt/lists/*
ENV PATH="/opt/patroni/bin:$PATH"
RUN install -d -o postgres -g postgres /var/lib/postgresql/data /var/lib/postgresql/wal-archive /var/log/patroni
COPY entrypoint.sh /usr/local/bin/patroni-entrypoint
COPY post-init.sh /usr/local/bin/post-init.sh
RUN chmod 0755 /usr/local/bin/patroni-entrypoint /usr/local/bin/post-init.sh
USER postgres
ENTRYPOINT ["/usr/local/bin/patroni-entrypoint"]
CMD ["/etc/patroni.yml"]
