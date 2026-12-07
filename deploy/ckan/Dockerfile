FROM ckan/ckan-base:2.11

USER root

RUN pip install --no-cache-dir -c /srv/app/src/ckan/requirements.txt \
    "odkn>=0.5.0,<0.6.0" \
    -r https://raw.githubusercontent.com/ckan/ckanext-dcat/v2.3.0/requirements.txt \
    -r https://raw.githubusercontent.com/ckan/ckanext-xloader/2.2.0/requirements.txt \
    "git+https://github.com/ckan/ckanext-dcat.git@v2.3.0#egg=ckanext-dcat" \
    "git+https://github.com/ckan/ckanext-scheming.git@release-3.0.0#egg=ckanext-scheming" \
    "git+https://github.com/ckan/ckanext-xloader.git@2.2.0#egg=ckanext-xloader"

COPY pyproject.toml README.md /srv/app/src/ckanext-odkn/
COPY ckanext /srv/app/src/ckanext-odkn/ckanext/

RUN pip install --no-cache-dir -e /srv/app/src/ckanext-odkn && pip check

COPY deploy/ckan/docker-entrypoint.sh /srv/app/odkn-entrypoint.sh
RUN chmod +x /srv/app/odkn-entrypoint.sh

USER ckan
ENTRYPOINT ["/srv/app/odkn-entrypoint.sh"]
