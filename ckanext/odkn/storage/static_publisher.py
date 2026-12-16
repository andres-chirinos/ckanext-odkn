"""Atomic TLP:CLEAR static release publisher, fast purger, and reconciler."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from ckanext.odkn.domain.contract import (
    render_root_index_markdown,
    render_subdir_index_markdown,
)
from ckanext.odkn.sdk import TLPLevel, sign_root_bundle
from ckanext.odkn.storage.filestore import (
    GITATTRIBUTES_BYTES,
    SliceStore,
    atomic_symlink_swap,
    atomic_write_bytes,
)


def _link_or_copy_tree(src_dir: Path, dst_dir: Path) -> None:
    """Hardlink regular files from `src_dir` into `dst_dir` (falling back to copy across devices)."""
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        dirs.sort()
        rel_root = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in sorted(files):
            sfile = Path(root) / fname
            if not sfile.is_file() or sfile.is_symlink():
                continue
            dfile = target_root / fname
            if dfile.exists():
                dfile.unlink()
            try:
                os.link(sfile, dfile)
            except OSError:
                shutil.copy2(sfile, dfile)


def _currently_published_clear_ids(static_dir: Path) -> list[str]:
    current_ds_dir = static_dir / "current" / "datasets"
    if not current_ds_dir.is_dir():
        return []
    ids: list[str] = []
    for p in sorted(current_ds_dir.glob("*.md")):
        if p.name != "index.md":
            ids.append(p.stem)
    return ids


def publish_static_clear_release(
    *,
    static_dir: str | Path,
    slice_store: SliceStore,
    clear_dataset_ids: Sequence[str],
    key_path: str | Path,
    generation: int,
    title: str = "CKAN Open Data Knowledge Network Catalog",
    description: str = "Verified public TLP:CLEAR ODKN v0.3 bundle.",
    base_uri: str = "https://portal.odkn.local/odkn/",
    portal_prefix: str = "portal",
    license_id: str = "CC-BY-4.0",
    did: str = "",
    enforce_mode_0400: bool = True,
) -> Path:
    """Stage `releases/<gen>/`, sign index + snapshot + manifest, and atomically swap `current`."""
    static_root = Path(static_dir)
    releases_root = static_root / "releases"
    releases_root.mkdir(parents=True, exist_ok=True)

    stage_dir = Path(tempfile.mkdtemp(dir=releases_root, prefix=f".gen-{generation}.tmp."))
    try:
        atomic_write_bytes(stage_dir / ".gitattributes", GITATTRIBUTES_BYTES)
        dataset_links: list[tuple[str, str]] = []
        subdir_items: list[tuple[str, str]] = []

        for ds_id in sorted(set(clear_dataset_ids)):
            meta = slice_store.read_latest(ds_id)
            if meta is None or meta.effective_tlp != TLPLevel.CLEAR:
                continue
            rel_dir = slice_store.release_dir_for(ds_id, meta.generation)
            if not rel_dir.is_dir():
                continue
            _link_or_copy_tree(rel_dir, stage_dir)
            label = meta.dataset_name or ds_id
            dataset_links.append((ds_id, label))
            subdir_items.append((f"{ds_id}.md", label))

        if subdir_items:
            atomic_write_bytes(
                stage_dir / "datasets" / "index.md",
                render_subdir_index_markdown("Datasets", subdir_items),
            )

        idx_bytes = render_root_index_markdown(
            title=title,
            description=description,
            base_uri=base_uri,
            portal_prefix=portal_prefix,
            tlp_ceiling=TLPLevel.CLEAR,
            trust_policy="signed-required",
            license_id=license_id,
            did=did,
            dataset_links=dataset_links,
        )
        atomic_write_bytes(stage_dir / "index.md", idx_bytes)

        sign_root_bundle(
            stage_dir,
            key_path,
            generation=generation,
            include_snapshot=True,
            enforce_mode_0400=enforce_mode_0400,
        )

        # Also copy .odkn/manifest.json to .well-known/odkn.json inside static tree for ADR D15
        manifest_file = stage_dir / ".odkn" / "manifest.json"
        if manifest_file.is_file():
            atomic_write_bytes(
                stage_dir / ".well-known" / "odkn.json", manifest_file.read_bytes()
            )

        os.chmod(stage_dir, 0o755)
        for root_p, dirs, files in os.walk(stage_dir):
            for d_name in dirs:
                os.chmod(os.path.join(root_p, d_name), 0o755)
            for f_name in files:
                os.chmod(os.path.join(root_p, f_name), 0o644)

        final_dir = releases_root / str(generation)
        if final_dir.exists():
            shutil.rmtree(final_dir)
        os.replace(stage_dir, final_dir)
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    atomic_symlink_swap(static_root / "current", f"releases/{generation}")
    return final_dir


def purge_dataset_from_static(
    *,
    static_dir: str | Path,
    dataset_id: str,
    slice_store: SliceStore,
    key_path: str | Path,
    generation: int,
    title: str = "CKAN Open Data Knowledge Network Catalog",
    description: str = "Verified public TLP:CLEAR ODKN v0.3 bundle.",
    base_uri: str = "https://portal.odkn.local/odkn/",
    portal_prefix: str = "portal",
    license_id: str = "CC-BY-4.0",
    did: str = "",
    enforce_mode_0400: bool = True,
) -> bool:
    """Remove `dataset_id` from the static TLP:CLEAR mirror immediately if currently published."""
    static_root = Path(static_dir)
    published = _currently_published_clear_ids(static_root)
    if dataset_id not in published:
        return False
    remaining = [ds_id for ds_id in published if ds_id != dataset_id]
    publish_static_clear_release(
        static_dir=static_root,
        slice_store=slice_store,
        clear_dataset_ids=remaining,
        key_path=key_path,
        generation=generation,
        title=title,
        description=description,
        base_uri=base_uri,
        portal_prefix=portal_prefix,
        license_id=license_id,
        did=did,
        enforce_mode_0400=enforce_mode_0400,
    )
    return dataset_id in published


def reconcile_static_clear(
    *,
    static_dir: str | Path,
    slice_store: SliceStore,
    expected_clear_ids: Sequence[str],
    key_path: str | Path,
    generation_fn: object,
    title: str = "CKAN Open Data Knowledge Network Catalog",
    description: str = "Verified public TLP:CLEAR ODKN v0.3 bundle.",
    base_uri: str = "https://portal.odkn.local/odkn/",
    portal_prefix: str = "portal",
    license_id: str = "CC-BY-4.0",
    did: str = "",
    enforce_mode_0400: bool = True,
) -> dict[str, object]:
    """Reconcile static `current` directory against authoritative `expected_clear_ids`."""
    static_root = Path(static_dir)
    published_set = set(_currently_published_clear_ids(static_root))
    expected_set = {
        ds_id
        for ds_id in expected_clear_ids
        if (m := slice_store.read_latest(ds_id)) is not None and m.effective_tlp == TLPLevel.CLEAR
    }

    added = sorted(expected_set - published_set)
    removed = sorted(published_set - expected_set)
    needs_init = not (static_root / "current" / "index.md").is_file()

    if not added and not removed and not needs_init:
        return {"rebuilt": False, "added": [], "removed": []}

    next_gen_callable = getattr(generation_fn, "next_generation", generation_fn)
    gen = int(next_gen_callable())  # type: ignore[operator]
    publish_static_clear_release(
        static_dir=static_root,
        slice_store=slice_store,
        clear_dataset_ids=sorted(expected_set),
        key_path=key_path,
        generation=gen,
        title=title,
        description=description,
        base_uri=base_uri,
        portal_prefix=portal_prefix,
        license_id=license_id,
        did=did,
        enforce_mode_0400=enforce_mode_0400,
    )
    return {"rebuilt": True, "generation": gen, "added": added, "removed": removed}


def gc_static_releases(static_dir: str | Path, keep_generations: int = 3) -> int:
    """Prune old static `releases/<gen>` directories while always preserving `current`."""
    if keep_generations < 1:
        raise ValueError("keep_generations must be >= 1")
    static_root = Path(static_dir)
    releases_root = static_root / "releases"
    if not releases_root.is_dir():
        return 0
    current_link = static_root / "current"
    current_gen: int | None = None
    if current_link.is_symlink():
        target_name = Path(os.readlink(current_link)).name
        if target_name.isdigit():
            current_gen = int(target_name)

    gens = sorted(
        int(p.name) for p in releases_root.iterdir() if p.is_dir() and p.name.isdigit()
    )
    keep_set = set(gens[-keep_generations:])
    if current_gen is not None:
        keep_set.add(current_gen)

    pruned = 0
    for p in list(releases_root.iterdir()):
        if p.is_dir() and p.name.isdigit() and int(p.name) not in keep_set:
            shutil.rmtree(p, ignore_errors=True)
            pruned += 1
    return pruned
