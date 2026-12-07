FROM ckan/ckan-base:2.11

USER root

RUN if command -v apk >/dev/null 2>&1; then \
      apk add --no-cache gettext postgresql-client; \
    elif command -v apt-get >/dev/null 2>&1; then \
      apt-get update && apt-get install -y --no-install-recommends gettext-base postgresql-client && rm -rf /var/lib/apt/lists/*; \
    fi

# Pin already-installed base packages (without extras or VCS refs) so extensions cannot drift SQLAlchemy/Flask
RUN pip freeze | grep -E '^[A-Za-z0-9._-]+==' > /tmp/ckan-constraints.txt && \
    pip install --no-cache-dir -c /tmp/ckan-constraints.txt \
      "odkn>=0.5.0,<0.6.0" \
      -r https://raw.githubusercontent.com/ckan/ckanext-dcat/v2.3.0/requirements.txt \
      -r https://raw.githubusercontent.com/ckan/ckanext-xloader/2.2.0/requirements.txt \
      "git+https://github.com/ckan/ckanext-dcat.git@v2.3.0#egg=ckanext-dcat" \
      "git+https://github.com/ckan/ckanext-scheming.git@release-3.0.0#egg=ckanext-scheming" \
      "git+https://github.com/ckan/ckanext-xloader.git@2.2.0#egg=ckanext-xloader" && \
    rm -f /tmp/ckan-constraints.txt

COPY pyproject.toml README.md /srv/app/src/ckanext-odkn/
COPY ckanext /srv/app/src/ckanext-odkn/ckanext/

RUN pip install --no-cache-dir -e /srv/app/src/ckanext-odkn && pip check

COPY deploy/ckan/docker-entrypoint.sh /srv/app/odkn-entrypoint.sh
RUN chmod +x /srv/app/odkn-entrypoint.sh && \
    mkdir -p /var/lib/ckan/odkn /var/lib/ckan/odkn_static /run/odkn-secrets /etc/odkn-public && \
    chown -R ckan:ckan /srv/app/src/ckanext-odkn /var/lib/ckan /run/odkn-secrets /etc/odkn-public

USER ckan
ENTRYPOINT ["/srv/app/odkn-entrypoint.sh"]
