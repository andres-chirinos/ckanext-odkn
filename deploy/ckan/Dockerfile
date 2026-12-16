FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CKAN_INI=/srv/app/ckan.ini

RUN apt-get update && apt-get install -y --no-install-recommends \
      git \
      curl \
      ca-certificates \
      gettext-base \
      libmagic1 \
      libpq5 \
      libxml2 \
      libxslt1.1 \
      postgresql-client \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -d /srv/app -s /bin/bash ckan && \
    mkdir -p /srv/app/src /var/lib/ckan/odkn /var/lib/ckan/odkn_static /run/odkn-secrets /etc/odkn-public

# Install CKAN 2.11 on Python 3.11 (using psycopg2-binary wheels & setuptools<81 for pkg_resources) + Gunicorn
RUN git clone --depth 1 --branch ckan-2.11.0 https://github.com/ckan/ckan.git /srv/app/src/ckan && \
    sed 's/^psycopg2==/psycopg2-binary==/' /srv/app/src/ckan/requirements.txt > /tmp/ckan-reqs.txt && \
    pip install --no-cache-dir --upgrade pip "setuptools<81" wheel && \
    pip install --no-cache-dir -r /tmp/ckan-reqs.txt gunicorn && \
    pip install --no-cache-dir --no-deps -e /srv/app/src/ckan && \
    rm -f /tmp/ckan-reqs.txt

# Pin base CKAN packages (without extras or VCS refs) so extensions cannot drift SQLAlchemy/Flask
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

RUN pip install --no-cache-dir --no-build-isolation -e /srv/app/src/ckanext-odkn && \
    pip check && \
    python3 -c "import pkg_resources, ckan, odkn, ckanext.odkn"

RUN printf '%s\n' \
    'import os' \
    'from ckan.cli import load_config' \
    'from ckan.config.middleware import make_app' \
    '' \
    'application = make_app(load_config(os.environ.get("CKAN_INI", "/srv/app/ckan.ini")))' \
    > /srv/app/wsgi.py

COPY deploy/ckan/docker-entrypoint.sh /srv/app/odkn-entrypoint.sh
RUN chmod +x /srv/app/odkn-entrypoint.sh && \
    mkdir -p /var/lib/ckan/resources /tmp/ckan-ingest-storage/resources && \
    chown -R ckan:ckan /srv/app /var/lib/ckan /tmp/ckan-ingest-storage /run/odkn-secrets /etc/odkn-public

USER ckan
WORKDIR /srv/app
ENTRYPOINT ["/srv/app/odkn-entrypoint.sh"]
