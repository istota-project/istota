"""Model selection and RAM guard for transcription."""

import importlib.util
import os
from pathlib import Path

from istota.lib import local_models
from istota.lib.local_models import LocalModel

_WHISPER = {model.name.removeprefix("whisper-"): model for model in local_models.WHISPER}

# Best first. Picked by name, or for a voice message by `voice_model`.
_COHERE = {model.name: model for model in (local_models.COHERE_2B, local_models.COHERE_NANO)}

# Approximate RAM requirements per Whisper model (GB), smallest first
MODEL_REQUIREMENTS = {name: model.memory_gb for name, model in _WHISPER.items()}

# Default headroom: 0.3 GB. Override via RAM_HEADROOM_MB env var.
_DEFAULT_HEADROOM_GB = 0.3

# Default max model for auto-selection. Override via WHISPER_MAX_MODEL env var.
_DEFAULT_MAX_MODEL = "small"

_MODEL_ORDER = list(MODEL_REQUIREMENTS.keys())

# What WHISPER_MAX_MODEL can name, smallest first. The Cohere models come after
# `small`, so an install that set `small` never loads one.
_LIMIT_ORDER = ["tiny", "base", "small", "cohere-nano", "cohere-2b", "medium", "large-v3"]


def _get_headroom_gb(override: float | None = None) -> float:
    """Return headroom in GB, checking env var RAM_HEADROOM_MB if no override."""
    if override is not None:
        return override
    env_val = os.environ.get("RAM_HEADROOM_MB")
    if env_val:
        try:
            return float(env_val) / 1024
        except ValueError:
            pass
    return _DEFAULT_HEADROOM_GB


def get_available_memory_gb() -> float:
    """Estimate memory we can actually allocate for a model, in GB.

    ``psutil.virtual_memory().available`` is the kernel's conservative
    estimate of memory available *without evicting page cache*. Under
    real allocation pressure Linux will happily evict cached pages to
    satisfy a large allocation, so the true loadable capacity is
    ``available + cached + buffers``. ISSUE-101 saw the scheduler eat
    memory until ``available`` dropped to ~0.2 GB on an 8 GB host even
    though several GB of cache were sitting there ready to be reclaimed
    — that wrongly disqualified even the ``tiny`` whisper model.
    """
    import psutil

    vm = psutil.virtual_memory()
    reclaimable = getattr(vm, "cached", 0) + getattr(vm, "buffers", 0)
    return (vm.available + reclaimable) / (1024**3)


def get_total_memory_gb() -> float:
    import psutil

    return psutil.virtual_memory().total / (1024**3)


def engine_installed(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def is_cohere(name: str) -> bool:
    return name in _COHERE


def _get_max_model() -> str:
    """Return the max Whisper model for auto-selection, from env or default."""
    limit = _get_limit()
    if limit is None:
        return _DEFAULT_MAX_MODEL
    allowed = _LIMIT_ORDER[: _LIMIT_ORDER.index(limit) + 1]
    return [name for name in allowed if name in MODEL_REQUIREMENTS][-1]


def _get_limit() -> str | None:
    """The model WHISPER_MAX_MODEL names, or None when it is unset or unknown."""
    env_val = os.environ.get("WHISPER_MAX_MODEL", "").strip()
    return env_val if env_val in _LIMIT_ORDER else None


def voice_model(available_gb: float | None = None) -> str | None:
    """The Cohere model for a voice message, or None when Whisper does it.

    It has to be downloaded already, with the language detector, to fit in
    memory, and to be within WHISPER_MAX_MODEL. Nothing is downloaded for it.
    """
    if not engine_installed("transcribe_cpp") or not _is_downloaded(local_models.LANGUAGE_DETECTOR):
        return None
    limit = _get_limit()
    allowed = _LIMIT_ORDER if limit is None else _LIMIT_ORDER[: _LIMIT_ORDER.index(limit) + 1]
    for name, model in _COHERE.items():
        if name not in allowed or not _is_downloaded(model):
            continue
        try:
            return select_model(name, available_gb=available_gb)
        except ValueError:
            continue
    return None


def select_model(
    preferred: str | None = None,
    headroom_gb: float | None = None,
    available_gb: float | None = None,
) -> str:
    """Select the best model that fits in available RAM.

    If preferred is given and fits, use it. Otherwise pick the largest
    model up to max_model that leaves at least headroom_gb free.

    Max model defaults to 'small'. Override via WHISPER_MAX_MODEL env var.
    Headroom defaults to 0.3 GB. Override via headroom_gb param or
    RAM_HEADROOM_MB env var.

    Raises ValueError if no model fits or preferred model doesn't fit.
    """
    headroom = _get_headroom_gb(headroom_gb)
    available = get_available_memory_gb() if available_gb is None else available_gb

    if preferred and preferred != "auto":
        known = {**_WHISPER, **_COHERE}
        if preferred not in known:
            raise ValueError(f"Unknown model '{preferred}'. Available: {', '.join(known)}")
        needed = known[preferred].memory_gb
        if needed + headroom > available:
            raise ValueError(
                f"Model '{preferred}' needs ~{needed:.1f} GB but only "
                f"{available:.1f} GB available (with {headroom:.1f} GB headroom)"
            )
        return preferred

    # Auto-select: pick largest that fits, capped at max_model
    max_model = _get_max_model()
    max_idx = _MODEL_ORDER.index(max_model)
    candidates = _MODEL_ORDER[: max_idx + 1]

    for name in reversed(candidates):
        needed = MODEL_REQUIREMENTS[name]
        if needed + headroom <= available:
            return name

    raise ValueError(
        f"No model fits in available memory ({available:.1f} GB "
        f"with {headroom:.1f} GB headroom). "
        f"Smallest model (tiny) needs ~{MODEL_REQUIREMENTS['tiny']:.1f} GB."
    )


def usage() -> tuple[frozenset[str], dict[str, str]]:
    """The registry names transcription picks by itself on this machine, and
    those that cannot run on it at all with the reason."""
    if not engine_installed("faster_whisper"):
        return frozenset(), {}
    total = get_total_memory_gb()
    usable = total - _get_headroom_gb()
    never = {
        model.name: f"needs {model.memory_gb:g} GB of memory, and this machine has {total:.1f} GB"
        for model in (*_WHISPER.values(), *_COHERE.values()) if model.memory_gb > usable
    }
    in_use = set()
    if (voice := voice_model(total)) is not None:
        in_use |= {voice, local_models.LANGUAGE_DETECTOR.name}
    try:
        in_use.add(_WHISPER[select_model(available_gb=total)].name)
    except ValueError:
        pass
    return frozenset(in_use), never


def takeover(name: str) -> str:
    """What happens to transcription without this model's files."""
    if name == local_models.COHERE_2B.name and _is_downloaded(local_models.COHERE_NANO):
        return "Voice messages go to cohere-nano, if WHISPER_MAX_MODEL allows it, or to Whisper."
    if name in _COHERE or name == local_models.LANGUAGE_DETECTOR.name:
        return "Voice messages go to Whisper."
    return "The next recording that needs Whisper downloads it again."


def list_models() -> list[dict]:
    """List available models with download status and RAM requirements."""
    return [
        {"name": name, "ram_gb": model.memory_gb, "downloaded": _is_downloaded(model)}
        for name, model in {**_WHISPER, **_COHERE}.items()
    ]


def _is_downloaded(model: LocalModel) -> bool:
    try:
        return local_models.local_copy(model) is not None
    except ImportError:
        return False


def model_directory(name: str) -> Path:
    """The directory of a Whisper model's files, downloading them when missing."""
    model = _WHISPER[name]
    files = local_models.local_copy(model)
    if files is None:
        local_models.quiet_hub()
        files = local_models.fetch_model(model)
    return files["model.bin"].parent


def cohere_file(name: str) -> Path:
    """A Cohere model's file. Never downloads it: 1.4 GB would come out of the
    time the caller has for the recording."""
    files = local_models.local_copy(_COHERE[name])
    if files is None:
        raise local_models.ModelFileError(
            f"'{name}' is not downloaded. An operator runs `istota local-models download {name}` on the server"
        )
    return next(iter(files.values()))


def download_model(name: str) -> dict:
    """Deprecated: `istota local-models download` is the command for this."""
    known = {**_WHISPER, **_COHERE, local_models.LANGUAGE_DETECTOR.name: local_models.LANGUAGE_DETECTOR}
    if name not in known:
        return {
            "status": "error",
            "error": f"Unknown model '{name}'. Available: {', '.join(known)}",
        }
    model = known[name]
    deprecated = f"An operator runs `istota local-models download {model.name}` instead."
    try:
        local_models.quiet_hub()
        local_models.fetch_model(model)
    except Exception as e:
        return {"status": "error", "error": str(e), "deprecated": deprecated}
    return {
        "status": "ok", "model": name, "message": f"Model '{name}' downloaded",
        "deprecated": deprecated,
    }
