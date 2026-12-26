"""Speech transcription (`istota-skill whisper`)."""


def setup_env(ctx) -> dict[str, str]:
    """The configured model, for every task.

    A hook and not `from: config`: a manifest value reaches a task only when the
    skill was selected before it started, and this one is usually opened from the
    menu. Without the variable the CLI would run the default model.
    """
    from istota.skills.whisper.models import MODEL_VAR

    return {MODEL_VAR: ctx.config.transcription.model}
