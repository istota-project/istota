"""The speech model this install runs, and whether it can run now."""

import importlib.util
import os
from pathlib import Path

from istota.lib import local_models
from istota.lib.local_models import HubFile, LocalModel

#: The configured `[transcription] model`. Set for the skill by its `setup_env`
#: hook and for the daemon's child by `out_of_process`, never by a task.
MODEL_VAR = "ISTOTA_TRANSCRIPTION_MODEL"

DEFAULT_MODEL = next(iter(local_models.SPEECH_MODELS))

# Memory left free beside the model. Override via the RAM_HEADROOM_MB env var.
_DEFAULT_HEADROOM_GB = 0.3


class ModelUnavailable(RuntimeError):
    """No recording can be transcribed now. The message says what to do, and
    `reason` is a word for the caller."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


def configured_id() -> str:
    """The id for this process. A process nothing told uses the default."""
    return os.environ.get(MODEL_VAR, DEFAULT_MODEL)


def configured_model(model_id: str) -> LocalModel:
    """The configured model's record. Raises `ModelUnavailable`. No request: an
    id outside the registry is known once `fetch_configured` has resolved it."""
    try:
        parsed = local_models.parse_speech_model(model_id)
    except ValueError as e:
        raise ModelUnavailable(f"[transcription] model: {e}", "bad_setting") from e
    if parsed is None:
        raise ModelUnavailable(
            "Speech transcription is turned off on this server. An operator turns it on with "
            "[transcription] model in config.toml", "off",
        )
    if isinstance(parsed, HubFile):
        parsed = local_models.resolved_models().get(parsed.id)
        if parsed is None:
            raise ModelUnavailable(_not_downloaded(model_id), "not_downloaded")
    return parsed


def fetch_configured(model_id: str) -> LocalModel:
    """Download the configured model and the language detector when they are not
    here. Raises what the Hub client raises, `ModelFileError` and
    `ModelUnavailable`."""
    parsed = local_models.parse_speech_model(model_id)
    model = local_models.resolve(parsed) if isinstance(parsed, HubFile) else configured_model(model_id)
    for wanted in (model, local_models.LANGUAGE_DETECTOR):
        if local_models.local_copy(wanted) is None:
            local_models.fetch_model(wanted)
    return model


def detector_weights() -> Path | None:
    files = local_models.local_copy(local_models.LANGUAGE_DETECTOR)
    return next(iter(files.values())) if files else None


def ready_weights(model_id: str) -> tuple[LocalModel, Path]:
    """The configured model and its file, if it is downloaded and fits in the
    memory that is free. Raises `ModelUnavailable`, never downloads, and never
    settles for another model."""
    model = configured_model(model_id)
    files = local_models.local_copy(model)
    if files is None:
        raise ModelUnavailable(_not_downloaded(model.name), "not_downloaded")
    headroom = _get_headroom_gb()
    available = get_available_memory_gb()
    if model.memory_gb + headroom > available:
        raise ModelUnavailable(
            f"Not enough memory for {model.name}: it needs {model.memory_gb:g} GB and {headroom:.1f} GB to spare, "
            f"and {available:.1f} GB is free. An operator can set a smaller model in [transcription] model"
            + (f", such as {local_models.COHERE_NANO.name}" if model is not local_models.COHERE_NANO else ""),
            "no_memory",
        )
    return model, next(iter(files.values()))


def _not_downloaded(name: str) -> str:
    return (
        f"The speech model {name} is not downloaded yet. Istota downloads it in the background after it starts, and "
        f"an operator can run `istota local-models download {name}` on the server"
    )


def _get_headroom_gb() -> float:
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
    — that wrongly disqualified even the smallest model.
    """
    import psutil

    vm = psutil.virtual_memory()
    reclaimable = getattr(vm, "cached", 0) + getattr(vm, "buffers", 0)
    return (vm.available + reclaimable) / (1024**3)


def get_total_memory_gb() -> float:
    import psutil

    return psutil.virtual_memory().total / (1024**3)


def engine_installed() -> bool:
    """Whether the runtime is here. Never imports it: the daemon asks too."""
    try:
        return all(
            importlib.util.find_spec(module) is not None
            for module in ("transcribe_cpp", "av", "numpy", "huggingface_hub")
        )
    except (ImportError, ValueError):
        return False


def turned_off(config) -> str | None:
    """Which setting turns transcription off, or None."""
    if not config.transcription.model:
        return '[transcription] model is ""'
    if "whisper" in config.disabled_skills:
        return "the whisper skill is in disabled_skills"
    return None


def wanted_id(config) -> str:
    """The id a recording is transcribed with, empty while transcription is off."""
    return "" if turned_off(config) else config.transcription.model


def why_not_wanted(config) -> str | None:
    """Why this install transcribes nothing, or None when it does."""
    if (off := turned_off(config)) is not None:
        return off
    if not engine_installed():
        return "the `whisper` extra is not installed"
    return None


def describe(model_id: str) -> dict:
    """The configured model as `istota-skill whisper models` prints it."""
    row = {"model": model_id or None, "downloaded": False, "available_memory_gb": round(get_available_memory_gb(), 1)}
    try:
        model = configured_model(model_id)
        row |= {"memory_gb": model.memory_gb, "use": model.use}
        row["downloaded"] = local_models.local_copy(model) is not None
        ready_weights(model_id)
    except ModelUnavailable as e:
        row["problem"] = str(e)
    except ImportError as e:
        row["problem"] = f"The whisper extra is not installed ({e})"
    return row
