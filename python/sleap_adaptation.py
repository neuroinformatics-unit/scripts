#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = [
#     "sleap-nn[torch]>=0.3",
#     "sleap-io>=0.6",
#     "omegaconf",
#     "numpy",
#     "matplotlib",
# ]
# ///
r"""Per-video adaptation of a top-down SLEAP model (SuperAnimal-style).

A model that tracks identities well on most videos can still swap them on a
video whose appearance differs (lighting, bleached fur, ...). This script
adapts the model to one video using its own confident predictions as labels,
following the self-training approach of SuperAnimal [1]_.

Mehul Rastogi came up with this per-session adaptation of SLEAP models to
fix identity swaps in social sessions for Erlich et al. [2]_, from which the
default frame-selection settings are taken.

The pipeline is:

1. Load an initial predictions ``.slp`` file for the video.
2. Keep frames in which every keypoint of at least one animal (or of all
   animals, see ``--require``) scores above a confidence threshold. If no
   frame passes, retry with ``--fallback-threshold``.
3. Randomly sample up to ``--max-frames`` of those frames and convert their
   predicted instances into user-labelled instances.
4. Fine-tune every layer of each pretrained model (e.g. centroid and
   centered-instance / top-down ID) on these labels, starting from its
   trained weights.
5. Re-run inference on the video with the adapted models.

Each ``--model`` is a trained model directory, either from sleap-nn
(``training_config.yaml`` + ``best.ckpt``) or from legacy TensorFlow SLEAP
(``training_config.json`` + ``best_model.h5``).

Outputs written to ``--output-dir``:

``label_sets/<stem>.filtered.slp``
    The sampled frames, as user labels referencing the video.
``label_sets/<stem>.{train,val}.pkg.slp``
    Train/validation split with embedded images.
``models/<model><suffix>.yaml`` and ``models/<model><suffix>/``
    Adaptation config and fine-tuned model, one per ``--model``.
``<stem>.adapted.slp``
    Predictions of the adapted models.
``<stem>.preview.png``
    Keypoints on one training frame (only with ``--preview``).

Notes
-----
Confidence scores are not calibrated across models. Legacy SLEAP models in
particular may never reach the 0.90 / 0.85 thresholds used in [2]_. If no
frame passes, inspect the score distribution and lower ``--threshold``.

sleap-nn loads legacy ``.h5`` weights only for UNet backbones. Its loader
also drops the hidden layers of class-vector (identity) heads; this script
patches that, see `_patch_legacy_head_filter`.

``--max-epochs`` counts epochs of ``min_train_steps_per_epoch`` steps (200 in
SLEAP defaults), so a few epochs are usually enough for ~15 frames.

The script can also be run with the interpreter of an existing SLEAP
install, e.g. one installed with ``uv tool install sleap``::

    ~/.local/share/uv/tools/sleap/bin/python sleap_adaptation.py ...

References
----------
.. [1] Ye, S. et al. "SuperAnimal pretrained pose estimation models for
   behavioral analysis." Nature Communications 15, 5165 (2024).
   https://doi.org/10.1038/s41467-024-48792-2
.. [2] Erlich, J. C., Rastogi, M., Yin, Q., Orsolic, I., Cruz, B. F.,
   Almeida, A. & Duan, C. A. "Mice dynamically adapt to opponents in
   competitive multi-player games." bioRxiv 2025.02.14.638359 (2025).
   https://www.biorxiv.org/content/10.1101/2025.02.14.638359v2

Examples
--------
Adapt a legacy top-down ID model to one video::

    uv run sleap_adaptation.py \
        --predictions video.slp.250811_154148.predictions.slp \
        --video video.mp4 \
        --model models/250806_174722.centroid \
        --model models/250807_162146.multi_class_topdown \
        --output-dir adapted/ --threshold 0.7 --max-epochs 5
"""

from __future__ import annotations

import argparse
import logging
import os
import random
from pathlib import Path
from typing import Literal

import numpy as np
import sleap_io as sio
from omegaconf import DictConfig, OmegaConf

# Must be set before sleap-nn (and thus wandb) is imported; sleap-nn is only
# imported inside functions.
os.environ.setdefault("WANDB_MODE", "disabled")

logger = logging.getLogger("sleap_adaptation")

Requirement = Literal["any", "all"]


# --------------------------------------------------------------------------- #
# Frame selection
# --------------------------------------------------------------------------- #
def _instance_is_confident(instance: sio.PredictedInstance, threshold: float) -> bool:
    """Check whether every keypoint of an instance is confidently predicted.

    Parameters
    ----------
    instance : sio.PredictedInstance
        Predicted instance with per-keypoint scores.
    threshold : float
        Minimum score, exclusive.

    Returns
    -------
    bool
        True if all keypoint scores exceed `threshold`. Missing keypoints
        (NaN scores) count as not confident.
    """
    scores = instance.numpy(scores=True)[:, 2]
    return bool(np.all(scores > threshold))


def select_confident_frames(
    labels: sio.Labels, threshold: float, require: Requirement = "any"
) -> list[sio.LabeledFrame]:
    """Select frames whose predicted instances are confidently tracked.

    Parameters
    ----------
    labels : sio.Labels
        Predicted labels.
    threshold : float
        Minimum per-keypoint confidence score, exclusive.
    require : {"any", "all"}, default "any"
        Keep frames in which at least one (``"any"``) or every (``"all"``)
        predicted instance has all keypoints above `threshold`.

    Returns
    -------
    list of sio.LabeledFrame
        Frames meeting the criterion, in their original order.
    """
    reduce = {"any": any, "all": all}[require]
    return [
        lf
        for lf in labels.labeled_frames
        if lf.predicted_instances
        and reduce(_instance_is_confident(i, threshold) for i in lf.predicted_instances)
    ]


def predictions_to_training_frame(lf: sio.LabeledFrame) -> sio.LabeledFrame:
    """Convert a frame of predicted instances into user-labelled instances.

    Parameters
    ----------
    lf : sio.LabeledFrame
        Frame containing predicted instances.

    Returns
    -------
    sio.LabeledFrame
        New frame for the same video and frame index, holding one user
        instance per predicted instance, with the same points, skeleton
        and track. Any user instances in `lf` are not copied.
    """
    instances = [
        sio.Instance.from_numpy(
            points_data=inst.numpy(),
            skeleton=inst.skeleton,
            track=inst.track,
            from_predicted=inst,
        )
        for inst in lf.predicted_instances
    ]
    return sio.LabeledFrame(video=lf.video, frame_idx=lf.frame_idx, instances=instances)


def build_training_labels(
    labels: sio.Labels,
    threshold: float,
    fallback_threshold: float | None,
    max_frames: int,
    require: Requirement,
    seed: int,
) -> tuple[sio.Labels, float]:
    """Filter, sample and convert predictions into a training dataset.

    Parameters
    ----------
    labels : sio.Labels
        Predicted labels for the video.
    threshold : float
        Per-keypoint confidence threshold, see `select_confident_frames`.
    fallback_threshold : float or None
        Threshold to retry with if no frame passes `threshold`. None
        disables the retry.
    max_frames : int
        Maximum number of frames to keep. Frames are sampled at random
        if more pass the threshold.
    require : {"any", "all"}
        Whether any or all instances in a frame must be confident.
    seed : int
        Seed for frame sampling.

    Returns
    -------
    training : sio.Labels
        Selected frames as user labels, sorted by frame index. Videos,
        skeletons and tracks are shared with `labels`.
    used_threshold : float
        The threshold that produced `training`.

    Raises
    ------
    RuntimeError
        If no frame passes either threshold.
    """
    used = threshold
    frames = select_confident_frames(labels, used, require)
    if not frames and fallback_threshold is not None:
        logger.warning(
            "No frame passed threshold %.2f; retrying with %.2f",
            used,
            fallback_threshold,
        )
        used = fallback_threshold
        frames = select_confident_frames(labels, used, require)
    if not frames:
        raise RuntimeError(
            f"No frames passed confidence threshold {used}; try a lower --threshold"
        )

    logger.info("%d / %d frames passed threshold %.2f", len(frames), len(labels), used)
    if len(frames) > max_frames:
        frames = random.Random(seed).sample(frames, max_frames)
    frames = sorted(frames, key=lambda lf: lf.frame_idx)

    training = sio.Labels(
        videos=list(labels.videos),
        skeletons=list(labels.skeletons),
        tracks=list(labels.tracks),
        labeled_frames=[predictions_to_training_frame(lf) for lf in frames],
    )
    return training, used


def save_training_sets(
    training: sio.Labels, data_dir: Path, stem: str, val_fraction: float, seed: int
) -> tuple[Path, Path]:
    """Split training labels and save them as self-contained packages.

    Parameters
    ----------
    training : sio.Labels
        Labels to split. Their video must be open, so that frames can be
        embedded.
    data_dir : Path
        Directory to write the files to.
    stem : str
        Prefix for the file names.
    val_fraction : float
        Fraction of frames held out for validation.
    seed : int
        Seed for the split.

    Returns
    -------
    train_path, val_path : Path
        Paths of ``<stem>.train.pkg.slp`` and ``<stem>.val.pkg.slp``.

    Notes
    -----
    With a single frame, that frame is used for both training and
    validation, since sleap-nn requires a non-empty validation set.
    """
    if len(training) > 1:
        train, val = training.split(n=1 - val_fraction, seed=seed)
    else:
        train = val = training
    train_path = data_dir / f"{stem}.train.pkg.slp"
    val_path = data_dir / f"{stem}.val.pkg.slp"
    train.save(train_path, embed="user")
    val.save(val_path, embed="user")
    return train_path, val_path


def save_preview(labels: sio.Labels, path: Path, seed: int = 0) -> None:
    """Plot the keypoints of one random training frame over its image.

    Parameters
    ----------
    labels : sio.Labels
        Labels whose video can be read.
    path : Path
        Output image path; the format follows its suffix.
    seed : int, default 0
        Seed for choosing the frame.
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    lf = random.Random(seed).choice(labels.labeled_frames)
    fig, ax = plt.subplots()
    ax.imshow(lf.image.squeeze(), cmap="gray")
    for i, inst in enumerate(lf.instances):
        xy = inst.numpy()
        ax.scatter(xy[:, 0], xy[:, 1], c=f"C{i}", s=3)
    ax.axis("off")
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)


# --------------------------------------------------------------------------- #
# Training and inference
# --------------------------------------------------------------------------- #
def parse_device(device: str) -> tuple[str, list[int] | None]:
    """Translate a torch device string into Lightning trainer settings.

    Parameters
    ----------
    device : str
        Torch-style device, e.g. ``"cuda:1"``, ``"cuda"``, ``"cpu"`` or
        ``"mps"``.

    Returns
    -------
    accelerator : str
        Lightning accelerator name (``"gpu"`` for CUDA devices).
    indices : list of int or None
        Device indices for CUDA, otherwise None.
    """
    name, _, index = device.partition(":")
    if name == "cuda":
        return "gpu", [int(index or 0)]
    return name, None


def load_model_config(model_dir: Path) -> tuple[DictConfig, Path]:
    """Load a trained model's config and locate its weights.

    Parameters
    ----------
    model_dir : Path
        Model directory from sleap-nn (``training_config.yaml`` and
        ``best.ckpt``) or legacy SLEAP (``training_config.json`` and
        ``best_model.h5``).

    Returns
    -------
    config : DictConfig
        sleap-nn training config. Legacy configs are converted.
    weights : Path
        Path to the trained weights.

    Raises
    ------
    FileNotFoundError
        If the directory has no training config or weights.
    """
    if (model_dir / "training_config.yaml").exists():
        cfg = OmegaConf.load(model_dir / "training_config.yaml")
        weights = model_dir / "best.ckpt"
    elif (model_dir / "training_config.json").exists():
        from sleap_nn.config.training_job_config import TrainingJobConfig

        cfg = TrainingJobConfig.load_sleap_config(
            str(model_dir / "training_config.json")
        )
        weights = model_dir / "best_model.h5"
    else:
        raise FileNotFoundError(f"No training_config.yaml/json in {model_dir}")
    if not weights.exists():
        raise FileNotFoundError(f"Missing weights file {weights}")
    return cfg, weights


def make_adaptation_config(
    model_dir: Path,
    train_path: Path,
    val_path: Path,
    ckpt_dir: Path,
    device: str,
    max_epochs: int,
    batch_size: int | None,
    suffix: str,
) -> DictConfig:
    """Build a config that fine-tunes a trained model on adaptation data.

    The model's own config is kept, including its architecture,
    preprocessing, augmentation and optimiser settings. Only the data,
    initial weights, output location and run length are changed.

    Parameters
    ----------
    model_dir : Path
        Trained model directory, see `load_model_config`.
    train_path, val_path : Path
        Training and validation ``.slp`` files.
    ckpt_dir : Path
        Directory in which the fine-tuned model directory is created.
    device : str
        Torch-style device to train on, see `parse_device`.
    max_epochs : int
        Number of training epochs.
    batch_size : int or None
        Training batch size. None keeps the model's original batch size.
    suffix : str
        Appended to the model directory name to form the run name.

    Returns
    -------
    DictConfig
        sleap-nn training config. The fine-tuned model is saved to
        ``ckpt_dir / (model_dir.name + suffix)``.
    """
    cfg, weights = load_model_config(model_dir)

    cfg.data_config.train_labels_path = [str(train_path)]
    cfg.data_config.val_labels_path = [str(val_path)]
    cfg.data_config.test_file_path = None

    cfg.model_config.pretrained_backbone_weights = str(weights)
    cfg.model_config.pretrained_head_weights = str(weights)

    accelerator, indices = parse_device(device)
    trainer = cfg.trainer_config
    trainer.ckpt_dir = str(ckpt_dir)
    trainer.run_name = f"{model_dir.name}{suffix}"
    trainer.max_epochs = max_epochs
    trainer.use_wandb = False
    trainer.trainer_accelerator = accelerator
    trainer.trainer_device_indices = indices
    if batch_size is not None:
        trainer.train_data_loader.batch_size = batch_size
    return cfg


def _patch_legacy_head_filter() -> None:
    """Make sleap-nn load all layers of legacy class-vector heads.

    When initialising from a legacy ``.h5`` file, sleap-nn assigns a layer
    to the head only if its name contains ``"Head"``. The hidden layers of
    class-vector (identity) heads are named ``pre_classification{i}_fc``,
    so they would be left randomly initialised, discarding most of the
    pretrained identity classifier. This patch assigns them to the head.
    It is idempotent and has no effect on ``.ckpt`` weights.
    """
    from sleap_nn import legacy_models

    original = legacy_models.filter_legacy_weights_by_component
    if getattr(original, "_patched", False):
        return

    def is_head(path: str) -> bool:
        return "Head" in path or "pre_classification" in path

    def patched(legacy_weights, component):
        if component is None:
            return original(legacy_weights, component)
        want_head = component == "head"
        return {p: w for p, w in legacy_weights.items() if is_head(p) == want_head}

    patched._patched = True
    legacy_models.filter_legacy_weights_by_component = patched


def fine_tune(configs: list[DictConfig]) -> None:
    """Train each model in turn.

    Parameters
    ----------
    configs : list of DictConfig
        Configs from `make_adaptation_config`.
    """
    from sleap_nn.training.model_trainer import ModelTrainer

    _patch_legacy_head_filter()
    for cfg in configs:
        logger.info("Fine-tuning %s", cfg.trainer_config.run_name)
        ModelTrainer.get_model_trainer_from_config(config=cfg).train()


def run_inference(
    video_path: Path,
    model_dirs: list[Path],
    output_path: Path,
    device: str,
    batch_size: int,
    frames: list[int] | None = None,
) -> sio.Labels:
    """Predict poses on a video and save them.

    Parameters
    ----------
    video_path : Path
        Video to run on.
    model_dirs : list of Path
        Trained model directories; for top-down, the centroid and the
        centered-instance (or top-down ID) model.
    output_path : Path
        Output ``.slp`` file.
    device : str
        Torch-style device.
    batch_size : int
        Inference batch size.
    frames : list of int, optional
        Frame indices to predict. All frames if None.

    Returns
    -------
    sio.Labels
        The predictions.
    """
    from sleap_nn.inference import predict

    return predict(
        str(video_path),
        model_paths=[str(p) for p in model_dirs],
        output_path=str(output_path),
        device=device,
        batch_size=batch_size,
        frames=frames,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_frame_range(text: str) -> list[int]:
    """Parse a ``START:END`` frame range, end exclusive.

    Parameters
    ----------
    text : str
        Range such as ``"0:1000"``.

    Returns
    -------
    list of int
        Frame indices ``START, ..., END - 1``.

    Raises
    ------
    argparse.ArgumentTypeError
        If `text` is not a valid, non-empty range.
    """
    start, sep, end = text.partition(":")
    try:
        frames = list(range(int(start), int(end)))
    except ValueError:
        frames = []
    if not sep or not frames:
        raise argparse.ArgumentTypeError(
            f"expected START:END with START < END: {text!r}"
        )
    return frames


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments.

    Parameters
    ----------
    argv : list of str, optional
        Arguments to parse. Defaults to ``sys.argv[1:]``.

    Returns
    -------
    argparse.Namespace
        Parsed arguments.
    """
    p = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--predictions", type=Path, required=True, help="Initial .slp predictions"
    )
    p.add_argument(
        "--video", type=Path, help="Video file (overrides the path stored in the .slp)"
    )
    p.add_argument(
        "--model",
        type=Path,
        action="append",
        required=True,
        dest="models",
        help="Trained model dir; repeat for top-down (centroid, then centered)",
    )
    p.add_argument(
        "--output-dir", type=Path, required=True, help="Directory for all outputs"
    )
    p.add_argument("--device", default="cuda:0", help="e.g. cuda:0, cpu, mps")
    p.add_argument(
        "--threshold", type=float, default=0.90, help="Per-keypoint score cutoff"
    )
    p.add_argument(
        "--fallback-threshold",
        type=float,
        default=0.85,
        help="Used if no frame passes --threshold (negative disables)",
    )
    p.add_argument(
        "--require",
        choices=["any", "all"],
        default="any",
        help="Keep frames where any / all instances are fully confident",
    )
    p.add_argument("--max-frames", type=int, default=15, help="Max training frames")
    p.add_argument(
        "--val-fraction",
        type=float,
        default=0.1,
        help="Fraction of training frames held out for validation",
    )
    p.add_argument(
        "--max-epochs", type=int, default=100, help="Fine-tuning epochs per model"
    )
    p.add_argument(
        "--batch-size",
        type=int,
        help="Training batch size; omit to keep each model's original one",
    )
    p.add_argument(
        "--inference-batch-size", type=int, default=32, help="Inference batch size"
    )
    p.add_argument(
        "--frames",
        type=parse_frame_range,
        help="Restrict inference to frames START:END (end exclusive)",
    )
    p.add_argument(
        "--suffix", default="_adapted", help="Suffix for adapted model names"
    )
    p.add_argument(
        "--seed", type=int, default=0, help="Seed for frame sampling and splitting"
    )
    p.add_argument(
        "--preview", action="store_true", help="Save a preview PNG of a training frame"
    )
    p.add_argument(
        "--skip-training",
        action="store_true",
        help="Only write the training data and configs",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the adaptation pipeline from the command line.

    Parameters
    ----------
    argv : list of str, optional
        Command-line arguments, see `parse_args`.
    """
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    out = args.output_dir
    data_dir, model_dir = out / "label_sets", out / "models"
    data_dir.mkdir(parents=True, exist_ok=True)
    model_dir.mkdir(parents=True, exist_ok=True)

    labels = sio.load_file(args.predictions, open_videos=False)
    if args.video is not None:
        labels.replace_filenames(new_filenames=[str(args.video)])
    video = labels.videos[0]
    video.open()
    # "video.slp.250811_154148.predictions.slp" -> "video"
    stem = args.predictions.name.split(".slp")[0].removesuffix("_predictions")

    fallback = args.fallback_threshold if args.fallback_threshold >= 0 else None
    training, _ = build_training_labels(
        labels, args.threshold, fallback, args.max_frames, args.require, args.seed
    )
    training.save(data_dir / f"{stem}.filtered.slp")
    if args.preview:
        save_preview(training, out / f"{stem}.preview.png", args.seed)
    train_path, val_path = save_training_sets(
        training, data_dir, stem, args.val_fraction, args.seed
    )

    configs = [
        make_adaptation_config(
            m,
            train_path,
            val_path,
            model_dir,
            args.device,
            args.max_epochs,
            args.batch_size,
            args.suffix,
        )
        for m in args.models
    ]
    for cfg in configs:
        OmegaConf.save(cfg, model_dir / f"{cfg.trainer_config.run_name}.yaml")
    if args.skip_training:
        return

    fine_tune(configs)
    adapted = [model_dir / cfg.trainer_config.run_name for cfg in configs]
    result = run_inference(
        Path(video.filename),
        adapted,
        out / f"{stem}.adapted.slp",
        args.device,
        args.inference_batch_size,
        args.frames,
    )
    logger.info("Wrote %d predicted frames", len(result))


if __name__ == "__main__":
    main()
