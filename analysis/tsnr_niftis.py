"""Persist the average tSNR and coverage maps as NIfTI files.

The ``tsnr_maps`` notebook computes these maps in memory to draw montages. This
module computes the same ones (per subject, per dataset, grand average, coverage)
and writes them to ``output_data/tsnr_maps/`` so other projects (e.g. the
cneuromod.dash site) can render them without access to the Datalad superdataset.

Values are rounded to 0.1 (NIfTI has no float16; gzip compresses rounded floats well)
to keep git small:
  all_datasets_avgtsnr.nii.gz            grand average (each subject weighted equally)
  all_datasets_coverage_thr{N}.nii.gz    fraction of subjects with tSNR > N, N in COVERAGE_THRESHOLDS
  {dataset}_avgtsnr.nii.gz               dataset average
  {dataset}_coverage_thr{N}.nii.gz       dataset coverage at threshold N
  sub-XX_avgtsnr.nii.gz                  one subject, averaged across datasets
"""

from pathlib import Path

import nibabel as nib
import numpy as np
from nilearn.image import resample_to_img

SPACE = "MNI152NLin2009cAsym"
SUBJECT_AVG_GLOB = f"sub-*/sub-*_space-{SPACE}_stat-avgtsnr_statmap.nii.gz"
RUN_TSNR_GLOBS = (
    f"sub-*/ses-*/func/sub-*_ses-*_task-*_space-{SPACE}_stat-tsnr_statmap.nii.gz",
    f"sub-*/func/sub-*_task-*_space-{SPACE}_stat-tsnr_statmap.nii.gz",
)
# Same thresholds as the paper's coverage montage (notebooks/tsnr_maps.ipynb): 30 is the
# stricter "good signal" cut, 10 flags near-total dropout.
COVERAGE_THRESHOLDS = (30, 10)


def _present(tsnr_dir, patterns):
    patterns = (patterns,) if isinstance(patterns, str) else patterns
    return sorted(p for g in patterns for p in tsnr_dir.glob(g) if p.is_file())


def _aligned(source, reference):
    image = source if isinstance(source, nib.spatialimages.SpatialImage) else nib.load(str(source))
    if image.shape != reference.shape or not np.allclose(image.affine, reference.affine):
        image = resample_to_img(image, reference, copy_header=True)
    return np.asarray(image.dataobj, dtype=np.float32)


def _load(source):
    return source if isinstance(source, nib.spatialimages.SpatialImage) else nib.load(str(source))


def average_image(sources):
    """Voxelwise nan-aware mean (running sum/count, so hundreds of maps stay light)."""
    reference = _load(sources[0])
    total = np.zeros(reference.shape, dtype=np.float64)
    count = np.zeros(reference.shape, dtype=np.int32)
    for source in sources:
        data = _aligned(source, reference)
        valid = ~np.isnan(data)
        total += np.where(valid, data, 0.0)
        count += valid
    mean = np.where(count > 0, total / np.maximum(count, 1), np.nan).astype(np.float32)
    return nib.Nifti1Image(mean, reference.affine, reference.header)


def coverage_image(sources, threshold, brain_mask_path):
    """Fraction of sources with tSNR > threshold, zeroed outside the MNI brain mask."""
    reference = _load(sources[0])
    stack = [(_aligned(s, reference) > threshold).astype(np.float32) for s in sources]
    mean = np.mean(np.stack(stack, axis=-1), axis=-1)
    mask = resample_to_img(
        nib.load(str(brain_mask_path)), reference, interpolation="nearest", copy_header=True
    )
    return nib.Nifti1Image(
        np.where(np.asarray(mask.dataobj) > 0, mean, 0.0).astype(np.float32),
        reference.affine,
        reference.header,
    )


def subject_sources(cneuromod_dir, dataset):
    """{subject: path-or-image} for one dataset: upstream avgtsnr, else mean of run maps."""
    tsnr_dir = Path(cneuromod_dir) / dataset / "tsnr"
    avg = _present(tsnr_dir, SUBJECT_AVG_GLOB)
    if avg:
        return {p.name.split("_", 1)[0]: p for p in avg}
    by_subject = {}
    for p in _present(tsnr_dir, RUN_TSNR_GLOBS):
        by_subject.setdefault(p.name.split("_", 1)[0], []).append(p)
    return {sub: average_image(paths) for sub, paths in by_subject.items()}


def _save(image, path):
    data = np.nan_to_num(np.asarray(image.dataobj, dtype=np.float32), nan=0.0)
    data = np.round(data, 1).astype(np.float32)
    nib.Nifti1Image(data, image.affine).to_filename(str(path))


def write_tsnr_niftis(cneuromod_dir, output_dir, brain_mask_path, datasets=None):
    """Write all maps to ``output_dir/tsnr_maps``; returns the list of written paths."""
    cneuromod_dir = Path(cneuromod_dir)
    out = Path(output_dir) / "tsnr_maps"
    out.mkdir(parents=True, exist_ok=True)
    if datasets is None:
        datasets = [
            d.parent.name
            for d in sorted(cneuromod_dir.glob("*/tsnr"))
            if _present(d, SUBJECT_AVG_GLOB) or _present(d, RUN_TSNR_GLOBS)
        ]
    per_dataset = {d: subject_sources(cneuromod_dir, d) for d in datasets}
    per_dataset = {d: s for d, s in per_dataset.items() if s}
    written = []

    def emit(image, name):
        path = out / f"{name}.nii.gz"
        _save(image, path)
        written.append(path)
        print(f"💾 {path} ({path.stat().st_size / 1e6:.2f} MB)")

    pooled = [src for sources in per_dataset.values() for src in sources.values()]
    for dataset, sources in per_dataset.items():
        emit(average_image(list(sources.values())), f"{dataset}_avgtsnr")
        for thr in COVERAGE_THRESHOLDS:
            emit(coverage_image(list(sources.values()), thr, brain_mask_path),
                 f"{dataset}_coverage_thr{thr}")
    if pooled:
        emit(average_image(pooled), "all_datasets_avgtsnr")
        for thr in COVERAGE_THRESHOLDS:
            emit(coverage_image(pooled, thr, brain_mask_path), f"all_datasets_coverage_thr{thr}")
    # One map per subject, pooled across the datasets that subject took part in.
    by_subject = {}
    for sources in per_dataset.values():
        for sub, src in sources.items():
            by_subject.setdefault(sub, []).append(src)
    for sub, srcs in sorted(by_subject.items()):
        emit(average_image(srcs), f"{sub}_avgtsnr")
    return written
