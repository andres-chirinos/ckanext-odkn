# `odkn_ingest`: Mirror Selectivo y Bifurcación (`fork`) ODKN-a-CKAN en `ckanext-odkn`

*   **Author:** Andrés Chirinos
*   **Status:** Proposed
*   **Date:** 2026-12-15

--------------------------------------------------------------------------------

## Overview

`odkn_ingest` es un plugin opt-in desacoplado dentro del paquete `ckanext-odkn` para CKAN 2.11. Permite que un portal CKAN se suscriba selectivamente a catálogos externos del Open Data Knowledge Network (ODKN v0.3 sobre Open Knowledge Format OKF v0.3), tomando como primer catálogo objetivo [`https://www.andreschirinos.com/datos-bo`](https://www.andreschirinos.com/datos-bo).

El publicador unidireccional existente (`odkn`, sentido `CKAN -> ODKN`) y el cliente CLI saliente (`odkn-ckan-mirror`, sin dependencias de `ckan`) se mantienen sin cambios para portales que no habilitan `odkn_ingest`. Cuando se activa `odkn_ingest`, el portal incorpora tres capacidades:

1.  **Espejo selectivo sincronizado (`tracked`):** gestión por acciones CKAN, CLI y vistas Jinja delgadas en `/ckan-admin/odkn-ingest/*` para registrar catálogos `odkn catalog export`, definir políticas de confianza, elegir un subconjunto acotado de datasets (pines manuales, filtros estructurados y tope con retención de ítems activos, p. ej. `50`) y verificar cambios periódicamente. Los datasets `tracked` permanecen en solo lectura en CKAN, se excluyen de la firma local `custodian` y mantienen sus distribuciones ZIP en modo `metadata_only`.
2.  **Bifurcación independiente con linaje ODKN v0.3 (`forked`):** un dataset `tracked` puede bifurcarse mediante `odkn_ingest_item_fork` (sin *auto-merge*). Al bifurcarse, se desvincula de sobrescrituras automáticas, permite edición local y se habilita para firma/publicación desde `odkn-worker` bajo una nueva URI local. El paquete conserva congelada su ancestría normativa en `x-odkn.lineage[]` (`prov:wasDerivedFrom`, URI origen, `sha256` del snapshot padre y metadatos opcionales de proceso `standard`/`engine`/`job`/`repository`) y punteros de distribución en `x-odkn.distributions[]` (`ref`/`path`, `sha256`, `byte_size`, `media_type`), permitiendo a cualquier consumidor reconstruir el DAG de variaciones.
3.  **Gobernanza local y almacenamiento unificado en PostgreSQL:** proyección de conceptos `type: Dataset` a paquetes CKAN nativos con overrides locales de `owner_org` y piso TLP monotónico (`local_tlp >= upstream_tlp`), guardando en Fase 1 el índice del catálogo, los packs ODKN completos y los resúmenes de conceptos auxiliares (`Classification`, `Crosswalk`, `View`) en columnas `JSONB` de PostgreSQL sin requerir volúmenes POSIX compartidos.

### Glosario de términos

*   **OKF v0.3 / ODKN v0.3:** Open Knowledge Format (documentos Markdown con frontmatter YAML donde `resource` es opcional según OKF v0.3 §4.1) y su perfil Open Data Knowledge Network (`x-odkn`), validado externamente con la CLI del paquete PyPI `odkn` (`odkn validate`, `odkn catalog export`).
*   **`odkn_ingest`:** plugin CKAN opt-in separado dentro de `ckanext-odkn` (`ckanext/odkn/ingest/`) que implementa la ingesta selectiva y bifurcación `ODKN -> CKAN`.
*   **`sync_mode` (`tracked` vs. `forked`) y mapeo a `odkn_origin_mode`:** `sync_mode` vive en `odkn_ingest_item` y se proyecta al puntero `extras.odkn_origin_mode` del paquete CKAN para el publicador `odkn`: `tracked` se proyecta como `odkn_origin_mode = "mirrored"` (solo lectura, excluido de `odkn-worker` y `/odkn/v1/catalog/index`); `forked` se proyecta como `odkn_origin_mode = "forked"` (editable localmente y publicable con `x-odkn.lineage[]`); los datasets creados en el portal mantienen `odkn_origin_mode = "local"` (o ausente).
*   **`CatalogExportAdapter`:** adaptador para catálogos estáticos generados con `odkn catalog export` (como `datos-bo`), que consume `/.well-known/odkn.json`, `catalog_manifest.json`, las tablas NDJSON (`bundle_summaries`, `catalog_nodes`, `catalog_edges`, `catalog_variables`), `attributions_index.json` (cuando existe) y los packs shardeados indicados por `node["doc_pack"]`.
*   **Niveles de acceso `L0`–`L3` y escala TLP:** niveles ODKN (`L0` abierto sin autenticación, `L1` comunitario, `L2` restringido a organización, `L3` restringido con guardas de política) y escala ordenada FIRST TLP 2.0 (`TLP:CLEAR < TLP:GREEN < TLP:AMBER < TLP:AMBER+STRICT`; `TLP:RED` siempre rechazado). El **piso TLP monotónico** impide debilitar la clasificación upstream (`local_tlp >= upstream_tlp`, verificado vía `sdk.tlp_rank`), tanto en `tracked` como en `forked`.
*   **`DSSE`, `custodian` y `ODKN-E007`:** Dead Simple Signing Envelope (sobres JSON firmados con Ed25519); `custodian` es el rol de atestación de autoridad de origen; `ODKN-E007` es el código de error normativo de ODKN v0.3 para firmas DSSE inválidas, manipuladas o revocadas (siempre *fail-closed*).
*   **Saneamiento IPI (`sanitize_markdown_ipi`):** función en [`ckanext/odkn/sdk.py`](../../ckanext/odkn/sdk.py) que elimina comentarios HTML, Unicode bidireccional/oculto y caracteres de control para mitigar *Indirect Prompt Injection* (IPI) en descripciones externas no firmadas.
*   **Tope con retención de ítems activos (*sticky limit*):** regla de truncamiento determinista que, al aplicar `limit_count`, retiene primero los ítems `tracked` activos que siguen coincidiendo con el filtro antes de admitir nuevos candidatos, evitando altas y bajas continuas ante cambios de orden upstream.
*   **`xloader` y `odkn_contract_upsert`:** `ckanext-xloader` carga recursos CSV/XLS al DataStore de CKAN; `odkn_contract_upsert` es la acción de `ckanext-odkn` que adjunta contratos ODCS/Table Schema a un dataset.
*   **Modo `metadata_only` (Fase 1):** representación de distribuciones empaquetadas (p. ej. ZIPs de `censo-2024`) donde cada archivo se registra como recurso externo con sus metadatos de puntero (`ref`, `sha256`, `byte_size`, `media_type`) y sus rutas/globs internos se indexan desde el pack en `zip_index_json` (defecto `200`, techo `500` entradas por dataset), con 0 bytes descargados del ZIP y `xloader` desactivado.

## The Problem

Hoy `ckanext-odkn` v1 opera únicamente en sentido saliente (`CKAN -> ODKN`). Un organismo público, universidad o comunidad que despliega CKAN con `ckanext-odkn` no puede suscribirse a catálogos ODKN externos como `datos-bo`, ni derivar productos locales trazables dentro de un DAG de linaje, sin scripts externos ni acoplamiento a `ckanext-harvest`.

Esta limitación genera cuatro problemas operativos:

1.  **Sin suscripción selectiva acotada:** un portal suele necesitar un subconjunto controlado de datasets externos (p. ej. hasta 50 datasets por selección manual o filtros) con detección periódica de cambios, sin descargar gigabytes de archivos empaquetados (como los ZIPs de microdatos de `censo-2024`).
2.  **Tensión entre espejo fiel y evolución local:** algunos datasets deben mantenerse sincronizados en solo lectura con su origen (`tracked`), mientras otros sirven de base para productos derivados locales que requieren editar metadatos, sumar recursos o documentar procesos ETL (`forked`) sin perder el linaje criptográfico (`prov:wasDerivedFrom` + `sha256`) ni atribuir autoría local a espejos sin modificar.
3.  **Catálogos federados mixtos:** `datos-bo` federa bundles donde algunos pueden portar atestaciones DSSE Ed25519 y otros publicarse sobre HTTPS con verificación SHA-256 en `catalog_manifest.json`. Una política binaria a nivel de catálogo o bien impide ingerir `datos-bo`, o bien debilita la verificación obligatoria de `ODKN-E007` sobre firmas inválidas.
4.  **Riesgos sobre el publicador existente:** insertar paquetes externos sin aislar los hooks de `odkn`, la consulta Solr de `/odkn/v1/catalog/index` (hoy limitada a `rows: 1000`), `enqueue_purge`, `xloader` y el contenedor con clave privada (`odkn-worker`) causaría re-firmas `custodian` indebidas, truncamiento silencioso de datasets locales en `odkn-ckan-mirror`, degradación del SLA `< 5 s` de `odkn_purge` y exposición de la clave Ed25519.

**Solución propuesta:** añadir `odkn_ingest` como plugin CKAN opt-in con sus propias migraciones Alembic y tablas `JSONB` en PostgreSQL, aislar el tráfico HTTP externo en un worker sin clave privada con defensa anti-SSRF a nivel de *dialer*, proteger los paquetes `tracked` mediante acciones encadenadas y ofrecer una transición explícita `tracked -> forked` que congela el linaje ODKN v0.3 en el propio paquete CKAN. La administración se expone con paridad 1:1 en acciones CKAN, CLI y vistas Jinja delgadas en `/ckan-admin`.

## Goals

### Fase 1 (Alcance de esta especificación)

*   **Aislamiento total del publicador y del CLI saliente:** portales sin `odkn_ingest` no ejecutan migraciones ni cargan rutas o código HTTP saliente; `ckanext/odkn/mirror/` conserva cero imports de `ckan`. Al habilitar `odkn_ingest`, `/odkn/v1/catalog/index` excluye paquetes `tracked` en Solr y pagina `authorized_ids` sin el techo de 1,000 filas ni lecturas N+1 en disco.
*   **Compatibilidad con `https://www.andreschirinos.com/datos-bo`:** `CatalogExportAdapter` resuelve subrutas, verifica `catalog_manifest.json`, las cuatro tablas NDJSON (incluyendo `catalog_variables.ndjson`), `attributions_index.json` cuando esté presente y los packs shardeados declarados en `node["doc_pack"]`, extrayendo rutas/globs ZIP sin peticiones HTTP hacia archivos inexistentes.
*   **Confianza por concepto y defensa SSRF contra *DNS rebinding*:** toda atestación DSSE presente se valida contra claves `ed25519:<64-hex>` fijadas con verificación de bytes crudos (`ODKN-E007` siempre *fail-closed*). Los ítems sin firma solo se admiten bajo opt-in explícito `https_manifest_pinned` con paridad SHA-256, saneamiento IPI y etiqueta visible `unsigned_https`. Todo egreso valida y fija IPs públicas en el *dialer* HTTP.
*   **Selección determinista y convergencia idempotente:** reglas declarativas JSON sin `eval` (pines manuales + filtros estructurados + tope con retención de ítems activos), `preview` local instantáneo sobre el índice guardado en PostgreSQL, sondeo por intervalos (`manual`, `hourly`, `daily`, `weekly`, o `poll_interval_minutes >= 5`) y convergencia que distingue `304 Not Modified` de cambios locales de reglas o confianza.
*   **Solo lectura en `tracked`, piso TLP monotónico permanente y bifurcación `forked` durable:** los paquetes `tracked` rechazan mutaciones de editores y `sysadmin` sin afectar el acceso de `sysadmin` sobre datasets nativos; los overrides locales (`owner_org`, `odkn_tlp`) persisten entre sincronizaciones y resurrecciones; `odkn_ingest_item_fork` habilita edición/firma local congelando `x-odkn.lineage[]` (`prov:wasDerivedFrom` + `sha256`) y `upstream_tlp` en el propio paquete para sobrevivir borrados de fuente o `db downgrade`.
*   **Operación aislada sin disco compartido y observabilidad SRE:** worker sin clave privada (`ODKN_ROLE=ingest`, sin volumen de `SliceStore` ni `odkn_private_keys`), exclusión mutua por fuente mediante *lease* único en PostgreSQL con recuperación transaccional de *leases* vencidos, cortacircuitos de bajas (`> 25%`) y de fallos consecutivos de transporte (`5`), auditoría en `odkn_ingest_run`, logs JSON vía `logging_utils.log_event` y diagnóstico `ckan odkn doctor --role ingest`.

### Fase 2 (Roadmap y objetivos posteriores)

Los siguientes objetivos se diseñan para **Fase 2**, apoyándose en la estructura de tablas, `CatalogExportAdapter` y modelo `tracked`/`forked` de Fase 1 sin cambios incompatibles en el esquema base:

1.  **Persistencia física diferenciada según naturaleza del dato (`bounded_copy` y *snapshots*):**
    *   *Tablas estáticas livianas (CSV/JSON pequeños como `ine-dpa` o `bcb-semanal`):* copia y fijado local direccionado por SHA-256 en un volumen dedicado y aislado (`ckanext.odkn.ingest.mirror_dir`, separado de `storage_dir`) o en FileStore para forks, respaldado con pruebas `.odkn/origins/<concept_id>.origin.json` (`cidv1_merkle` / `rfc9421_http`).
    *   *Empaquetados pesados y globs (ZIPs como `censo-2024`, Parquet como `snis`):* extracción selectiva bajo demanda con cuotas duras por archivo/dataset/portal, guardas *zip-bomb* (ratio `<= 20:1`, límite de archivos, bloqueo *zip-slip* y symlinks), lectura de Directorio Central por HTTP `Range` cuando `Accept-Ranges: bytes` esté disponible y carga opt-in a `xloader`/DataStore por recurso.
    *   *Servicios vivos (GeoServer WMS/WFS, APIs):* preservación de descriptores `.odkn/access/` (`server-sql` / `api-stream`) y capturas fechadas explícitas con linaje `prov:wasGeneratedBy`.
2.  **Consumo de nodos ODKN firmados (`BundleProtocolAdapter`) y resolución `did:webvh`:** extracción de una interfaz común de adaptador cuando exista este segundo cliente para ingerir `/odkn/v1/*` (reutilizando primitivas de `ckanext/odkn/mirror/sync.py`) y bundles estáticos `TLP:CLEAR` con verificación DSSE completa (`odkn validate --verify --require-signed`) y resolución `did:webvh` con revocación.
3.  **Visualización del DAG de linaje y comparador de divergencia (`diff`) en CKAN:** interfaz de navegación del grafo de derivación (`prov:wasDerivedFrom`, `prov:wasRevisionOf`, `prov:wasGeneratedBy`, `superseded_by`) entre datasets upstream y forks locales, más vista de *diff* de metadatos y contratos cuando un dataset padre publica una versión posterior a `forked_from_digest`.
4.  **Re-exportación federada sin re-firma (`reference_only`) y operación institucional avanzada:** exposición opcional de referencias hacia ítems `tracked` en un índice federado separado (conservando firmas upstream sin firma `custodian`), expresiones cron avanzadas si se requieren calendarios complejos, y bloqueo opcional en solo lectura de raíces de confianza montadas en disco (`NodeTrustConfig`) para entornos GitOps.

## Non-Goals (Fase 1)

*   **Copiado o extracción física de archivos ZIP/CSV/Parquet (`bounded_copy`), volúmenes POSIX de mirror y carga `xloader` sobre recursos `tracked`:** diferido a Fase 2.
*   **`BundleProtocolAdapter` y resolución `did:webvh`:** diferido a Fase 2 (Fase 1 entrega `CatalogExportAdapter` y claves fijadas `ed25519:<64-hex>` alineadas con `sdk.py`).
*   **Re-firma local `custodian` de paquetes `tracked` o federación multi-salto sin bifurcación:** solo un paquete `forked` bajo nueva URI local y con `x-odkn.lineage[]` hacia su ancestro se firma desde `odkn-worker`.
*   **Motor *3-way merge* / *rebase* automático entre forks locales y actualizaciones upstream:** los forks registran avisos de nueva versión upstream sin fusión automática.
*   **Motor SQL/ETL embebido para consultar archivos dentro de ZIPs:** delegado a `datastore` o clientes ODKN externos.
*   **Tipos de paquete CKAN (`scheming`) dedicados para `Classification`, `Crosswalk` y `View`:** se conservan como resúmenes estructurados y packs en PostgreSQL referenciados desde la ficha del dataset.
*   **Dependencias nuevas de cron (`croniter`), contenedores efímeros por corrida o tráfico HTTP dentro de `odkn-worker` / WSGI Gunicorn.**

## Open Questions

Ninguna abierta en esta etapa.

## Critical User Journeys (CUJs)

### CUJ 1: Administrador registra `datos-bo`, previsualiza selección con límite 50 y sincroniza

*   **Given:** Un portal CKAN 2.11 con `odkn`, `xloader` y `odkn_ingest` habilitados en ese orden, migración `ckan db upgrade -p odkn_ingest` aplicada, `odkn-ingest-worker` sin clave privada escuchando `odkn_ingest`, y una organización destino `datos-bolivia-mirror`.
*   **When:** Un `sysadmin` abre `/ckan-admin/odkn-ingest` (o usa `odkn_ingest_source_create` / CLI), registra `https://www.andreschirinos.com/datos-bo` con `trust_mode = https_manifest_pinned`, ejecuta `refresh_index`, configura filtros + pines manuales + `limit = 50`, ejecuta `preview` (`dry_run`) y lanza `sync`.
*   **Then:** `refresh_index` verifica SHA-256 sobre las tablas NDJSON (incluyendo `catalog_variables.ndjson`) y guarda el índice en PostgreSQL; `preview` calcula `matched / selected / capped` en milisegundos sin HTTP saliente; `sync` detecta que la configuración aún no ha convergido (aun si el `ETag` devuelve `304`), descarga únicamente los packs seleccionados vía `node["doc_pack"]`, crea los paquetes `tracked` con UUIDv5 estable sin disparar `odkn_signer`, `odkn_purge` ni `xloader`, y `/odkn/v1/catalog/index` sigue exponiendo únicamente los datasets locales sin truncamiento.

### CUJ 2: Usuario consulta un dataset `tracked` con distribuciones ZIP (`censo-2024`)

*   **Given:** El dataset `censo-2024` de `datos-bo` sincronizado en estado `tracked`, con 5 distribuciones `.zip`, rutas internas/globs (`municipio/persona-municipio-*.csv`) compiladas desde el pack y `tables/catalog_variables.ndjson`, y referencias `dct:conformsTo` hacia `ine-dpa`.
*   **When:** Un usuario abre la ficha del dataset en CKAN o invoca `odkn_ingest_item_show`.
*   **Then:** La página se renderiza leyendo exclusivamente PostgreSQL, muestra el panel de procedencia (catálogo `datos-bo`, enlace upstream, badge de confianza por concepto `unsigned_https` o `DSSE Verificado`, última sincronización), enlaces a los conceptos auxiliares `ine-dpa`, y la tabla colapsable de rutas internas/globs a nivel de dataset (`<= 200` entradas por defecto, configurable hasta `500`) junto a los 5 recursos ZIP externos, habiendo descargado 0 bytes de los archivos ZIP.

### CUJ 3: Sondeo periódico actualiza una nueva versión sin pisar políticas locales ni afectar `odkn_purge`

*   **Given:** Una fuente configurada con `schedule_preset = hourly`, con 20 datasets `tracked` donde el administrador restringió un dataset a `owner_org = unidad-analisis`, `private = True` y `odkn_tlp = TLP:AMBER` sobre un origen `TLP:CLEAR`.
*   **When:** Cron externo (o el bucle persistente `ckan odkn ingest tick --loop-seconds 60`) invoca `ckan odkn ingest tick`, detecta en PostgreSQL que `next_run_at <= now()`, inserta un *lease* `status='queued'` en `odkn_ingest_run` y encola la corrida en `odkn_ingest`; luego `odkn-ingest-worker` envía `If-None-Match` sobre `catalog_manifest.json` y recibe un manifiesto actualizado.
*   **Then:** El worker actualiza únicamente los ítems cuyo digest cambió sobrescribiendo en sitio sus campos upstream (mismo UUIDv5), conserva `owner_org = unidad-analisis`, `private = True` y `odkn_tlp = TLP:AMBER`, no genera reconstrucciones en `odkn-worker` (manteniendo `< 5 s` en `odkn_purge`), y cualquier intento concurrente sobre la misma fuente devuelve `409 Conflict`.

### CUJ 4: Protección de solo lectura en `tracked` y piso TLP monotónico permanente

*   **Given:** Un dataset `tracked` con `upstream_tlp = TLP:AMBER` en CKAN y un dataset nativo local en otra organización.
*   **When:** Un editor o `sysadmin` intenta modificar o borrar el dataset `tracked` (vía `package_update`, `package_revise`, `package_owner_org_update`, `bulk_update_public`, `dataset_purge`), o intenta rebajar `TLP:AMBER -> TLP:CLEAR` tanto vía `odkn_ingest_item_override_update` como tras bifurcarlo a `forked`; al mismo tiempo, el `sysadmin` edita el dataset nativo local.
*   **Then:** `ReadOnlyMirrorGuard` rechaza con `NotAuthorized` toda mutación directa sobre el dataset `tracked` (incluyendo estado `soft_deleted`), el validador monotónico (`sdk.tlp_rank`) impide rebajar `TLP:AMBER -> TLP:CLEAR` tanto en `tracked` como en `forked`, y el `sysadmin` sigue administrando normalmente todos los datasets nativos locales del portal.

### CUJ 5: Bifurcación (`tracked -> forked`) con linaje ODKN v0.3 durable ante borrado de fuente y rollback

*   **Given:** Un dataset `tracked` (p. ej. `bcb-semanal` de `datos-bo`, con digest `D1`) en CKAN.
*   **When:** Un `sysadmin` (o `admin` de `owner_org`) ejecuta `odkn_ingest_item_fork` (opcionalmente documentando `standard`, `engine`, `job`, `repository`), edita la descripción o añade un recurso derivado local, y posteriormente `datos-bo` publica digest `D2` (o el portal retira `odkn_ingest` ejecutando `ckan db downgrade -p odkn_ingest`).
*   **Then:** El paquete pasa a `odkn_origin_mode = "forked"` con su linaje inmutable (`odkn_fork_lineage`: `prov:wasDerivedFrom`, `ref`, `sha256: D1`, `upstream_tlp` y metadatos de proceso) congelado directamente en el paquete CKAN; `odkn-worker` firma el dataset derivado bajo una nueva URI local emitiendo `x-odkn.lineage[]` y `x-odkn.distributions[]` (con `sha256`/`byte_size`) sin consultar tablas de `odkn_ingest`; cuando `datos-bo` actualiza a `D2`, el fork **no se sobrescribe** y muestra aviso de divergencia; y tras un eventual `db downgrade -p odkn_ingest`, el paquete `forked` sigue re-materializando su linaje `D1` intacto.

### CUJ 6: Caída upstream, firma corrupta (`ODKN-E007`), baja masiva (> 25%) y resurrección

*   **Given:** Un catálogo con 40 datasets `tracked` activos en CKAN.
*   **When:** (a) El origen devuelve HTTP 503 repetidamente; (b) un pack trae una atestación DSSE inválida; (c) un manifiesto válido reduce los datasets coincidentes de 40 a 10 (75% de caída); o (d) un dataset previamente pasado a `soft_deleted` (con `local_tlp_override = TLP:AMBER`) vuelve a coincidir con la regla.
*   **Then:** En (a) tras 5 errores consecutivos de transporte la corrida aborta dejando los 40 ítems como `stale` sin borrar nada; en (b) el ítem falla cerrado (`ODKN-E007`) sin sobrescribir su versión previa aunque `trust_mode = https_manifest_pinned`; en (c) las actualizaciones válidas de la corrida se guardan y las 30 bajas quedan detenidas en `pending_prune_confirmation` hasta aprobación `sysadmin`; y en (d) la resurrección reactiva el mismo paquete (`state='active'`, mismo UUIDv5) conservando `local_tlp_override = TLP:AMBER`.

--------------------------------------------------------------------------------

## Technical Plan (Architecture)

### 1. Topología del sistema y límites de aislamiento

`odkn_ingest` funciona como un plano de ingesta aislado del publicador `odkn`. En Fase 1 (`metadata_only`), el índice del catálogo y los packs JSON se almacenan en **PostgreSQL `JSONB`**, eliminando cualquier montaje de disco POSIX compartido sobre `odkn-ingest-worker` (que no tiene acceso ni a `odkn_private_keys` ni a `storage_dir` / `SliceStore`). Gunicorn WSGI y el proceso de programación (`ckan odkn ingest tick [--loop-seconds N]`) nunca abren conexiones HTTP salientes.

```mermaid
flowchart LR
    Upstream["Catalogo ODKN Externo<br/>datos-bo / odkn catalog export"]

    subgraph ControlPlane["CKAN Web (WSGI Gunicorn — sin clave privada, sin HTTP saliente)"]
        AdminUI["/ckan-admin/odkn-ingest/*<br/>Vistas Jinja delgadas"]
        Actions["CKAN Actions<br/>odkn_ingest_* + ReadOnlyMirrorGuard"]
        DatasetUI["Ficha Dataset CKAN<br/>Panel procedencia + rutas ZIP"]
    end

    subgraph DataStores["Estado y Colas"]
        PG[("PostgreSQL<br/>package + odkn_ingest_*<br/>indice JSONB, packs, leases, overrides")]
        Redis[("Redis<br/>odkn_purge &gt; odkn_signer<br/>cola odkn_ingest + last_tick_at")]
        SliceStore[("SliceStore y Static Clear<br/>storage_dir / static_clear_dir<br/>NO montado en ingest-worker")]
    end

    subgraph Workers["Workers Aislados"]
        Scheduler["Cron externo o bucle persistente<br/>ckan odkn ingest tick [--loop-seconds 60]<br/>solo consulta next_run_at en PG"]
        IngestWorker["odkn-ingest-worker<br/>ODKN_ROLE=ingest, SIN clave privada<br/>SIN acceso a SliceStore, dialer anti-SSRF"]
        SignerWorker["odkn-worker<br/>odkn_purge &gt; odkn_signer<br/>CON clave Ed25519, SIN HTTP saliente<br/>ignora tracked; firma local y forked"]
        XLoader["xloader-worker<br/>omite recursos tracked en Fase 1"]
    end

    AdminUI --> Actions
    Actions -->|"preview y configuracion"| PG
    Actions -->|"enqueue"| Redis
    DatasetUI -->|"solo lectura PG"| PG

    Scheduler -->|"expira leases y consulta next_run_at"| PG
    Scheduler -->|"enqueue odkn_ingest + last_tick_at"| Redis
    Redis -->|"cola odkn_ingest"| IngestWorker
    IngestWorker -->|"HTTPS If-None-Match + SHA-256/DSSE"| Upstream
    IngestWorker -->|"upsert interno, JSONB, audit"| PG

    Redis -->|"odkn_purge &gt; odkn_signer"| SignerWorker
    SignerWorker --> SliceStore
    PG -.->|"omite tracked"| XLoader
```

### 2. Límites de paquete, orden de plugins, migraciones CKAN 2.11 y frontera con `odkn`

*   **Plugin opt-in y orden obligatorio en `ckan.plugins`:** nuevo entry point `odkn_ingest = "ckanext.odkn.ingest.plugin:ODKNIngestPlugin"` en `pyproject.toml`, con código fuente bajo `ckanext/odkn/ingest/`. Cuando se habilita, debe cargarse **después** de `odkn` y `xloader` (`ckan.plugins = ... datastore xloader dcat dcat_json_interface scheming_datasets odkn odkn_ingest`) para que las acciones encadenadas (`odkn_contract_upsert`, `bulk_update_*`, `xloader_submit`) y las plantillas (`{% ckan_extends %}` en `ckanext/odkn/ingest/templates/package/read_base.html`) se resuelvan de forma determinista. `ckan odkn doctor --role ingest` verifica este orden.
*   **Ruta canónica de migraciones Alembic en CKAN 2.11:** las migraciones viven en `ckanext/odkn/migration/odkn_ingest/versions/` y se aplican con `ckan -c ckan.ini db upgrade -p odkn_ingest` (reversión con `db downgrade -p odkn_ingest`). Los modelos SQLAlchemy heredan de `ckan.plugins.toolkit.BaseModel` para compartir la metadata de CKAN y funcionar con la fixture `clean_db`.
*   **Registro único de CLI:** `ODKNIngestPlugin` implementa `IClick`, adjuntando de forma idempotente el subgrupo `ingest_cli` al grupo raíz `odkn_cli` (`odkn_cli.add_command(ingest_cli)` si `"ingest"` no está registrado aún) y devolviendo `[]` desde `get_commands()` para no duplicar el grupo raíz `odkn`, además de exponer `run_ingest_doctor()` para `ckan odkn doctor --role ingest`.
*   **Invariantes preservadas:** `ckanext/odkn/mirror/` (`odkn-ckan-mirror`) no se modifica y conserva cero imports de `ckan`.
*   **Frontera compartida sin acoplamiento inverso (`sdk.py`, `domain/provenance.py`, `domain/tlp.py`, `domain/models.py`, `adapters/scheming.py`):**
    *   `sdk.py`: expone `verify_dsse_concept_envelopes(envelopes, raw_bytes, trusted_keys, *, now=None)` como única fachada de verificación DSSE por concepto con enlace a bytes crudos (`ODKN-E007`).
    *   `domain/provenance.py` (cero imports de `ckan`): define constantes `ORIGIN_MODE_LOCAL = "local"`, `ORIGIN_MODE_MIRRORED = "mirrored"`, `ORIGIN_MODE_FORKED = "forked"`, helpers de parseo del objeto congelado `odkn_fork_lineage` y predicados `is_tracked_mirrored_package(pkg_dict)` / `is_forked_package(pkg_dict)`.
    *   `domain/tlp.py`: añade `assert_monotonic_tlp(upstream_tlp, local_tlp)` reutilizando `ckanext.odkn.sdk.tlp_rank` y `parse_tlp`.
    *   `domain/models.py` + `domain/contract.py`: añade el campo opcional `sha256: str | None = None` a `CrossDatasetRef` existente y extiende `sanitize_cross_dataset_refs` / `render_concept_markdown` para emitir `sha256` en `x-odkn.lineage[]` y `sha256` en `x-odkn.distributions[]` (reutilizando el mapeo existente de CKAN `size -> byte_size`).
    *   `adapters/scheming.py`: añade `get_odkn_provenance_fields()` / `set_odkn_provenance_fields()` persistiendo `odkn_origin_mode`, `odkn_upstream_uri` y `odkn_fork_lineage` en `extras` (leyendo con fallback desde top-level si un esquema personalizado los declara) para evitar que `ckanext-scheming` los descarte cuando no figuran en `schemas/odkn_dataset_example.json`. Core `odkn` nunca consulta tablas de `odkn_ingest`.

### 3. Esquema de base de datos (`toolkit.BaseModel`)

Todas las tablas son aditivas, sin llaves foráneas hacia tablas core de CKAN.

#### Tabla `odkn_ingest_source`

| Columna | Tipo | Restricciones / Propósito |
| :--- | :--- | :--- |
| `id` | `UUID` | PK |
| `slug` | `VARCHAR(64)` | `UNIQUE NOT NULL`, identificador de slug en minúsculas/guiones |
| `title` | `VARCHAR(255)` | `NOT NULL` |
| `base_url` | `TEXT` | `NOT NULL`, inmutable una vez exista algún registro en `odkn_ingest_item` |
| `trust_mode` | `VARCHAR(32)` | `NOT NULL DEFAULT 'dsse_verified'` (`dsse_verified` \| `https_manifest_pinned`) |
| `trusted_pubkeys_json` | `JSONB` | `NOT NULL DEFAULT '[]'`, lista `[{kid, public_key_pem, not_after, revoked}]` (`ed25519:<64-hex>`) |
| `target_org_id` | `VARCHAR(64)` | `NOT NULL`, organización CKAN destino por defecto |
| `default_tlp_override` | `VARCHAR(32)` | Nullable (`TLP:CLEAR`..`TLP:AMBER+STRICT`) |
| `selection_rules_json` | `JSONB` | `NOT NULL`, AST declarativo de selección |
| `limit_count` | `INTEGER` | `NOT NULL DEFAULT 50`, rango `[1, 500]` |
| `schedule_preset` | `VARCHAR(16)` | `NOT NULL DEFAULT 'manual'` (`manual` \| `hourly` \| `daily` \| `weekly` \| `interval`) |
| `poll_interval_minutes` | `INTEGER` | Nullable, validado `>= 5` cuando `schedule_preset == 'interval'` |
| `churn_threshold` | `DOUBLE PRECISION` | `NOT NULL DEFAULT 0.25` |
| `last_manifest_etag` | `VARCHAR(255)` | Nullable (`If-None-Match`; limpiado al cambiar `trust_mode` o `trusted_pubkeys_json`) |
| `last_manifest_sha256` | `CHAR(64)` | Nullable |
| `last_converged_config_sha256` | `CHAR(64)` | Nullable (hash de `selection_rules_json` + `limit_count` + `trust_mode` + `trusted_pubkeys_json` de la última corrida `succeeded`) |
| `index_snapshot_json` | `JSONB` | Nullable (manifiesto + nodos + aristas + variables + atribuciones verificadas, tope `16 MiB`) |
| `last_indexed_at` | `TIMESTAMPTZ` | Nullable (UTC) |
| `last_synced_at` | `TIMESTAMPTZ` | Nullable (UTC) |
| `next_run_at` | `TIMESTAMPTZ` | Nullable (UTC) |
| `enabled` | `BOOLEAN` | `NOT NULL DEFAULT TRUE` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL` |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL` |

#### Tabla `odkn_ingest_item`

| Columna | Tipo | Restricciones / Propósito |
| :--- | :--- | :--- |
| `id` | `UUID` | PK |
| `source_id` | `UUID` | Nullable FK -> `odkn_ingest_source.id` (`ON DELETE SET NULL`, preserva metadatos de `forked` al borrar fuente) |
| `upstream_concept_uri` | `TEXT` | `NOT NULL` (`resource` o fallback canónico congelado `<normalized_base_url>#<node_key>`) |
| `upstream_node_key` | `VARCHAR(255)` | `NOT NULL` (p. ej. `censo-2024:dataset`) |
| `bundle_slug` | `VARCHAR(128)` | `NOT NULL` |
| `ckan_package_id` | `VARCHAR(64)` | `UNIQUE NOT NULL` (UUIDv5 determinista sobre `(source_id, upstream_concept_uri)`) |
| `ckan_package_name` | `VARCHAR(100)` | `UNIQUE NOT NULL` (slug con prefijo de fuente y hash anti-colisión) |
| `sync_mode` | `VARCHAR(16)` | `NOT NULL DEFAULT 'tracked'` (`tracked` \| `forked`) |
| `upstream_digest` | `CHAR(64)` | `NOT NULL` (digest proyectado; en `forked`, `forked_from_digest`) |
| `upstream_latest_digest` | `CHAR(64)` | Nullable (digest más reciente detectado upstream en ítems `forked`) |
| `upstream_tlp` | `VARCHAR(32)` | `NOT NULL` |
| `upstream_trust_status` | `VARCHAR(32)` | `NOT NULL` (`dsse_verified` \| `unsigned_https`, evaluado por concepto) |
| `forked_at` | `TIMESTAMPTZ` | Nullable (UTC) |
| `forked_by` | `VARCHAR(128)` | Nullable (usuario CKAN que ejecutó el fork) |
| `fork_process_json` | `JSONB` | Nullable (`{standard, engine, job, repository}`, también congelado en `odkn_fork_lineage`) |
| `raw_pack_json` | `JSONB` | Nullable (pack ODKN verificado sin pérdida, tope `4 MiB` por ítem) |
| `zip_index_json` | `JSONB` | `NOT NULL DEFAULT '{}'` (rutas/globs ZIP a nivel de dataset, defecto `200` / techo `500` entradas + `truncated_entries`) |
| `referenced_concepts_json` | `JSONB` | `NOT NULL DEFAULT '[]'` (resumen de conceptos auxiliares `Classification`/`Crosswalk`/`View`, tope `100` entradas / `64 KiB`) |
| `local_org_override` | `VARCHAR(64)` | Nullable (preservado entre resincronizaciones y resurrecciones) |
| `local_tlp_override` | `VARCHAR(32)` | Nullable (sujeto a `local_tlp >= upstream_tlp`) |
| `sync_status` | `VARCHAR(24)` | `NOT NULL DEFAULT 'active'` (`active` \| `stale` \| `pending_prune` \| `soft_deleted`) |
| `last_synced_at` | `TIMESTAMPTZ` | `NOT NULL` |
| `last_error` | `TEXT` | Nullable (truncado a `512` bytes) |

*Restricciones e índices:* índice único parcial `UNIQUE (source_id, upstream_concept_uri) WHERE source_id IS NOT NULL` e índice en `(ckan_package_id)` para consultas `O(1)`.

#### Tabla `odkn_ingest_run` (Auditoría y *lease* único por fuente)

| Columna | Tipo | Restricciones / Propósito |
| :--- | :--- | :--- |
| `id` | `UUID` | PK (`sync_run_id`) |
| `source_id` | `UUID` | FK -> `odkn_ingest_source.id` (`ON DELETE CASCADE`) |
| `run_kind` | `VARCHAR(16)` | `NOT NULL` (`refresh_index` \| `sync` \| `approve_prune`) |
| `trigger` | `VARCHAR(16)` | `NOT NULL` (`manual` \| `tick` \| `scheduler` \| `cli`) |
| `dry_run` | `BOOLEAN` | `NOT NULL DEFAULT FALSE` |
| `status` | `VARCHAR(32)` | `NOT NULL` (`queued` \| `running` \| `succeeded` \| `partial_failure` \| `trust_error` \| `fetch_error` \| `pending_prune_confirmation` \| `failed` \| `expired`) |
| `lease_expires_at` | `TIMESTAMPTZ` | `NOT NULL` (`queued`: `created_at + queue_wait_timeout`; al tomar el job: `started_at + job_timeout`, sin bucle separado de *heartbeat*) |
| `manifest_sha256` | `CHAR(64)` | Nullable |
| `counts_json` | `JSONB` | `NOT NULL DEFAULT '{}'` (`matched`, `selected`, `capped`, `created`, `updated`, `unchanged`, `stale`, `pending_prune`, `soft_deleted`, `failed`) |
| `errors_json` | `JSONB` | `NOT NULL DEFAULT '[]'` (máx. `100` entradas, mensajes truncados a `512` bytes) |
| `bytes_fetched` | `BIGINT` | `NOT NULL DEFAULT 0` |
| `duration_ms` | `INTEGER` | Nullable |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT now()` (UTC, base para expirar filas `queued` vencidas) |
| `started_at` | `TIMESTAMPTZ` | Nullable (UTC) |
| `finished_at` | `TIMESTAMPTZ` | Nullable (UTC) |

*Exclusión mutua estricta por fuente:* índice único parcial sobre `(source_id)` para `status IN ('queued', 'running')` (máximo 1 corrida activa de cualquier tipo por fuente). Antes de insertar `status='queued'`, toda acción de disparo (`refresh_index`, `sync`, `approve_prune`) expira transaccionalmente cualquier fila con `lease_expires_at < now()` (evitando bloqueos permanentes en portales en modo `manual`). Si `tk.enqueue_job` falla, la fila pasa de inmediato a `failed`. Toda actualización de progreso del worker exige *fencing* (`WHERE id = :run_id AND status = 'running'`), abortando si su *lease* expiró.

### 4. `CatalogExportAdapter`, *dialer* anti-SSRF y confianza por concepto

#### Adaptador `CatalogExportAdapter` (Fase 1)

*   **Descubrimiento con soporte de subruta:** dada `base_url` (p. ej. `https://www.andreschirinos.com/datos-bo`), comprueba `<base_url>/.well-known/odkn.json` y `<base_url>/catalog_manifest.json` preservando el prefijo de ruta. Exige `catalog_format_version` mayor `"1"`.
*   **Contención de rutas de manifiesto:** toda ruta relativa declarada en `catalog_manifest.json` (`tables[*].ndjson`, `packs`, `node["doc_pack"]`) se rechaza si contiene `..`, `/` inicial, esquema URI (`http:`, `file:`, etc.) o caracteres de control.
*   **Separación entre refresco de índice (`304`) y convergencia de estado:** `fetch_index` envía `If-None-Match` (`last_manifest_etag`) sobre `catalog_manifest.json`. Ante `304 Not Modified` con `index_snapshot_json` presente, evita descargar las tablas NDJSON, pero **`sync` solo hace cortocircuito O(1) si además `last_converged_config_sha256` coincide con la configuración actual de la fuente y no existen ítems `stale` o fallidos**. Esto garantiza que `refresh_index -> editar filtros -> sync` (CUJ 1) y los cambios de confianza siempre converjan.
*   **Tablas y packs shardeados reales de `datos-bo`:** verifica por SHA-256 `tables/bundle_summaries.ndjson`, `tables/catalog_nodes.ndjson`, `tables/catalog_edges.ndjson` y `tables/catalog_variables.ndjson`, más `attributions_index.json` cuando esté disponible en el origen (usado para resolver `publishers_any` en `datos-bo` donde `INE`/`BCB` se exportan desde `x-datos-bo.attributions`). Guarda el snapshot verificado de forma atómica en `odkn_ingest_source.index_snapshot_json`.
*   **Resolución de packs por `node["doc_pack"]`:** descarga el shard exacto indicado por `node["doc_pack"]` y verificado contra `manifest["packs"]["docs"]` (soportando catálogos multi-shard `-000.json`, `-001.json`, etc.). Extrae documentación, distribuciones (`ref`, `sha256`, `byte_size`, `media_type`), contratos compilados y rutas/globs internos de ZIP directamente del pack y de `catalog_variables.ndjson` (reutilizando `sdk.parse_and_extract_contract()` cuando haya descriptor embebido). Solo efectúa una petición externa (`<= ckanext.odkn.max_contract_bytes`) si un contrato declara un `ref` externo explícito `https://`.
*   **Reglas *fail-closed* de normalización:**
    *   *URI canónica sin `resource:` (OKF v0.3 §4.1):* fallback determinista congelado `<normalized_base_url>#<node_key>`.
    *   *TLP y estado:* `TLP:RED` siempre rechazado; ausencia de etiqueta `TLP:*` solo se admite como `TLP:CLEAR` si `access_tier == "L0"` (en otro caso rechazado); `status: active` (usado por `datos-bo`) se acepta como activo junto a `stable`.
    *   *Distribuciones con `path:` relativo sin URL `ref:`:* se conservan como referencia de metadatos no descargable (sin generar enlaces rotos en CKAN).

#### Cliente HTTP anti-SSRF con *dialer* de IP fijada (`http_client.py`)

Implementado sobre `requests` (ya declarado en `pyproject.toml`):

*   Configura `session.trust_env = False` (ignora `HTTPS_PROXY`/`.netrc` del entorno) y deshabilita redirecciones automáticas (`max_redirects = 3`, validando cada salto manualmente).
*   Solo `https://` sin credenciales embebidas (flag `ckanext.odkn.ingest.allow_insecure_http = true` únicamente para pruebas locales).
*   **Protección contra *DNS rebinding*:** resuelve DNS y valida que toda IP sea globalmente enrutable (rechazando direcciones privadas, loopback, link-local/metadatos, multicast, reservadas, IPv4-mapeadas, NAT64, 6to4, Teredo y sufijos `localhost`/`*.local`/`*.internal`) **dentro de un `HTTPAdapter` / *dialer* de socket personalizado de `urllib3`** que conecta a la IP validada preservando SNI (`server_hostname`) y validación del certificado TLS contra el hostname original.
*   Timeouts explícitos (`connect=10 s`, `read=20 s` por defecto, techo `30 s`) y lectura en streaming con tope duro de bytes y verificación SHA-256.

#### Confianza por concepto y cumplimiento de `ODKN-E007`

1.  **Verificación universal con enlace a bytes crudos:** siempre que un pack incluya sobres DSSE, se verifican vía `sdk.py` contra `trusted_pubkeys_json` (`ed25519:<64-hex>` no expirada ni revocada), exigiendo que el pack provea los bytes crudos del documento firmado para recomputar y validar `subject[].digest.sha256` (falla cerrado si faltan bytes crudos o si la firma es inválida/revocada -> `ODKN-E007`).
2.  **Clasificación por ítem:** firma DSSE válida -> `upstream_trust_status = "dsse_verified"`; sin firma y `trust_mode == "dsse_verified"` -> rechazado; sin firma y `trust_mode == "https_manifest_pinned"` -> permitido solo tras paridad SHA-256 con `catalog_manifest.json` y saneamiento obligatorio con `ckanext.odkn.sdk.sanitize_markdown_ipi()`, estampando `upstream_trust_status = "unsigned_https"`.
3.  **Invalidación al cambiar política:** modificar `trust_mode` o `trusted_pubkeys_json` limpia `last_manifest_etag` y `last_converged_config_sha256` para forzar re-verificación en la siguiente corrida.

### 5. AST declarativo, límite con retención de activos, cortacircuitos y resurrección

Esquema JSON validado al guardar (cero `eval`, cero regex arbitrarias; Fase 1 selecciona únicamente conceptos `Dataset`):

```json
{
  "schema_version": 1,
  "explicit_include_keys": ["censo-2024:dataset", "bcb-semanal:dataset"],
  "explicit_exclude_keys": ["datos-gob-bo:dataset"],
  "filters": {
    "bundle_slugs": [],
    "tags_any": ["demografia", "economia"],
    "tlp_in": ["TLP:CLEAR", "TLP:GREEN"],
    "publishers_any": ["INE", "BCB"]
  },
  "sort_by": "node_key"
}
```

*   **Precedencia explícita:** (1) `explicit_exclude_keys` siempre excluye (tiene prioridad sobre `explicit_include_keys` y `filters`); (2) los candidatos son la unión de `explicit_include_keys` con los nodos que satisfacen `filters` (campos vacíos no filtran; `sort_by` admite `"node_key"`, `"bundle_slug"` o `"title"`).
*   **Alcance de `preview` vs. `sync`:** `preview` evalúa los filtros de índice instantáneamente sobre `index_snapshot_json` e indica explícitamente que las verificaciones a nivel de pack (ciclos por `x-odkn.lineage[]` y verificación DSSE) se ejecutan al sincronizar cada pack.
*   **Prevención de ciclos:** durante `sync`, descarta cualquier nodo cuyo `origin_uri` o cadena `x-odkn.lineage[]` referencie `ckanext.odkn.base_uri` o `ckanext.odkn.did` del portal local.
*   **Tope con retención de ítems activos (`limit_count`):** ordena candidatos por `(sort_by, upstream_node_key)`, retiene primero los ítems `tracked` activos que sigan coincidiendo y completa cupos hasta `min(source.limit_count, portal_global_remaining_quota)` (los ítems `forked` no consumen cupo de nuevos `tracked`).
*   **Fallos, cortacircuitos y resurrección:**
    *   *Cortacircuitos de transporte:* si durante una corrida ocurren **5 errores consecutivos** de red/timeout/HTTP 5xx, el worker aborta el resto de descargas, conserva los ítems ya confirmados en esa corrida y marca los restantes `tracked` como `stale` (sin actualizar `last_manifest_etag`).
    *   *Cortacircuitos de bajas (`> 25%`):* las altas y actualizaciones válidas de la corrida se confirman incrementalmente; si `active_tracked >= 4` y `removed / active_tracked > churn_threshold` (`0.25`), las bajas quedan retenidas en `sync_status = 'pending_prune'` y la corrida termina en `pending_prune_confirmation`. Si llega una nueva corrida programada mientras hay bajas pendientes, sincroniza cambios sin ejecutar la poda hasta que un `sysadmin` invoque `odkn_ingest_source_approve_prune` (que encola una corrida `approve_prune` aplicando `soft_delete`).
    *   *Resurrección (`soft_deleted -> active`):* si un ítem `soft_deleted` vuelve a ser seleccionado, `projector.py` reactiva el paquete existente (`package_update(state='active')`) preservando su UUIDv5, `local_org_override` y `local_tlp_override`.
    *   *Persistencia de `last_manifest_etag`:* solo se actualiza junto con `last_converged_config_sha256` cuando la corrida concluye completa (`succeeded`).

### 6. Proyección CKAN, `fork` con linaje congelado ODKN v0.3 y guardas de `odkn`

```mermaid
stateDiagram-v2
    state "tracked / active" as tracked_active
    state "tracked / stale" as tracked_stale
    state "tracked / pending_prune" as tracked_pending
    state "tracked / soft_deleted" as tracked_deleted
    state "forked (local editable)" as forked_active

    [*] --> tracked_active: sync (nuevo dataset)
    tracked_active --> tracked_active: sync (digest cambia -> actualiza upstream, conserva overrides)
    tracked_active --> tracked_stale: fetch_error / 5 fallos transporte / trust_error
    tracked_stale --> tracked_active: sync exitoso
    tracked_active --> tracked_pending: baja > 25% (cortacircuitos)
    tracked_pending --> tracked_deleted: approve_prune
    tracked_active --> tracked_deleted: baja <= 25%
    tracked_deleted --> tracked_active: reaparece (reactiva en sitio, conserva TLP override)
    tracked_active --> forked_active: odkn_ingest_item_fork (congela odkn_fork_lineage)
    forked_active --> forked_active: sync upstream (no sobrescribe; actualiza upstream_latest_digest)
```

*   **Proyección mínima y fuente de verdad:** `odkn_ingest_item` guarda `raw_pack_json`, `zip_index_json` (a nivel de dataset, `200` defecto / `500` techo) y `referenced_concepts_json` (`<= 100` entradas / `<= 64 KiB`, extraído de `catalog_nodes.ndjson` + `catalog_edges.ndjson`). En `package.extras` (vía `adapters/scheming.py:set_odkn_provenance_fields`, nunca como claves top-level no declaradas en `scheming`) se escriben `odkn_origin_mode` (`"mirrored"` o `"forked"`) y `odkn_upstream_uri`, más `odkn_fork_lineage` al bifurcar. Cada distribución upstream con URL externa válida se proyecta como recurso externo (`url_type=""`) escribiendo `size` (entero en bytes) y `hash`/`sha256` en CKAN para emitir `x-odkn.distributions[]` tras `fork`; las distribuciones con `path:` relativo sin URL absoluta se omiten de `resources[]` y se conservan en `zip_index_json`.
*   **Bifurcación (`odkn_ingest_item_fork`) y linaje durable sin acoplamiento:**
    *   Cambia `item.sync_mode` a `forked`, guarda `forked_at`, `forked_by` y `fork_process_json`, y escribe en `package.extras` del paquete CKAN `odkn_origin_mode = "forked"` junto con el objeto inmutable **`odkn_fork_lineage`** (`{relation: "prov:wasDerivedFrom", ref: <upstream_concept_uri>, sha256: <upstream_digest>, upstream_tlp: <upstream_tlp>, standard?, engine?, job?, repository?}`).
    *   `odkn-worker` lee `odkn_fork_lineage` únicamente desde `pkg_dict` (a través de `domain/provenance.py` -> `CrossDatasetRef` con `sha256` opcional -> `domain/contract.py`) y emite `x-odkn.lineage[]` + `x-odkn.distributions[]` (`sha256`, `byte_size` mapeado desde `size`, `media_type`). De este modo, los paquetes `forked` conservan su linaje y piso TLP incluso si se borra la fuente (`ON DELETE SET NULL`) o se desinstala `odkn_ingest` (`db downgrade`).
*   **Guardas obligatorias en `odkn` (Fase 1):**
    *   [`ckanext/odkn/blueprints/odkn_api.py`](../../ckanext/odkn/blueprints/odkn_api.py#L172-L253): indexar únicamente `extras_odkn_origin_mode` en Solr vía `IPackageController.before_dataset_index` (`plugin.py`, usando el campo dinámico estándar `extras_*` de `ckan/ckan-solr:2.11-solr9`); filtrar con `-extras_odkn_origin_mode:"mirrored"` (combinado con `AND` junto a `since_param`) en `package_search` paginado (`rows=1000`, `fl=["id"]`); e intersectar los IDs autorizados en memoria contra una única consulta SQL bulk (`SELECT package_id FROM package_extra WHERE key = 'odkn_slice_sha256' AND value <> ''`), eliminando el techo de 1,000 filas, las lecturas N+1 de `store.read_latest()` en WSGI y cualquier desfase entre PostgreSQL y Solr.
    *   [`ckanext/odkn/plugin.py`](../../ckanext/odkn/plugin.py#L112-L199) y [`ckanext/odkn/helpers.py`](../../ckanext/odkn/helpers.py): omitir **`enqueue_materialize` y `enqueue_purge`** en `after_dataset_*` (incluido `_odkn_system_write` en `after_dataset_delete`) y `after_resource_*` (resolviendo `package_id` desde `resource_dict` o `model.Resource.get` y respetando `_odkn_system_write`) cuando el paquete sea `tracked` (`mirrored`). Poblar `flask.g.odkn_alternate_link` dentro de `IPackageController.before_dataset_view` (con `flask.has_request_context()`, enlazado al ID/slug de la petición actual y devolviendo `""` para `tracked`) y devolver igualmente `""` para `tracked` desde `helpers.odkn_dataset_alternate_link(pkg_dict)` (preservando `Markup` para `local`/`forked`, sin modificar `ckanext/odkn/templates/package/read_base.html`).
    *   [`ckanext/odkn/jobs/signer_worker.py`](../../ckanext/odkn/jobs/signer_worker.py#L118-L135), [`ckanext/odkn/storage/static_publisher.py`](../../ckanext/odkn/storage/static_publisher.py#L155-L175) y [`ckanext/odkn/cli.py`](../../ckanext/odkn/cli.py#L192-L223): filtrar paquetes `tracked` en `_query_active_clear_ids()`, `materialize_dataset_for_pkg()`, `materialize --all` y `reconcile-static`; cortocircuitar `purge_dataset_from_static()` si `dataset_id` no figura en el snapshot publicado.
    *   [`ckanext/odkn/logic/action.py`](../../ckanext/odkn/logic/action.py#L36-L298): aplicar preservación inmutable de `odkn_origin_mode`/`odkn_upstream_uri`/`odkn_fork_lineage` y el piso monotónico `assert_monotonic_tlp` para paquetes `forked` de forma independiente de `ckanext-scheming` en `odkn_contract_upsert`, en wrappers `@tk.chained_action` sobre `package_update`/`package_patch`/`package_revise` y **antes** de `next_action` en `bulk_update_public` (rechazando rebajas bajo `upstream_tlp` con `tk.ValidationError` y omitiendo `tracked`); omitir `enqueue_materialize`/`enqueue_purge` sobre `tracked` en `bulk_update_*` y `datastore_create`/`datastore_delete`.
    *   Supresión de `xloader`: `ODKNIngestPlugin` encadena `xloader_submit` condicionalmente solo cuando `p.plugin_loaded("xloader")` es verdadero, omitiendo recursos de paquetes `tracked` en Fase 1.

### 7. `ReadOnlyMirrorGuard`, matriz RBAC y piso TLP monotónico permanente

*   **Solo lectura en `@tk.chained_action` (sin bloquear `sysadmin` sobre datasets nativos):** `ODKNIngestPlugin` encadena las acciones de mutación (`package_update`, `package_patch`, `package_delete`, `package_revise`, `dataset_purge`, `package_owner_org_update`, `package_resource_reorder`, `resource_create/update/patch/delete`, `odkn_contract_upsert`, `bulk_update_private/public/delete`) **sin decorarlas con `@tk.auth_sysadmins_check`** (los wrappers `@tk.chained_action` ya se ejecutan para `sysadmin`, manteniendo intacto el comportamiento estándar de CKAN para todos los datasets nativos locales). Si el paquete objetivo existe en `odkn_ingest_item` con `sync_mode == 'tracked'` (incluyendo `sync_status == 'soft_deleted'`, impidiendo `dataset_purge` o reactivación manual) y el contexto no porta el flag interno exclusivo `context["_odkn_ingest_internal"] = True` (distinto de `_odkn_system_write`), el wrapper lanza `tk.NotAuthorized`.
*   **Piso TLP monotónico permanente (`tracked` y `forked`):**
    *   En `tracked`, solo `odkn_ingest_item_override_update` permite cambiar `local_org_override` y `local_tlp_override`, validando `assert_monotonic_tlp(item.upstream_tlp, local_tlp)` y simetría `private <-> TLP` ([`domain/tlp.py`](../../ckanext/odkn/domain/tlp.py)).
    *   En `forked`, tanto el core `ckanext/odkn/logic/action.py` (`package_update`/`package_patch`/`package_revise`/`odkn_contract_upsert`/`bulk_update_public` antes de `next_action`, independiente de `scheming` y durable ante `db downgrade`) como `logic/validators.py` (incluyendo cuando `raw_val` viene vacío, consultando `context["package"]`) preservan inmutable `odkn_fork_lineage` e impiden cualquier rebaja `local_tlp < upstream_tlp`, cerrando el bypass `fork -> TLP:CLEAR`.
*   **Matriz RBAC de acciones `odkn_ingest_*`:**

| Acción | Autorización requerida |
| :--- | :--- |
| `odkn_ingest_source_create/update/delete/list/show` | `sysadmin` (y `delete` exige `purge=True` si existen ítems `tracked` activos) |
| `odkn_ingest_source_refresh_index/preview/sync/approve_prune` | `sysadmin` |
| `odkn_ingest_run_list`, `odkn_ingest_run_show` | `sysadmin` |
| `odkn_ingest_item_list` | `sysadmin` (o filtrado estricto por paquetes autorizados vía `package_show`) |
| `odkn_ingest_item_show` | Delegada a `tk.check_access("package_show", ...)` |
| `odkn_ingest_item_override_update` | `sysadmin` o `admin` en **ambas** organizaciones (actual y destino si cambia `local_org_override`) |
| `odkn_ingest_item_fork` | `sysadmin` o `admin` de la organización `owner_org` del paquete |

### 8. CLI, ejecución periódica e interfaz `/ckan-admin`

*   **CLI (`ckan odkn ingest ...`) y `doctor`:**
    *   `worker`: extrae a nivel de módulo y reutiliza `_WarmODKNWorker` de [`cli.py`](../../ckanext/odkn/cli.py#L285-L294) escuchando la cola `odkn_ingest` (una sola cola en Fase 1 `metadata_only`, suficiente para metadatos JSON/NDJSON). Al arrancar ejecuta `assert_no_private_key_file_on_disk(cfg)` (alineado con `cli.py:doctor_cmd`), abortando si `cfg.signing_key_path` apunta a un archivo existente o si `/run/odkn-secrets/` contiene cualquier archivo regular (ignorando el directorio vacío precreado por `Dockerfile`).
    *   `tick`: comando idempotente para cron del sistema o Kubernetes CronJob (más opción `--loop-seconds 60` para modo bucle persistente con manejo de `SIGTERM` sin añadir un segundo subcomando ni contenedores efímeros por corrida); expira *leases* vencidos, encola fuentes con `next_run_at <= now()` avanzando `next_run_at = now + poll_interval_minutes`, y registra la clave `<ckan.site_id>:odkn_ingest:last_tick_at` en Redis (evitando tablas SQL extra).
    *   `refresh-index`, `preview`, `sync`, `fork`, `status`, `purge-catalog`, `gc --keep-runs 50`, y `ckan odkn doctor --role ingest`.
*   **UI administrativa delgada (`/ckan-admin/odkn-ingest/*`) y panel en ficha:**
    *   Blueprint `sysadmin` con `{{ h.csrf_input() }}` y `Cache-Control: private, no-store`: listado de fuentes con desglose de confianza (`X DSSE / Y unsigned_https`), alertas de `pending_prune_confirmation` y `last_tick_at` leído de Redis; vista de fuente con formulario de filtros + pines manuales sobre `index_snapshot_json`, `Previsualizar (dry-run)`, `Sincronizar ahora` e historial de corridas.
    *   Extensión de plantilla en `ckanext/odkn/ingest/templates/package/read_base.html` (`{% ckan_extends %}` sobrescribiendo `{% block primary_content_inner %}` con `{{ super() }}`): incluye `odkn_ingest/snippets/provenance_panel.html` solo para paquetes `tracked`/`forked` (leyendo únicamente PostgreSQL: estado, aviso de actualización upstream en forks, badge de confianza, tabla `zip_index_json` y conceptos auxiliares).

--------------------------------------------------------------------------------

## Alternatives Considered

### Alternative A: Solo CLI externo sin estado (`odkn-ckan-ingest` por HTTP Action API + YAML + cron del SO)

*   **Pros:** Cero tablas ORM, cero migraciones Alembic y cero plantillas Jinja.
*   **Cons:** Obliga a gestionar fuentes, confianza y selección en archivos YAML y cron fuera de CKAN, sin flujo interactivo de vista previa, aprobación de podas ni `fork` en el portal.
*   **Reason for Rejection:** Sacrifica la administración integrada en CKAN necesaria para operar fuentes, políticas de confianza, vista previa y bifurcaciones desde `/ckan-admin` sin editar archivos YAML ni cron fuera del portal.

### Alternative B: Plugin `IHarvester` sobre `ckanext-harvest`

*   **Pros:** Reutiliza formularios de fuentes y colas de cosecha existentes en `ckanext-harvest`.
*   **Cons:** Introduce una dependencia externa sin soporte nativo para verificación por concepto (`ODKN-E007`), indexación de contratos ZIP, piso TLP monotónico permanente ni transición `tracked -> forked` con `x-odkn.lineage[]`.
*   **Reason for Rejection:** El acoplamiento al ciclo de vida y modelo de `ckanext-harvest` añade carga de mantenimiento en CKAN 2.11 sin cubrir las garantías de confianza, linaje y TLP requeridas.

### Alternative C: Sobrecargar `ckanext/odkn/mirror/` y `ODKNPlugin` en un solo plugin monolítico

*   **Pros:** Evita registrar un segundo entry point en `ckan.plugins`.
*   **Cons:** Rompe la invariante de cero imports de `ckan` en `odkn-ckan-mirror` y obliga a portales solo-publicadores a cargar tablas ORM, migraciones y código HTTP saliente.
*   **Reason for Rejection:** Separar `odkn_ingest` como plugin opt-in en `ckanext/odkn/ingest/` preserva la independencia del publicador `odkn` y del cliente CLI standalone `odkn-ckan-mirror`.

### Alternative D: Re-firmar paquetes `tracked` localmente como `custodian`

*   **Pros:** Expondría espejos dentro del mismo `/odkn/static/current/` del portal local.
*   **Cons:** Atribuye firma local `custodian` a metadatos de terceros (posiblemente sin firma o revocados), habilita ciclos entre portales y provoca reconstrucciones `O(N^2)` del snapshot estático.
*   **Reason for Rejection:** Solo un paquete bifurcado (`forked`) con nueva URI local y `x-odkn.lineage[]` verificable hacia su ancestro puede firmarse con la clave Ed25519 local sin falsear autoría ni abrir bucles.

### Alternative E: Implementar *3-way merge* / *rebase* estilo Git sobre paquetes CKAN

*   **Pros:** Intentaría fusionar ediciones locales con actualizaciones upstream.
*   **Cons:** CKAN almacena paquetes en filas SQL planas, no en un DAG Git, y el *merge* automático sobre tablas/esquemas divergentes produce conflictos opacos y corrupción de metadatos.
*   **Reason for Rejection:** El modelo de dos estados (`tracked` sincronizado vs. `forked` desacoplado con aviso de divergencia y linaje ODKN v0.3) entrega persistencia y grafo de derivación sin el costo operativo ni la tasa de error del *auto-merge*.

### Alternative F: Implementar `BundleProtocolAdapter`, `bounded_copy` de ZIPs, `MirrorStore` POSIX y `croniter` desde Fase 1

*   **Pros:** Entregaría copia física de ZIPs, nodos `/odkn/v1/*` y sintaxis cron completa en un solo hito.
*   **Cons:** Introduce riesgos de *zip bombs*, explosión de recursos en globs (`censo-2024`), volúmenes POSIX compartidos con riesgo sobre `SliceStore`, GC de 24 h y una dependencia cron adicional para capacidades no ejercitadas por `datos-bo`.
*   **Reason for Rejection:** Fase 1 reduce el riesgo operativo apoyándose en PostgreSQL `JSONB`, `metadata_only` e intervalos simples, difiriendo `bounded_copy` (con volumen aislado `mirror_dir`) y `BundleProtocolAdapter` a Fase 2.

### Alternative G: Bloquear solo lectura únicamente en `IAuthFunctions` (con `@tk.auth_sysadmins_check` en acciones core) o mediante SQLAlchemy `before_flush`

*   **Pros:** Mantiene la lógica de rechazo en hooks de autorización o en la capa ORM.
*   **Cons:** Decorar acciones core con `@tk.auth_sysadmins_check` provoca bloqueo de `sysadmin` sobre datasets nativos locales donde el auth core exige membresía de organización, mientras un listener global `before_flush` introduce riesgos de *autoflush* reentrante con escrituras internas y migraciones.
*   **Reason for Rejection:** Aplicar `ReadOnlyMirrorGuard` directamente en `@tk.chained_action` intercepta tanto a editores como a `sysadmin` exclusivamente sobre ítems `tracked` sin alterar el comportamiento de CKAN sobre datasets locales ni acoplar hooks globales de SQLAlchemy.

--------------------------------------------------------------------------------

## Risks & Mitigations

| Riesgo | Impacto | Mitigación en Fase 1 |
| :--- | :--- | :--- |
| **Compromiso de origen en `https_manifest_pinned`** (servidor upstream comprometido entrega manifiesto con SHA-256 válido sin firma DSSE) | Inyección de metadatos maliciosos o manipulación de contenido en datasets `unsigned_https` | Opt-in explícito por fuente (`dsse_verified` por defecto), saneamiento obligatorio `sanitize_markdown_ipi()`, badge visible `unsigned_https`, `ODKN-E007` siempre *fail-closed* si aparecen firmas DSSE, y cortacircuitos ante bajas `> 25%`. |
| **Deriva de esquemas `ckanext-scheming` personalizados** | Portales con esquemas JSON propios podrían descartar campos de procedencia | Solo se escriben punteros mínimos vía `adapters/scheming.py` (`extras` fallback seguro); la fuente de verdad de procedencia y resúmenes vive en `odkn_ingest_item`. |
| **Sensibilidad al orden de plugins y actualizaciones de CKAN en acciones encadenadas** | Un cambio en nombres o firmas de acciones core de CKAN 2.12+ podría dejar mutaciones sin guardia | `ckan odkn doctor --role ingest` valida el orden `odkn`/`xloader` -> `odkn_ingest`; pruebas de integración verifican cada acción mutadora de CKAN 2.11 y el paso limpio de `sysadmin` en datasets locales. |
| **Presión de reindexado Solr y tamaño `JSONB` cerca del techo de 2,500 datasets** | Latencia en `sync` masivos y crecimiento de PostgreSQL | Commits incrementales por ítem, `index_snapshot_json <= 16 MiB`, `raw_pack_json <= 4 MiB`, `referenced_concepts_json <= 64 KiB`, `errors_json <= 100` entradas, y `odkn_ingest_run` podado con `gc --keep-runs 50`. |
| **Cambios en el formato estático `odkn catalog export` de `datos-bo`** | Errores de parseo en nuevas versiones mayores del catálogo | Validación estricta de `catalog_format_version` mayor `"1"`, contención de rutas relativas y estado `stale` sin borrado ante fallos de parseo o red. |

--------------------------------------------------------------------------------

## Non-Functional Requirements

### Seguridad y privacidad

*   **Aislamiento de clave Ed25519 y `SliceStore`:** `odkn-ingest-worker` no monta `odkn_private_keys` ni `storage_dir`/`static_clear_dir`, y aborta al iniciar si el archivo de `ckanext.odkn.signing_key_path` existe/es legible en disco o en `/run/odkn-secrets/`.
*   **Defensa SSRF y parsing acotado:** *dialer* de socket con IP validada y fijada en cada salto (`max_redirects = 3`), `session.trust_env = False`, solo HTTPS por defecto, contención de rutas del manifiesto, topes de lectura en streaming y AST JSON sin `eval`.
*   **Integridad de confianza y anti-inyección:** sin TOFU silencioso; `ODKN-E007` siempre *fail-closed* por concepto con verificación de bytes crudos; `unsigned_https` requiere opt-in y `sanitize_markdown_ipi()`; rutas `/ckan-admin/odkn-ingest/*` restringidas a `sysadmin` con `{{ h.csrf_input() }}` y `Cache-Control: private, no-store`.
*   **Monotonicidad TLP permanente:** `assert_monotonic_tlp` bloquea toda rebaja `local_tlp < upstream_tlp` en `tracked`, en resurrecciones `soft_deleted -> active` y en paquetes `forked`.

### Rendimiento, cuotas y límites operativos

| Dimensión | Defecto | Límite duro | Punto de aplicación |
| :--- | :--- | :--- | :--- |
| Catálogos externos configurados | 10 | 50 | `odkn_ingest_source_create` |
| Datasets `tracked` por catálogo | 50 | 500 | `planner.py` (`limit_count` con retención de activos) |
| Total de datasets `tracked` en el portal | 500 | 2,500 | `planner.py` (cuota global) |
| Intervalo mínimo de sondeo | 60 min (en `hourly`; defecto `manual`) | `>= 5 min` (piso) | Validador de `schedule_preset` / `poll_interval_minutes` |
| Concurrencia (workers globales / por fuente) | 1 / 1 | 4 / 1 | Índice único parcial `UNIQUE (source_id)` + cola `odkn_ingest` |
| Timeout de corrida / `read` HTTP | 5 min / 20 s | 15 min / 30 s | Job RQ + `http_client.py` (`connect=10 s`) |
| Tamaño máximo de `index_snapshot_json` | 16 MiB | 16 MiB | Lectura streaming `http_client.py` |
| Tamaño máximo de `raw_pack_json` / contrato externo | 4 MiB | 4 MiB | `http_client.py` + `ckanext.odkn.max_contract_bytes` |
| Rutas ZIP indexadas por dataset (`zip_index_json`) | 200 entradas | 500 entradas | Parser de contratos -> `zip_index_json` |
| Conceptos auxiliares (`referenced_concepts_json`) | 100 entradas (`<= 64 KiB`) | 100 entradas (`<= 64 KiB`) | `projector.py` |
| Cortacircuitos de transporte consecutivo | 5 errores consecutivos | 5 errores consecutivos | `sync_engine.py` |
| Descarga física de ZIP / `xloader` en `tracked` (Fase 1) | 0 bytes / desactivado | 0 bytes / desactivado | Modo `metadata_only` + supresión `xloader_submit` |

### Observabilidad y depuración SRE

*   Emisión de eventos JSON estructurados reutilizando [`ckanext/odkn/logging_utils.py`](../../ckanext/odkn/logging_utils.py) (`log_event(..., **extra)` sin modificar el módulo): `odkn_ingest_run_started`, `odkn_ingest_index_refreshed`, `odkn_ingest_trust_failed`, `odkn_ingest_item_upserted`, `odkn_ingest_item_forked`, `odkn_ingest_item_failed`, `odkn_ingest_churn_halted`, `odkn_ingest_run_completed`.
*   Historial persistente en `odkn_ingest_run` (últimas 50 corridas por fuente, podado por `ckan odkn ingest gc --keep-runs 50`) consultable vía API, CLI (`status`) y `/ckan-admin`.
*   Diagnóstico en `ckan odkn doctor --role ingest` (revisión Alembic, orden de plugins `odkn`/`xloader` -> `odkn_ingest`, ausencia de clave privada en disco, cola Redis `odkn_ingest`, último `tick` y vencimiento `not_after` de claves fijadas).

### Despliegue (Rollout) y reversión (Rollback)

*   **Despliegue opt-in:** inactivo por defecto hasta añadir `odkn_ingest` (después de `odkn` y `xloader`) en `ckan.plugins` y ejecutar `ckan db upgrade -p odkn_ingest`. Compatible con instalaciones v1 sin migración de datos existentes.
*   **Reversión segura:** detener worker/cron de ingesta, ejecutar `ckan odkn ingest purge-catalog <slug>` (limpia paquetes `tracked`, conservando paquetes `forked` con su `odkn_fork_lineage` congelado intacto), retirar `odkn_ingest` de `ckan.plugins` y ejecutar `ckan db downgrade -p odkn_ingest`.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

El plan se organiza en **5 fases incrementales**, cada una compilable, revisable y con su propio *checkpoint* ejecutable.

### Fase 1: Frontera compartida en `odkn`, fachada DSSE en `sdk.py` y guardas del publicador

#### 1.1 `ckanext/odkn/sdk.py` (Modify)
*   **Type / Scope:** Fachada exclusiva del SDK `odkn` y `cryptography`.
*   **Proposed Changes:**
    *   Añadir `DSSEVerificationResult` (dataclass: `verified: bool`, `kid: str | None`, `payload_sha256: str`, `error_code: str | None`, `reason: str | None`) y `verify_dsse_concept_envelopes(envelopes: Sequence[Mapping[str, Any]], raw_bytes: bytes, trusted_keys: Sequence[Mapping[str, Any]], *, now: dt.datetime | None = None) -> DSSEVerificationResult`, exportándolos en `__all__`.
    *   Verificar firma Ed25519 sobre PAE contra claves fijadas `ed25519:<64-hex>` no revocadas ni vencidas (`not_after`), recomputar `sha256_bytes(raw_bytes)` y exigir coincidencia con `subject[].digest.sha256`; devolver `error_code = "ODKN-E007"` ante cualquier discrepancia, ausencia de bytes crudos, firma inválida o clave revocada/expirada.

#### 1.2 `ckanext/odkn/domain/provenance.py` (Create)
*   **Type / Scope:** Módulo de dominio puro (cero imports de `ckan`).
*   **Proposed Changes:**
    *   Definir constantes `ORIGIN_MODE_LOCAL = "local"`, `ORIGIN_MODE_MIRRORED = "mirrored"`, `ORIGIN_MODE_FORKED = "forked"` y claves `PROVENANCE_EXTRA_KEYS = ("odkn_origin_mode", "odkn_upstream_uri", "odkn_fork_lineage")`.
    *   Implementar parser/validador de `odkn_fork_lineage` hacia `CrossDatasetRef` (incluyendo `sha256`, `upstream_tlp` y metadatos de proceso) y predicados `is_tracked_mirrored_package(pkg_dict)` / `is_forked_package(pkg_dict)`.

#### 1.3 `ckanext/odkn/domain/tlp.py`, `domain/models.py` y `domain/contract.py` (Modify)
*   **Type / Scope:** Dominio TLP y contratos ODKN (cero imports de `ckan`).
*   **Proposed Changes:**
    *   En `domain/tlp.py`: añadir `assert_monotonic_tlp(upstream_tlp, local_tlp)` y `resolve_effective_mirrored_tlp(upstream_tlp, local_override)` reutilizando `ckanext.odkn.sdk.tlp_rank` y `parse_tlp`.
    *   En `domain/models.py`: añadir campo opcional `sha256: str | None = None` a `CrossDatasetRef`.
    *   En `domain/contract.py`: emitir `sha256` cuando esté presente en `sanitize_cross_dataset_refs()` / `render_concept_markdown()` para `x-odkn.lineage[]` y añadir `sha256` en `x-odkn.distributions[]` (reutilizando el mapeo existente de CKAN `size -> byte_size`).

#### 1.4 `ckanext/odkn/adapters/scheming.py` y `ckanext/odkn/logic/validators.py` (Modify)
*   **Type / Scope:** Adaptador `scheming` y validadores de esquema de `odkn`.
*   **Proposed Changes:**
    *   En `adapters/scheming.py`: añadir `get_odkn_provenance_fields(pkg_dict)` y `set_odkn_provenance_fields(pkg_dict, updates)` persistiendo siempre `odkn_origin_mode`, `odkn_upstream_uri` y `odkn_fork_lineage` en `package.extras` (leyendo con fallback desde claves top-level si un esquema personalizado las declarara), evitando que `ckanext-scheming` descarte claves no declaradas en `schemas/odkn_dataset_example.json`.
    *   En `logic/validators.py`: validar que, si el paquete en `context.get("package")` posee `odkn_fork_lineage.upstream_tlp`, tanto un valor explícito como un `raw_val` vacío/ausente en `odkn_tlp` no puedan rebajar el TLP efectivo por debajo de `upstream_tlp`.

#### 1.5 `ckanext/odkn/logic/action.py`, `blueprints/odkn_api.py`, `plugin.py` y `helpers.py` (Modify)
*   **Type / Scope:** Acciones core `odkn`, API HTTP `/odkn/v1/*`, hooks del plugin y helper Jinja (sin editar `ckanext/odkn/templates/package/read_base.html`).
*   **Proposed Changes:**
    *   En `logic/action.py`: aplicar de forma independiente de `scheming` la inmutabilidad de `odkn_origin_mode`/`odkn_upstream_uri`/`odkn_fork_lineage` y `assert_monotonic_tlp` sobre paquetes `forked` en `odkn_contract_upsert`, en wrappers `@tk.chained_action` sobre `package_update`/`package_patch`/`package_revise` y **antes** de `next_action` en `bulk_update_public` (lanzando `tk.ValidationError` si algún paquete `forked` rebaja su `upstream_tlp`, y omitiendo paquetes `tracked`); omitir `enqueue_materialize`/`enqueue_purge` sobre paquetes `tracked` en `bulk_update_*` y `datastore_create`/`datastore_delete`.
    *   En `blueprints/odkn_api.py`: componer el filtro Solr `fq` con `-extras_odkn_origin_mode:"mirrored"` (combinado con `AND` junto a `since_param`), paginar `package_search` (`rows=1000`, `fl=["id"]`) e intersectar en memoria contra una sola consulta SQL bulk (`SELECT package_id FROM package_extra WHERE key = 'odkn_slice_sha256' AND value <> ''`), sin introducir campos Solr no estándar.
    *   En `plugin.py`: en `before_dataset_index`, indexar únicamente `extras_odkn_origin_mode`; omitir `enqueue_materialize` y `enqueue_purge` en `after_dataset_*` (incluido `_odkn_system_write` en `after_dataset_delete`) y `after_resource_*` (resolviendo `package_id` desde `resource_dict` o `model.Resource.get` y respetando `_odkn_system_write`) para paquetes `tracked`; en `before_dataset_view` (con `flask.has_request_context()`), guardar en `flask.g` el enlace alternativo vinculado al ID/slug de la petición (`""` para `tracked`) y leer `flask.g` en `_inject_odkn_link_header`.
    *   En `helpers.py`: devolver `""` para paquetes `tracked` desde `odkn_dataset_alternate_link(pkg_dict)` (preservando el tipo `Markup` existente para `local`/`forked`).

#### 1.6 `ckanext/odkn/jobs/signer_worker.py`, `storage/static_publisher.py`, `cli.py` y `tests/unit/test_provenance_and_tlp.py` (Modify / Create)
*   **Type / Scope:** Worker de firma, publicador estático, CLI core y pruebas unitarias de Fase 1.
*   **Proposed Changes:**
    *   En `signer_worker.py`: excluir paquetes `tracked` en `_query_active_clear_ids()` y `materialize_dataset_for_pkg()`; en `_extract_raw_cross_refs()`, incorporar `odkn_fork_lineage` leído desde `pkg_dict` sin importar ni consultar tablas de `odkn_ingest`.
    *   En `static_publisher.py`: cortocircuitar `purge_dataset_from_static()` si `dataset_id` no figura en el snapshot publicado.
    *   En `cli.py`: excluir `tracked` en `materialize --all` y `reconcile-static`; extraer `_WarmODKNWorker` a nivel de módulo; en `doctor_cmd`, aceptar `--role ingest` y ramificar `elif role == "ingest":` **antes** de las verificaciones de `public_keys_json` y `storage_dir`, delegando en `ckanext.odkn.ingest.cli:run_ingest_doctor`.
    *   En `tests/unit/test_provenance_and_tlp.py` (Create): probar `verify_dsse_concept_envelopes` (`ODKN-E007`, `not_after`, `revoked`, desajuste de bytes crudos), `assert_monotonic_tlp`, `get/set_odkn_provenance_fields` bajo `scheming_active=True/False`, `odkn_fork_lineage` en `x-odkn.lineage[]` (`sha256` + proceso) y `x-odkn.distributions[]` (`sha256` + `size -> byte_size`).
*   **Checkpoint Fase 1:** `ruff check ckanext tests && mypy ckanext/odkn && pytest tests/unit/test_provenance_and_tlp.py tests/unit -v`.

---

### Fase 2: Esquema Alembic canónico, dominio puro de ingesta y `CatalogExportAdapter` anti-SSRF

#### 2.1 Paquetes, configuración y migración Alembic (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/__init__.py`
    *   `ckanext/odkn/ingest/config.py`
    *   `ckanext/odkn/ingest/model/__init__.py`
    *   `ckanext/odkn/ingest/model/tables.py`
    *   `ckanext/odkn/migration/__init__.py`
    *   `ckanext/odkn/migration/odkn_ingest/alembic.ini`
    *   `ckanext/odkn/migration/odkn_ingest/env.py`
    *   `ckanext/odkn/migration/odkn_ingest/script.py.mako`
    *   `ckanext/odkn/migration/odkn_ingest/versions/0001_initial_odkn_ingest.py`
*   **Proposed Changes:**
    *   En `ingest/config.py`: definir `ODKNIngestConfig` (`dataclass(frozen=True)`) leyendo claves `ckanext.odkn.ingest.*` y reutilizando `ckanext.odkn.max_contract_bytes` desde `load_odkn_config()` (sin clave duplicada en `ckanext.odkn.ingest.*`): `allow_insecure_http` (`False`), `max_sources` (`25`), `max_items_per_source` (`500`), `max_portal_items` (`2000`), `min_poll_minutes` (`5`), `http_connect_timeout_s` (`10`), `http_read_timeout_s` (`20`, techo `30`), `queue_wait_timeout_s` (`300`), `job_timeout_s` (`300`, techo `900`), `sync_inline_jobs` (`False`), `max_index_bytes` (`16 MiB`), `max_pack_bytes` (`4 MiB`), `max_zip_indexed_entries` (`200`, techo `500`), `churn_threshold_default` (`0.25`) y `consecutive_transport_error_limit` (`5`).
    *   En `ingest/model/tables.py` y `0001_initial_odkn_ingest.py`: crear únicamente las **3 tablas** de §3 heredando de `toolkit.BaseModel` (`odkn_ingest_source`, `odkn_ingest_item` con `source_id` nullable `ON DELETE SET NULL`, y `odkn_ingest_run` con columna `created_at TIMESTAMPTZ NOT NULL DEFAULT now()` e índice único parcial `UNIQUE (source_id) WHERE status IN ('queued', 'running')`), con `downgrade()` reversible.

#### 2.2 Dominio puro de ingesta (cero imports de `ckan`) (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/domain/__init__.py`
    *   `ckanext/odkn/ingest/domain/models.py`
    *   `ckanext/odkn/ingest/domain/rules.py`
    *   `ckanext/odkn/ingest/domain/zip_contract.py`
*   **Proposed Changes:**
    *   En `models.py`: definir dataclasses para fuentes, índices, nodos, aristas, packs, atribuciones, planes de selección, resumen de corridas y entradas de índice ZIP.
    *   En `rules.py`: implementar validación del AST JSON (`validate_selection_rules`, precedencia `exclude > include ∪ filters`), hash determinista de configuración (`compute_config_sha256`), validación `poll_interval_minutes >= 5`, detección de ciclos contra `base_uri`/`did` y `x-odkn.lineage[]`, y `plan_selection` con retención de activos y cálculo de `drop_ratio`.
    *   En `zip_contract.py`: extraer rutas internas/globs a nivel de dataset (`<= max_zip_indexed_entries`) desde contratos compilados del pack, `catalog_variables.ndjson` y `sdk.parse_and_extract_contract()`.

#### 2.3 Cliente HTTP anti-SSRF, `CatalogExportAdapter` y pruebas unitarias (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/adapters/__init__.py`
    *   `ckanext/odkn/ingest/adapters/http_client.py`
    *   `ckanext/odkn/ingest/adapters/catalog_export.py`
    *   `tests/unit/test_ingest_rules_and_planner.py`
    *   `tests/unit/test_ingest_http_and_adapters.py`
*   **Proposed Changes:**
    *   En `http_client.py`: implementar `HTTPAdapter` / *dialer* personalizado con validación y fijación de IP pública contra *DNS rebinding* preservando TLS SNI y validación de certificado, `session.trust_env = False`, redirecciones manuales (`max_redirects = 3`), `If-None-Match` (`304`), contención de rutas relativas y lectura streaming con tope de bytes y SHA-256.
    *   En `catalog_export.py`: implementar descubrimiento con subruta (`<base>/.well-known/odkn.json` opcional con fallback directo en HTTP 404 a `<base>/catalog_manifest.json`), validación de `catalog_format_version` mayor `"1"`, verificación SHA-256 de las 4 tablas NDJSON (`bundle_summaries`, `catalog_nodes`, `catalog_edges`, `catalog_variables`) + `attributions_index.json` opcional (indexado por `attribution_id`), resolución multi-shard leyendo el ítem desde `pack["items"][node_key]` en el shard indicado por `node["doc_pack"]`, fallback URI canónica `<normalized_base_url>#<node_key>`, fórmula determinista `upstream_digest = sha256(canonical_json({manifest_entry_sha256, node_record, pack_item, attribution}))`, reglas *fail-closed* de TLP/`TLP:RED`/`status: active`/rutas relativas, invocación de `sdk.verify_dsse_concept_envelopes()` (`ODKN-E007`) y saneamiento `sdk.sanitize_markdown_ipi()`.
    *   En `tests/unit/test_ingest_rules_and_planner.py` y `tests/unit/test_ingest_http_and_adapters.py`: cubrir AST, precedencia, ciclos, retención bajo `limit=50`, cortacircuitos `> 25%`, `poll_interval_minutes >= 5`, bloqueos SSRF/*DNS rebinding*, fixture multi-shard `datos-bo` en `/datos-bo`, `304`, `ODKN-E007`, `sanitize_markdown_ipi()`, tope `200`/`500` de `zip_index_json` y 0 bytes descargados de ZIPs.
*   **Checkpoint Fase 2:** `python -c "import ckanext.odkn.ingest.domain.rules"` (sin CKAN) y `pytest tests/unit/test_ingest_rules_and_planner.py tests/unit/test_ingest_http_and_adapters.py --cov=ckanext.odkn.ingest.domain --cov=ckanext.odkn.ingest.adapters --cov-branch --cov-fail-under=85 -v`.

---

### Fase 3: Motor de sincronización, `Projector`, `ForkService` y worker RQ aislado

#### 3.1 Servicios de aplicación (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/services/__init__.py`
    *   `ckanext/odkn/ingest/services/sync_engine.py`
    *   `ckanext/odkn/ingest/services/projector.py`
    *   `ckanext/odkn/ingest/services/fork_service.py`
*   **Proposed Changes:**
    *   En `sync_engine.py`: expirar transaccionalmente *leases* vencidos (`lease_expires_at < now()`), validar *fencing* (`WHERE id = :run_id AND status = 'running'`), separar `304 Not Modified` de `last_converged_config_sha256`, actualizar incrementalmente ítem por ítem, aplicar cortacircuitos de transporte (`5` fallos consecutivos -> `stale`) y de bajas (`> 25%` -> `pending_prune_confirmation`), refrescar `upstream_latest_digest` en ítems `forked`, actualizar `last_manifest_etag` solo en `succeeded` y registrar eventos con `logging_utils.log_event`.
    *   En `projector.py`: fijar la constante `ODKN_INGEST_UUID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://odkn.org/ckanext-odkn/ingest/v1")` y `package_id = str(uuid.uuid5(ODKN_INGEST_UUID_NAMESPACE, f"{source_id}:{upstream_concept_uri}"))`; generar slugs CKAN deterministas (`[a-z0-9_-]`, máximo 100 caracteres, sufijo `-<8hex>` del `package_id` ante colisión); pasar `context["_odkn_ingest_internal"] = True`; reactivar en sitio `soft_deleted -> active` preservando `local_org_override`/`local_tlp_override`; persistir `raw_pack_json`/`zip_index_json`/`referenced_concepts_json` en PostgreSQL y proyectar distribuciones con URL externa escribiendo `size` (bytes) y `hash`/`sha256` en CKAN (omitiendo distribuciones con `path:` relativo sin URL absoluta de `resources[]`).
    *   En `fork_service.py`: ejecutar transición atómica `tracked -> forked` congelando `odkn_fork_lineage` (con `upstream_tlp`) en `package.extras` vía `adapters/scheming.py:set_odkn_provenance_fields`, liberando la edición local y encolando materialización en `odkn-worker`.

#### 3.2 Cola RQ `odkn_ingest`, worker y `tick` (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/jobs/__init__.py`
    *   `ckanext/odkn/ingest/jobs/worker.py`
*   **Proposed Changes:**
    *   Implementar jobs `refresh_index_job`, `sync_source_job` y `approve_prune_job`, respetando `cfg.sync_inline_jobs` para ejecución síncrona determinista en pruebas de integración y pasando la corrida a `failed` si `tk.enqueue_job` falla.
    *   Implementar `tick_due_sources()` expirando *leases* vencidos, encolando fuentes con `next_run_at <= now()`, avanzando `next_run_at = now + poll_interval_minutes` al encolar, y escribiendo el timestamp RFC3339 en la clave Redis `<ckan.site_id>:odkn_ingest:last_tick_at`.
    *   Implementar `assert_no_private_key_file_on_disk(cfg)` alineado con `cli.py:doctor_cmd`: abortar si `cfg.signing_key_path` apunta a un archivo existente o si `/run/odkn-secrets/` contiene cualquier archivo regular (permitiendo el directorio vacío creado por `Dockerfile`).
*   **Checkpoint Fase 3:** `ruff check ckanext tests && mypy ckanext/odkn`.

---

### Fase 4: `ReadOnlyMirrorGuard`, RBAC, 15 acciones `odkn_ingest_*`, CLI, UI `/ckan-admin` e integración

#### 4.1 `ReadOnlyMirrorGuard`, `IAuthFunctions` e `IActions` (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/logic/__init__.py`
    *   `ckanext/odkn/ingest/logic/guard.py`
    *   `ckanext/odkn/ingest/logic/auth.py`
    *   `ckanext/odkn/ingest/logic/action.py`
*   **Proposed Changes:**
    *   En `guard.py`: consultar en `O(1)` `odkn_ingest_item` (`sync_mode == 'tracked'`, incluyendo `soft_deleted`) emparejando por `ckan_package_id` o `ckan_package_name`; omitir el bloqueo únicamente cuando `context.get("_odkn_ingest_internal") is True` (nunca con `_odkn_system_write`). Resolver el paquete objetivo por acción encadenada: `id`/`name` en `package_update`/`package_patch`/`package_delete`/`dataset_purge`/`package_owner_org_update`/`package_resource_reorder`/`odkn_contract_upsert`; `match.id`/`match.name` en `package_revise`; `package_id` o lookup por `resource.id` en `resource_create/update/patch/delete`; lista `datasets[]` en `bulk_update_private/public/delete`.
    *   En `auth.py`: implementar exactamente la matriz RBAC de §7 para las 15 acciones `odkn_ingest_*`.
    *   En `action.py`: implementar las 15 acciones `odkn_ingest_*` según la tabla de contratos inferior, los wrappers `@tk.chained_action` (sin `@tk.auth_sysadmins_check`) sobre las 15 acciones core de mutación, y el wrapper condicional de `xloader_submit` registrado únicamente si `p.plugin_loaded("xloader")`. Al editar una fuente: modificar confianza (`trusted_pubkeys_json`, `trust_mode`) limpia tanto `last_manifest_etag` como `last_converged_config_sha256`; modificar reglas de selección o `limit_count` limpia únicamente `last_converged_config_sha256`. Bloquear cambios a `base_url` una vez exista algún ítem en `odkn_ingest_item`.

| Acción `odkn_ingest_*` | Modo | Entradas clave | Salida / Errores clave |
| :--- | :--- | :--- | :--- |
| `odkn_ingest_source_create` | Write | `slug`, `title`, `base_url`, `target_org_id`, `trust_mode?`, `trusted_pubkeys_json?`, `selection_rules_json?`, `limit_count?`, `schedule_preset?`, `poll_interval_minutes?` | Dict de fuente (sin `index_snapshot_json`); `ValidationError` si excede `max_sources` o reglas inválidas |
| `odkn_ingest_source_update` | Write | `id` o `slug` + campos editables (inmutable `base_url` con ítems) | Dict de fuente actualizado (sin `index_snapshot_json`) |
| `odkn_ingest_source_delete` | Write | `id` o `slug`, `purge: bool = False` | `{deleted: True, purged_tracked: int, preserved_forked: int}`; exige `purge=True` si hay `tracked` activos |
| `odkn_ingest_source_list` | `@side_effect_free` | `include_disabled?: bool` | Lista de fuentes con conteos resumidos (excluye `index_snapshot_json`) |
| `odkn_ingest_source_show` | `@side_effect_free` | `id` o `slug` | Detalle de fuente + conteos por estado/confianza (excluye `index_snapshot_json` de 16 MiB) |
| `odkn_ingest_source_refresh_index` | Write | `id` o `slug` | `{run_id, status: "queued"}`; `ValidationError({"lease": ["409 Conflict: ..."]})` ante corrida activa |
| `odkn_ingest_source_preview` | `@side_effect_free` | `id` o `slug`, `selection_rules_json?`, `limit_count?` | `{matched, selected, capped, items: [...], notes: [...]}` desde `index_snapshot_json` sin HTTP |
| `odkn_ingest_source_sync` | Write | `id` o `slug`, `dry_run?: bool` | `{run_id, status: "queued"}`; `ValidationError({"lease": ["409 Conflict: ..."]})` ante corrida activa |
| `odkn_ingest_source_approve_prune` | Write | `id` o `slug`, `run_id` | `{run_id, status: "queued"}`; `ValidationError({"lease": ["409 Conflict: ..."]})` ante corrida activa |
| `odkn_ingest_item_list` | `@side_effect_free` | `source_id?`, `sync_mode?`, `sync_status?`, `limit?`, `offset?` | `{count, results: [...]}` (excluye `raw_pack_json`) |
| `odkn_ingest_item_show` | `@side_effect_free` | `id` o `package_id`, `include_raw_pack?: bool` | Detalle completo (`zip_index_json`, `referenced_concepts_json`, divergencia fork) |
| `odkn_ingest_item_override_update` | Write | `id` o `package_id`, `local_org_override?`, `local_tlp_override?` | Ítem actualizado; `ValidationError` si viola `assert_monotonic_tlp` o simetría `private <-> TLP` |
| `odkn_ingest_item_fork` | Write | `id` o `package_id`, `process?: {standard?, engine?, job?, repository?}` | Ítem `forked` + `odkn_fork_lineage` congelado; encola materialización en `odkn-worker` |
| `odkn_ingest_run_list` | `@side_effect_free` | `source_id?`, `limit?` | Lista paginada de corridas `odkn_ingest_run` |
| `odkn_ingest_run_show` | `@side_effect_free` | `id` | Detalle completo de corrida (`counts_json`, `errors_json`, `lease_expires_at`, `created_at`) |

#### 4.2 CLI, helpers, plugin, Admin UI y plantillas (Create)
*   **Target Files (explícitos):**
    *   `ckanext/odkn/ingest/cli.py`
    *   `ckanext/odkn/ingest/helpers.py`
    *   `ckanext/odkn/ingest/plugin.py`
    *   `ckanext/odkn/ingest/blueprints/__init__.py`
    *   `ckanext/odkn/ingest/blueprints/admin_ui.py`
    *   `ckanext/odkn/ingest/templates/odkn_ingest/index.html`
    *   `ckanext/odkn/ingest/templates/odkn_ingest/source_form.html`
    *   `ckanext/odkn/ingest/templates/odkn_ingest/source_detail.html`
    *   `ckanext/odkn/ingest/templates/odkn_ingest/preview.html`
    *   `ckanext/odkn/ingest/templates/odkn_ingest/snippets/provenance_panel.html`
    *   `ckanext/odkn/ingest/templates/package/read_base.html`
    *   `tests/integration/test_odkn_ingest_plugin.py`
*   **Proposed Changes:**
    *   En `cli.py`: implementar grupo `ingest_cli` con subcomandos `worker`, `tick [--loop-seconds N]`, `refresh-index`, `preview`, `sync`, `fork`, `status`, `purge-catalog`, `gc --keep-runs 50`, y `run_ingest_doctor()` (verificando orden `odkn`/`xloader` -> `odkn_ingest`, Alembic head, ausencia de archivo de clave privada en disco, cola `odkn_ingest`, `last_tick_at` en Redis y expiración `not_after`).
    *   En `plugin.py`: implementar `ODKNIngestPlugin` (`IConfigurer`, `IConfigDeclaration`, `IBlueprint`, `IActions`, `IAuthFunctions`, `ITemplateHelpers`, `IClick`), adjuntando `ingest_cli` idempotente sobre `odkn_cli` y devolviendo `[]` en `get_commands()`.
    *   En `helpers.py`: exponer `odkn_ingest_get_item_for_package(pkg_id)` leyendo exclusivamente PostgreSQL.
    *   En `blueprints/admin_ui.py`: registrar rutas bajo `/ckan-admin/odkn-ingest` (`GET /`, `GET /sources/new`, `POST /sources`, `GET /sources/<slug>`, `POST /sources/<slug>/edit`, `POST /sources/<slug>/refresh`, `POST /sources/<slug>/preview`, `POST /sources/<slug>/sync`, `POST /sources/<slug>/prune/approve`, `POST /sources/<slug>/delete`, `POST /items/<id>/override`, `POST /items/<id>/fork`) con guard `sysadmin`, CSRF (`{{ h.csrf_input() }}`) y `Cache-Control: private, no-store`.
    *   En `templates/package/read_base.html`: extender vía `{% ckan_extends %}` el bloque `{% block primary_content_inner %}` (invocando `{{ super() }}`) para incluir `odkn_ingest/snippets/provenance_panel.html` solo en paquetes `tracked`/`forked`.
    *   En `tests/integration/test_odkn_ingest_plugin.py`: activar `odkn_ingest` vía `@pytest.mark.ckan_config` con `ckanext.odkn.ingest.sync_inline_jobs = true`, probar contra fixture HTTP `datos-bo`: `refresh_index -> editar reglas -> sync` (convergiendo aun con `304`), *lease* `UNIQUE (source_id)` devolviendo `ValidationError` (`409 Conflict`) y expiración transaccional en modo `manual`, bloqueo `@tk.chained_action` frente a `sysadmin` en las 15 acciones mutadoras (incluyendo `soft_deleted` y `package_owner_org_update`) confirmando acceso intacto de `sysadmin` sobre datasets nativos locales, preservación de overrides en resincronización y resurrección, transición `tracked -> forked` con piso TLP permanente (con y sin `scheming`, incluyendo `bulk_update_public` y `odkn_contract_upsert`), aserción explícita de que `odkn_ingest_item.source_id IS NULL` y `sync_mode == 'forked'` tras `source_delete(purge=True)` y supervivencia tras `db downgrade`, exclusión Solr + intersección SQL `package_extra` en `/odkn/v1/catalog/index`, supresión de `enqueue_purge`/`xloader_submit` y `before_dataset_view` en cabeceras `Link:`.
*   **Checkpoint Fase 4:** `pytest --ckan-ini=test.ini tests/integration/test_odkn_ingest_plugin.py -v`.

---

### Fase 5: Empaquetado, Docker Compose `--profile ingest`, CI y E2E

#### 5.1 `pyproject.toml` (Modify)
*   **Type / Scope:** Entry points, `package-data` por subpaquete y `mypy` (cero dependencias runtime nuevas).
*   **Proposed Changes:**
    *   Registrar `odkn_ingest = "ckanext.odkn.ingest.plugin:ODKNIngestPlugin"` en `[project.entry-points."ckan.plugins"]`.
    *   Declarar entradas explícitas en `[tool.setuptools.package-data]` para `"ckanext.odkn.ingest" = ["templates/**/*.html"]` y `"ckanext.odkn.migration" = ["odkn_ingest/alembic.ini", "odkn_ingest/script.py.mako"]`.
    *   Añadir `[[tool.mypy.overrides]]` para `module = "ckanext.odkn.migration.*"` con `disallow_untyped_defs = false`.

#### 5.2 `deploy/ckan/ckan.ini.template`, `deploy/ckan/docker-entrypoint.sh`, `deploy/docker-compose.yml` y `deploy/nginx/nginx.conf` (Modify)
*   **Type / Scope:** Stack Docker Compose opt-in ejecutable con `--profile ingest`.
*   **Proposed Changes:**
    *   En `ckan.ini.template`: parametrizar `ckan.plugins = image_view text_view datastore xloader dcat dcat_json_interface scheming_datasets odkn ${ODKN_EXTRA_PLUGINS}` y declarar valores por defecto seguros para `ckanext.odkn.ingest.*` (evitando cadenas vacías al sustituir variables con `envsubst`).
    *   En `docker-entrypoint.sh`: ejecutar `ckan db upgrade -p odkn_ingest` cuando `odkn_ingest` figure en `ckan.plugins`; añadir rama `ODKN_ROLE=ingest` ejecutando `ckan db upgrade -p odkn_ingest` idempotente, luego `ckan odkn doctor --role ingest` y finalmente `exec ckan odkn ingest worker`.
    *   En `docker-compose.yml`: añadir servicio `odkn-ingest-worker` bajo `profiles: ["ingest"]` (**sin** `odkn_private_keys` y **sin** montaje de `ckan_storage` / `SliceStore`, fijando `ODKN_SIGNING_KEY_PATH=""`, `CKAN_STORAGE_PATH=/tmp/ckan-ingest-storage` efímero local y `ODKN_EXTRA_PLUGINS=odkn_ingest` en el perfil `ingest`), y documentar el disparo de `ckan odkn ingest tick [--loop-seconds 60]`.
    *   En `nginx.conf`: añadir `location ^~ /ckan-admin/odkn-ingest` con `Cache-Control: private, no-store`.

#### 5.3 `.github/workflows/ci.yml`, `README.md`, `deploy/README.md` y `tests/conformance/test_odkn_ingest_e2e.py` (Modify / Create)
*   **Type / Scope:** CI, documentación y prueba E2E de conformidad.
*   **Proposed Changes:**
    *   En `.github/workflows/ci.yml`: incluir `ckanext.odkn.ingest.domain` y `ckanext.odkn.ingest.adapters` en `--cov-fail-under=85`, y verificar cero imports de `ckan` en `ckanext/odkn/mirror/` y `ckanext/odkn/ingest/domain/`.
    *   En `README.md` y `deploy/README.md`: documentar activación opt-in (`ODKN_EXTRA_PLUGINS=odkn_ingest`), configuración de `datos-bo`, ciclo `tracked`/`forked` y procedimiento de rollback.
    *   En `tests/conformance/test_odkn_ingest_e2e.py` (Create): ejecutar `ckan db upgrade -p odkn_ingest`, `ckan odkn doctor --role ingest`, `ckan odkn ingest tick`, validar los 6 CUJs contra un fixture HTTP de `datos-bo` (incluyendo `odkn validate --verify --require-signed --check-crosswalk` sobre un paquete `forked` publicado, ausencia de `tracked` en `/odkn/static/current/`, `odkn_purge < 5 s` concurrente y `purge-catalog` preservando forks).
*   **Checkpoint Fase 5:** ejecutar la batería completa del `Verification Plan`.

### Verification Plan

*   **Static Analysis & Linting:**
    *   `test ! -e ckanext/__init__.py` (invariante de paquete namespace implícito PEP 420 requerido por CKAN)
    *   `ruff check ckanext tests`
    *   `mypy ckanext/odkn`
*   **Unit Tests & Coverage Gate (`>= 85%` branch coverage):**
    *   `pytest tests/unit --cov=ckanext.odkn.domain --cov=ckanext.odkn.storage --cov=ckanext.odkn.mirror --cov=ckanext.odkn.ingest.domain --cov=ckanext.odkn.ingest.adapters --cov-branch --cov-fail-under=85 -v`
    *   Verificar que `python -c "import ckanext.odkn.mirror.cli"` y `python -c "import ckanext.odkn.ingest.domain.rules"` funcionan sin `ckan` instalado.
*   **Integration Tests (CKAN 2.11 + `test.ini`):**
    *   `pytest --ckan-ini=test.ini tests/integration -v` (activando `odkn_ingest` y `ckanext.odkn.ingest.sync_inline_jobs = true` en `test_odkn_ingest_plugin.py` vía `@pytest.mark.ckan_config`)
*   **E2E / Conformance (Docker Compose `--profile ingest`):**
    *   `ODKN_EXTRA_PLUGINS=odkn_ingest docker compose -f deploy/docker-compose.yml --profile ingest up -d --build`
    *   `ODKN_E2E_PORTAL_URL=http://localhost:8080 ODKN_E2E_SYSADMIN_TOKEN=<token> pytest tests/conformance/test_odkn_bundle_e2e.py tests/conformance/test_odkn_ingest_e2e.py -v`
    *   Smoke test contra `https://www.andreschirinos.com/datos-bo`: `refresh-index`, `preview` (`limit=50`), `sync` y `fork` validando el bundle publicado del fork con `odkn validate`.

--------------------------------------------------------------------------------

*Drafted with EGM*
