"""Content-addressed BundleFS dataset slice store, root templates, and FileStore reader."""

from __future__ import annotations

import errno
import gzip
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO, Any, cast

from ckanext.odkn.domain.contract import render_root_index_markdown
from ckanext.odkn.domain.models import DatasetSliceMetadata, DriftDiagnostic
from ckanext.odkn.sdk import (
    TLPLevel,
    sha256_bytes,
    sign_dataset_slice,
    sign_root_bundle,
)

GITATTRIBUTES_BYTES = (
    b"*.md text eol=lf\n*.yaml text eol=lf\n*.yml text eol=lf\n*.json text eol=lf\n*.jsonld text eol=lf\n"
)

_TEMPLATE_SLUGS: dict[TLPLevel, str] = {
    TLPLevel.CLEAR: "clear",
    TLPLevel.GREEN: "green",
    TLPLevel.AMBER: "amber",
    TLPLevel.AMBER_STRICT: "amber_strict",
}


def atomic_write_bytes(target: Path, data: bytes, *, fsync: bool = False) -> None:
    """Atomically write bytes via temp file + os.replace in target's parent dir."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.tmp.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if fsync or os.environ.get("ODKN_FSYNC") == "1":
                os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_symlink_swap(link_path: Path, target_rel: str) -> None:
    """Atomically swap `link_path` symlink to point to `target_rel`."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.symlink.{os.getpid()}.tmp"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(target_rel, tmp_link)
    os.replace(tmp_link, link_path)


def build_deterministic_tar_gz(source_dir: Path) -> bytes:
    """Create a deterministic .tar.gz archive (mtime=0, uid/gid=0, sorted relative paths)."""
    buf = io.BytesIO()
    files: list[Path] = []
    for root, dirs, filenames in os.walk(source_dir, followlinks=False):
        dirs.sort()
        for fname in sorted(filenames):
            fpath = Path(root) / fname
            if fpath.is_file() and not fpath.is_symlink():
                files.append(fpath)
    files.sort(key=lambda p: p.relative_to(source_dir).as_posix())

    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(mode="w", fileobj=cast(IO[bytes], gz), format=tarfile.PAX_FORMAT) as tf:
            for fpath in files:
                rel = fpath.relative_to(source_dir).as_posix()
                raw = fpath.read_bytes()
                info = tarfile.TarInfo(name=rel)
                info.size = len(raw)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def extract_safe_tar_gz(
    archive_bytes: bytes,
    dest_dir: Path,
    *,
    max_files: int = 500,
    max_total_bytes: int = 52_428_800,
) -> list[str]:
    """Safely extract regular files from a .tar.gz into `dest_dir` blocking path traversal."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    total_bytes = 0

    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        if len(members) > max_files:
            raise ValueError(f"Slice archive exceeds max_files={max_files}")
        for member in members:
            if not member.isfile():
                if member.isdir():
                    continue
                raise ValueError(f"Refusing non-regular tar member: {member.name!r}")
            rel = member.name.lstrip("/")
            if not rel or ".." in Path(rel).parts:
                raise ValueError(f"Unsafe tar path: {member.name!r}")
            total_bytes += member.size
            if total_bytes > max_total_bytes:
                raise ValueError(f"Slice archive exceeds max_total_bytes={max_total_bytes}")
            out_path = (dest_root / rel).resolve()
            if not str(out_path).startswith(str(dest_root) + os.sep):
                raise ValueError(f"Tar path escapes destination root: {member.name!r}")
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            atomic_write_bytes(out_path, fobj.read())
            extracted.append(rel)
    return extracted


DEFAULT_MANAGED_URL_TYPES: tuple[str, ...] = ("upload", "s3", "cloudstorage")


def is_managed_upload_resource(
    resource_dict: Mapping[str, Any],
    managed_url_types: tuple[str, ...] = DEFAULT_MANAGED_URL_TYPES,
) -> bool:
    """Return True when a CKAN resource is stored in a portal-managed uploader (FileStore, S3, CloudStorage)."""
    url_type = str(resource_dict.get("url_type") or "").strip().lower()
    if url_type and url_type in managed_url_types:
        return True
    storage_mode = str(resource_dict.get("odkn_storage_mode") or "").strip().lower()
    return storage_mode == "local_copy"


def _read_stream_bounded(stream: Any, *, max_bytes: int, label: str) -> bytes:
    """Read a binary stream in 64 KiB chunks enforcing `max_bytes` without unbounded buffering."""
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = stream.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Uploader resource {label} exceeds max_bytes={max_bytes}")
            chunks.append(chunk)
    finally:
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
    return b"".join(chunks)


def _read_local_path_nofollow(path: Path, *, max_bytes: int) -> bytes | None:
    """Read a regular local FileStore file with O_NOFOLLOW enforcing `max_bytes`."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOENT):
            if exc.errno == errno.ELOOP:
                raise PermissionError(f"Refusing symlinked FileStore upload: {path}") from exc
            return None
        raise

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"FileStore upload {path} is not a regular file")
        if st.st_size > max_bytes:
            raise ValueError(
                f"FileStore upload {path} ({st.st_size} bytes) exceeds max_bytes={max_bytes}"
            )
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            raise ValueError(f"FileStore upload {path} exceeds max_bytes={max_bytes}")
        return raw
    finally:
        os.close(fd)


def _read_from_remote_uploader(
    uploader: Any,
    resource_dict: Mapping[str, Any],
    *,
    max_bytes: int,
    timeout_s: float = 15.0,
) -> bytes | None:
    """Read bytes from a trusted remote CKAN `IUploader` (e.g. s3filestore, cloudstorage) bounded by `max_bytes`."""
    res_id = str(resource_dict.get("id") or "").strip()
    filename = str(resource_dict.get("url") or "").rsplit("/", 1)[-1].strip()

    # 1. Direct stream/object accessors (boto3 S3 Object / custom IUploader)
    for attr in ("get_s3_object", "get_object", "open", "get_stream"):
        fn = getattr(uploader, attr, None)
        if not callable(fn):
            continue
        try:
            obj = fn(res_id) if attr in ("open", "get_stream") else fn()
        except TypeError:
            try:
                obj = fn()
            except Exception:
                continue
        except Exception:
            continue
        if obj is None:
            continue
        if isinstance(obj, (bytes, bytearray)):
            raw = bytes(obj)
            if len(raw) > max_bytes:
                raise ValueError(f"Uploader resource {res_id} exceeds max_bytes={max_bytes}")
            return raw
        if isinstance(obj, Mapping) and "Body" in obj and hasattr(obj["Body"], "read"):
            return _read_stream_bounded(obj["Body"], max_bytes=max_bytes, label=res_id)
        if hasattr(obj, "read"):
            return _read_stream_bounded(obj, max_bytes=max_bytes, label=res_id)

    # 2. Signed / backend URL exposed exclusively by the configured CKAN IUploader
    #    (e.g. ckanext-cloudstorage `get_url_from_filename`, ckanext-s3filestore `get_url`)
    remote_url: str | None = None
    get_url_fn = getattr(uploader, "get_url_from_filename", None)
    if callable(get_url_fn) and res_id and filename:
        try:
            cand = get_url_fn(res_id, filename)
            if isinstance(cand, str) and cand.startswith(("https://", "http://")):
                remote_url = cand
        except Exception:
            remote_url = None
    if not remote_url:
        get_url = getattr(uploader, "get_url", None)
        if callable(get_url) and res_id:
            try:
                cand = get_url(res_id)
                if isinstance(cand, str) and cand.startswith(("https://", "http://")):
                    remote_url = cand
            except Exception:
                remote_url = None

    if not remote_url:
        return None

    import requests

    try:
        with requests.get(
            remote_url,
            stream=True,
            timeout=(min(5.0, timeout_s), timeout_s),
            allow_redirects=False,
        ) as resp:
            if resp.status_code != 200:
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"Remote uploader resource {res_id} exceeds max_bytes={max_bytes}"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
    except ValueError:
        raise
    except Exception:
        return None


def read_uploaded_resource_bytes(
    resource_dict: Mapping[str, Any],
    *,
    max_bytes: int = 4_194_304,
    uploader_path_resolver: Callable[[Mapping[str, Any]], str | Path | None] | None = None,
    uploader_bytes_reader: Callable[[Mapping[str, Any], int], bytes | None] | None = None,
    managed_url_types: tuple[str, ...] = DEFAULT_MANAGED_URL_TYPES,
    allow_remote_uploader_fetch: bool = True,
) -> bytes | None:
    """Read portal-managed resource bytes from local FileStore (O_NOFOLLOW) or remote CKAN `IUploader` (S3/CloudStorage)."""
    if not is_managed_upload_resource(resource_dict, managed_url_types):
        return None

    if uploader_bytes_reader is not None:
        raw_override = uploader_bytes_reader(resource_dict, max_bytes)
        if raw_override is not None and len(raw_override) > max_bytes:
            raise ValueError(
                f"Uploader resource ({len(raw_override)} bytes) exceeds max_bytes={max_bytes}"
            )
        return raw_override

    resolved_path: str | Path | None = None
    uploader_obj: Any = None
    if uploader_path_resolver is not None:
        resolved_path = uploader_path_resolver(resource_dict)
    else:
        try:
            from ckan.lib import uploader as ckan_uploader

            uploader_obj = ckan_uploader.get_resource_uploader(dict(resource_dict))
            res_id = str(resource_dict.get("id") or "")
            if res_id and hasattr(uploader_obj, "get_path"):
                try:
                    resolved_path = uploader_obj.get_path(res_id)
                except Exception:
                    resolved_path = None
        except Exception:
            resolved_path = resource_dict.get("_local_upload_path")

    if resolved_path:
        local_bytes = _read_local_path_nofollow(Path(resolved_path), max_bytes=max_bytes)
        if local_bytes is not None:
            return local_bytes

    if uploader_obj is not None and allow_remote_uploader_fetch:
        return _read_from_remote_uploader(uploader_obj, resource_dict, max_bytes=max_bytes)

    return None


class SliceStore:
    """Manages immutable dataset slices (`slice.tar.gz`), `latest.json`, and root templates."""

    def __init__(self, storage_dir: str | Path) -> None:
        self.root = Path(storage_dir)
        self.datasets_dir = self.root / "datasets"
        self.templates_dir = self.root / "templates"
        self.datasets_dir.mkdir(parents=True, exist_ok=True)
        self.templates_dir.mkdir(parents=True, exist_ok=True)

    def write_root_templates(
        self,
        *,
        key_path: str | Path,
        generation: int,
        title: str,
        description: str,
        base_uri: str,
        portal_prefix: str = "portal",
        license_id: str = "CC-BY-4.0",
        did: str = "",
        enforce_mode_0400: bool = True,
    ) -> dict[TLPLevel, Path]:
        """Materialize and sign the 4 tier-ceiling root bundle template tarballs."""
        out_paths: dict[TLPLevel, Path] = {}
        for tlp, slug in _TEMPLATE_SLUGS.items():
            stage_dir = Path(
                tempfile.mkdtemp(dir=self.templates_dir, prefix=f".{slug}.stage.")
            )
            try:
                atomic_write_bytes(stage_dir / ".gitattributes", GITATTRIBUTES_BYTES)
                idx_bytes = render_root_index_markdown(
                    title=title,
                    description=description,
                    base_uri=base_uri,
                    portal_prefix=portal_prefix,
                    tlp_ceiling=tlp,
                    trust_policy="gradual",
                    license_id=license_id,
                    did=did,
                    dataset_links=(),
                )
                atomic_write_bytes(stage_dir / "index.md", idx_bytes)
                sign_root_bundle(
                    stage_dir,
                    key_path,
                    generation=generation,
                    include_snapshot=False,
                    enforce_mode_0400=enforce_mode_0400,
                )
                tar_bytes = build_deterministic_tar_gz(stage_dir)
                tar_target = self.templates_dir / f"{slug}.tar.gz"
                atomic_write_bytes(tar_target, tar_bytes)
                out_paths[tlp] = tar_target
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)
        return out_paths

    def read_template_tarball(self, ceiling: TLPLevel) -> bytes | None:
        slug = _TEMPLATE_SLUGS.get(ceiling)
        if not slug:
            return None
        tar_path = self.templates_dir / f"{slug}.tar.gz"
        return tar_path.read_bytes() if tar_path.is_file() else None

    def publish_dataset_slice(
        self,
        *,
        dataset_id: str,
        dataset_name: str,
        generation: int,
        effective_tlp: TLPLevel,
        metadata_modified: str,
        has_odcs: bool,
        concept_markdown: bytes,
        local_assets: Mapping[str, bytes],
        policy_doc: Mapping[str, Any] | None,
        access_doc: Mapping[str, Any] | None,
        origin_doc: Mapping[str, Any] | None,
        drift_diagnostics: tuple[DriftDiagnostic, ...],
        key_path: str | Path,
        base_uri: str,
        portal_prefix: str = "portal",
        enforce_mode_0400: bool = True,
    ) -> DatasetSliceMetadata:
        """Write, sign, and archive a single dataset's immutable BundleFS slice."""
        ds_root = self.datasets_dir / dataset_id
        releases_dir = ds_root / "releases"
        slices_dir = ds_root / "slices"
        releases_dir.mkdir(parents=True, exist_ok=True)
        slices_dir.mkdir(parents=True, exist_ok=True)

        concept_id = f"datasets/{dataset_id}"
        stage_dir = Path(tempfile.mkdtemp(dir=releases_dir, prefix=f".gen-{generation}.tmp."))
        try:
            # Write temporary root index.md so sign_concept_ed25519 can resolve CURIEs/root if needed
            temp_idx = render_root_index_markdown(
                title="Slice Signing Root",
                description="Temporary root manifest for dataset slice signing.",
                base_uri=base_uri,
                portal_prefix=portal_prefix,
                tlp_ceiling=effective_tlp,
                trust_policy="gradual",
            )
            atomic_write_bytes(stage_dir / ".gitattributes", GITATTRIBUTES_BYTES)
            atomic_write_bytes(stage_dir / "index.md", temp_idx)
            atomic_write_bytes(stage_dir / "datasets" / f"{dataset_id}.md", concept_markdown)

            for rel_path, content in sorted(local_assets.items()):
                clean_rel = rel_path.lstrip("/")
                if ".." in Path(clean_rel).parts:
                    raise ValueError(f"Unsafe local asset path: {rel_path!r}")
                atomic_write_bytes(stage_dir / clean_rel, content)

            if policy_doc is not None:
                p_bytes = (json.dumps(policy_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
                atomic_write_bytes(
                    stage_dir / ".odkn" / "policy" / f"{concept_id}.policy.json", p_bytes
                )
            if access_doc is not None:
                a_bytes = (json.dumps(access_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
                atomic_write_bytes(
                    stage_dir / ".odkn" / "access" / f"{concept_id}.access.json", a_bytes
                )
            if origin_doc is not None:
                o_bytes = (json.dumps(origin_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
                atomic_write_bytes(
                    stage_dir / ".odkn" / "origins" / f"{concept_id}.origin.json", o_bytes
                )

            sign_dataset_slice(
                stage_dir,
                concept_id,
                key_path,
                generation=generation,
                enforce_mode_0400=enforce_mode_0400,
            )

            # Remove temporary root files so the slice contains strictly dataset-owned files
            for root_temp in (stage_dir / "index.md", stage_dir / ".gitattributes"):
                if root_temp.exists():
                    root_temp.unlink()

            final_rel_dir = releases_dir / str(generation)
            if final_rel_dir.exists():
                shutil.rmtree(final_rel_dir)
            os.replace(stage_dir, final_rel_dir)
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        tar_bytes = build_deterministic_tar_gz(final_rel_dir)
        slice_sha = sha256_bytes(tar_bytes)
        slice_tar_path = slices_dir / f"{slice_sha}.tar.gz"
        if not slice_tar_path.exists():
            atomic_write_bytes(slice_tar_path, tar_bytes)

        meta = DatasetSliceMetadata(
            dataset_id=dataset_id,
            dataset_name=dataset_name,
            generation=generation,
            effective_tlp=effective_tlp,
            slice_sha256=slice_sha,
            metadata_modified=metadata_modified,
            has_odcs=has_odcs,
            drift_diagnostics=drift_diagnostics,
        )
        atomic_write_bytes(
            ds_root / "latest.json",
            (json.dumps(meta.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        return meta

    def read_latest(self, dataset_id: str) -> DatasetSliceMetadata | None:
        latest_path = self.datasets_dir / dataset_id / "latest.json"
        if not latest_path.is_file():
            return None
        raw = json.loads(latest_path.read_text(encoding="utf-8"))
        diags = tuple(
            DriftDiagnostic(
                code=str(d.get("code") or ""),
                resource_id=str(d.get("resource_id") or ""),
                field_name=d.get("field_name"),
                winning_source=str(d.get("winning_source") or ""),
                conflicting_source=str(d.get("conflicting_source") or ""),
                message=str(d.get("message") or ""),
            )
            for d in raw.get("drift_diagnostics", [])
        )
        return DatasetSliceMetadata(
            dataset_id=str(raw["dataset_id"]),
            dataset_name=str(raw.get("dataset_name") or raw["dataset_id"]),
            generation=int(raw["generation"]),
            effective_tlp=TLPLevel(str(raw["effective_tlp"])),
            slice_sha256=str(raw["slice_sha256"]),
            metadata_modified=str(raw["metadata_modified"]),
            has_odcs=bool(raw.get("has_odcs", False)),
            drift_diagnostics=diags,
        )

    def read_concept_bytes(self, dataset_id: str) -> bytes | None:
        meta = self.read_latest(dataset_id)
        if meta is None:
            return None
        concept_file = (
            self.datasets_dir
            / dataset_id
            / "releases"
            / str(meta.generation)
            / "datasets"
            / f"{dataset_id}.md"
        )
        return concept_file.read_bytes() if concept_file.is_file() else None

    def read_slice_tarball(self, dataset_id: str) -> tuple[bytes, str] | None:
        meta = self.read_latest(dataset_id)
        if meta is None:
            return None
        tar_path = self.datasets_dir / dataset_id / "slices" / f"{meta.slice_sha256}.tar.gz"
        if not tar_path.is_file():
            return None
        return tar_path.read_bytes(), meta.slice_sha256

    def release_dir_for(self, dataset_id: str, generation: int) -> Path:
        return self.datasets_dir / dataset_id / "releases" / str(generation)

    def remove_dataset(self, dataset_id: str) -> bool:
        ds_root = self.datasets_dir / dataset_id
        if not ds_root.exists():
            return False
        shutil.rmtree(ds_root, ignore_errors=True)
        return True

    def list_latest_Clear_ids(self) -> list[str]:
        """Return sorted dataset IDs currently recorded as TLP:CLEAR in SliceStore."""
        out: list[str] = []
        for entry in sorted(self.datasets_dir.iterdir()):
            if not entry.is_dir():
                continue
            meta = self.read_latest(entry.name)
            if meta is not None and meta.effective_tlp == TLPLevel.CLEAR:
                out.append(entry.name)
        return out

    def gc_storage(self, keep_generations: int = 3) -> dict[str, int]:
        """Prune old dataset release directories and unreferenced slice tarballs."""
        if keep_generations < 1:
            raise ValueError("keep_generations must be >= 1")
        pruned_releases = 0
        pruned_slices = 0

        for ds_root in sorted(self.datasets_dir.iterdir()):
            if not ds_root.is_dir():
                continue
            meta = self.read_latest(ds_root.name)
            releases_dir = ds_root / "releases"
            kept_gens: set[int] = set()
            if releases_dir.is_dir():
                gens = sorted(
                    int(p.name)
                    for p in releases_dir.iterdir()
                    if p.is_dir() and p.name.isdigit()
                )
                keep_set = set(gens[-keep_generations:])
                if meta is not None:
                    keep_set.add(meta.generation)
                kept_gens = keep_set
                for p in list(releases_dir.iterdir()):
                    if p.is_dir() and p.name.isdigit() and int(p.name) not in keep_set:
                        shutil.rmtree(p, ignore_errors=True)
                        pruned_releases += 1

            slices_dir = ds_root / "slices"
            if slices_dir.is_dir():
                referenced_shas: set[str] = set()
                if meta is not None:
                    referenced_shas.add(meta.slice_sha256)
                for g in kept_gens:
                    rdir = releases_dir / str(g)
                    if rdir.is_dir():
                        referenced_shas.add(sha256_bytes(build_deterministic_tar_gz(rdir)))
                for tar_file in list(slices_dir.glob("*.tar.gz")):
                    sha_prefix = tar_file.name.removesuffix(".tar.gz")
                    if sha_prefix not in referenced_shas:
                        tar_file.unlink(missing_ok=True)
                        pruned_slices += 1

        return {"pruned_releases": pruned_releases, "pruned_slices": pruned_slices}
