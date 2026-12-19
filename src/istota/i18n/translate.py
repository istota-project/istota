"""The translator job: fills `i18n_strings` for each language some user chose.

`run_due` is the `i18n-translate` gate's body. For each language in use it asks
`store.due` what is missing, sends it in batches to a narrow model
(`executor.build_narrow_completer`), checks every answer with `validate.check`
and stores what passes. A `safety` template that passes is also translated back
to English and judged against its source by a second narrow model before it is
stored. Anything that does not pass stays English and backs off (`store`).

The model only ever sees registry templates, their notes and its own output:
no value code fills in later, so nothing a third party wrote reaches it.

Rules the job keeps:

- Nothing is held open across a model call. Reads are on a connection closed
  before the call, and each write is `store`'s own short transaction.
- The hourly cap counts strings, not calls (`store.model_attempts_since`).
- No log line carries a prompt, an answer or a translation: counts, the
  language, failure codes and exception types only.
- `run_due` never raises.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from istota.i18n import languages, registry, store, validate
from istota.i18n.registry import Template

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.i18n.translate")

SOURCE_TYPE = "i18n"
ORIGIN = "i18n"
TRANSLATE_LABEL = "Translator"
BACK_LABEL = "Translator back-check"
JUDGE_LABEL = "Translator judge"

TRANSLATE_PROMPT = """You translate the fixed text of an assistant's system messages.

Each item below has an "english" text. Translate it into the target language named above. The text is a message from an assistant to its own user, shown in a chat app or on a web page. Write it as a native speaker would: plainly, addressing the user as the English does.

Rules for every item:
- Keep every {placeholder} exactly as written, braces included, as many times as the English has it. Code fills them in later. Do not translate the name inside the braces, and add no other braces.
- Keep each string listed in "protected" exactly as written, and every word that starts with "!" (a command the user types) exactly as written.
- Add no web address, email address, markup character (` * _ # [ ] < > |) or line break the English does not have. Keep the same number of lines.
- "note" says where the text appears and what a placeholder holds. It is for you; do not translate it.

Answer with one JSON object that maps each item's "id" to its translation, and nothing else."""

BACK_PROMPT = """Translate the text below into English. It is the fixed text of a message from an assistant to its own user. Keep every {placeholder} exactly as written, braces included.

Answer with one JSON object of the form {"english": "<the translation>"} and nothing else."""

JUDGE_PROMPT = """Below are two English texts, A and B. Each is the fixed text of a message from an assistant to its own user; a {name} in braces marks a value filled in later.

Do A and B state the same facts and give the reader the same instruction, ignoring wording, word order and tone?

Answer with one JSON object, {"answer": "same"} or {"answer": "different"}, and nothing else."""


@dataclass
class LanguageReport:
    stored: int = 0
    rejected: int = 0
    failed: int = 0
    skipped: int = 0


@dataclass
class TranslateReport:
    languages: dict[str, LanguageReport] = field(default_factory=dict)


def _now(fixed: datetime | None) -> datetime:
    return fixed if fixed is not None else datetime.now(timezone.utc)


def _connect(config: Config):
    from istota import db

    return db.get_db(config.db_path)


def _model_ref(config: Config) -> str:
    """The model `[i18n] model` resolves to on the brain the job routes to, for the row."""
    model = config.i18n.model
    try:
        from istota import executor
        from istota.brain import resolve_brain_kind
        from istota.brain.claude_code import cli_model_name

        routed = resolve_brain_kind(SOURCE_TYPE, config.brain)
        if routed.kind == "native":
            return executor._native_with_model(routed.native, model).model or model
        return cli_model_name(model) or model
    except Exception:  # noqa: BLE001 - the name is a label on the row, nothing more
        return model


def _ask(config: Config, *, user_id: str, model: str, label: str, prompt: str) -> str | None:
    """One narrow call: a fresh completer, since a native provider is closed after its call.

    Returns the raw answer or None. An exception is logged by type and read as
    no answer.
    """
    from istota import executor

    try:
        completer = executor.build_narrow_completer(
            config, user_id=user_id, source_type=SOURCE_TYPE, model=model,
            timeout=config.i18n.timeout_seconds, origin=ORIGIN, label=label,
        )
        raw = completer(prompt)
    except Exception as exc:  # noqa: BLE001 - a failed call is a failed string
        logger.warning("%s call failed (%s)", label, type(exc).__name__)
        return None
    return raw if isinstance(raw, str) else None


def _json_objects(raw: str | None) -> list[dict]:
    """Every JSON object `candidate_json_blocks` finds in ``raw``, in its order."""
    from istota.lib.llm_json import candidate_json_blocks

    if not raw or not raw.strip():
        return []
    found = []
    for candidate in candidate_json_blocks(raw.strip()):
        try:
            data = json.loads(candidate.text)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            found.append(data)
    return found


def _json_object(raw: str | None) -> dict | None:
    objects = _json_objects(raw)
    return objects[0] if objects else None


def _translation_map(raw: str | None) -> dict[str, str] | None:
    """The first object mapping ``str`` to ``str``, or None."""
    for data in _json_objects(raw):
        if data and all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            return data
    return None


def _language_header(language: str) -> str:
    locale = languages.babel_locale(language)
    english = locale.get_display_name("en") or language
    native = locale.get_display_name(locale) or language
    return f"Target language: {english} ({native}), tag {language}."


def batch_prompt(language: str, templates: list[Template]) -> str:
    items = [
        {"id": t.id, "english": t.english, "note": t.note, "protected": list(t.protected)}
        for t in templates
    ]
    return "\n\n".join((
        _language_header(language),
        TRANSLATE_PROMPT,
        "Items:\n" + json.dumps(items, ensure_ascii=False, indent=1),
    ))


def back_prompt(candidate: str) -> str:
    return BACK_PROMPT + "\n\nText:\n" + json.dumps(candidate, ensure_ascii=False)


def judge_prompt(english: str, back: str) -> str:
    return (JUDGE_PROMPT + "\n\nA: " + json.dumps(english, ensure_ascii=False)
            + "\nB: " + json.dumps(back, ensure_ascii=False))


def _back_check(config: Config, *, user_id: str, template: Template, candidate: str) -> bool:
    """Whether ``candidate``, translated back to English, says what the template says."""
    back = _json_object(_ask(config, user_id=user_id, model=config.i18n.model,
                             label=BACK_LABEL, prompt=back_prompt(candidate)))
    english = back.get("english") if back else None
    if not isinstance(english, str) or not english.strip():
        return False
    verdict = _json_object(_ask(config, user_id=user_id, model=config.i18n.check_model,
                                label=JUDGE_LABEL, prompt=judge_prompt(template.english, english)))
    answer = verdict.get("answer") if verdict else None
    return isinstance(answer, str) and answer.strip().lower() == "same"


def _translate_batch(config: Config, *, language: str, user_id: str, model_ref: str,
                     batch: list[Template], report: LanguageReport,
                     now: datetime | None) -> None:
    raw = _ask(config, user_id=user_id, model=config.i18n.model, label=TRANSLATE_LABEL,
               prompt=batch_prompt(language, batch))
    answers = _translation_map(raw)
    outcomes: list[tuple[Template, str, str | None]] = []
    for template in batch:
        if answers is None:
            outcomes.append((template, "failed", "no_answer"))
            continue
        if template.id not in answers:
            outcomes.append((template, "failed", "missing"))
            continue
        text = answers[template.id]
        failure = validate.check(template, text)
        if failure is None and template.safety and not _back_check(
            config, user_id=user_id, template=template, candidate=text,
        ):
            failure = "back_check"
        if failure is not None:
            outcomes.append((template, "rejected", failure))
            continue
        outcomes.append((template, "ok", text))

    codes: set[str] = set()
    unusable = 0
    # After every call of the batch: each store write is its own transaction.
    with _connect(config) as conn:
        for template, status, value in outcomes:
            if status == "ok":
                if store.store_ok(conn, language, template, value, origin="model",
                                  model=model_ref, now=_now(now)):
                    report.stored += 1
                continue
            unusable += 1
            codes.add(value)
            if store.store_failure(conn, language, template, status=status, failure=value,
                                   model=model_ref, now=_now(now)):
                if status == "rejected":
                    report.rejected += 1
                else:
                    report.failed += 1
    if unusable:
        logger.warning("Translator: %s, %d of %d strings not stored (%s)",
                       language, unusable, len(batch), ", ".join(sorted(codes)))


def _translate_language(config: Config, *, language: str, user_id: str, model_ref: str,
                        report: LanguageReport, now: datetime | None) -> None:
    cap = config.i18n.max_strings_per_hour
    batch_size = max(1, config.i18n.batch_size)
    with _connect(config) as conn:
        pending = store.due(conn, language, _now(now))
    while pending:
        moment = _now(now)
        with _connect(config) as conn:
            used = store.model_attempts_since(conn, moment - timedelta(hours=1))
        room = cap - used
        if room <= 0:
            report.skipped += len(pending)
            logger.info("Translator: %s, hourly cap of %d reached, %d strings wait",
                        language, cap, len(pending))
            return
        batch, pending = pending[:min(batch_size, room)], pending[min(batch_size, room):]
        _translate_batch(config, language=language, user_id=user_id, model_ref=model_ref,
                         batch=batch, report=report, now=now)


def run_due(config: Config, *, now: datetime | None = None) -> TranslateReport:
    """Translate what is due in every language in use. Never raises.

    ``now`` fixes the clock for tests; the daemon passes nothing, so each
    write is stamped when it happens.
    """
    from istota import db

    report = TranslateReport()
    if not config.i18n.enabled or not db.database_present(config.db_path):
        return report
    try:
        with _connect(config) as conn:
            wanted = languages.in_use(conn, config)
    except Exception as exc:  # noqa: BLE001 - a gate body never raises
        logger.warning("Translator: could not read the languages in use (%s)", type(exc).__name__)
        return report
    if not wanted or not registry.TEMPLATES:
        return report
    model_ref = _model_ref(config)
    for language, users in wanted.items():
        counts = report.languages.setdefault(language, LanguageReport())
        try:
            # The first user who chose the language carries its spend.
            _translate_language(config, language=language, user_id=users[0],
                                model_ref=model_ref, report=counts, now=now)
        except Exception as exc:  # noqa: BLE001 - one language's failure stops only it
            logger.warning("Translator: %s stopped (%s)", language, type(exc).__name__)
        if counts.stored or counts.rejected or counts.failed or counts.skipped:
            logger.info("Translator: %s stored=%d rejected=%d failed=%d skipped=%d",
                        language, counts.stored, counts.rejected, counts.failed, counts.skipped)
    return report
