"""Polish rows for the registry's templates, and a user who reads Polish.

Each translation passes `validate.check`, and `seed` stores it through
`store.store_ok`, the write the translator job and the admin page use, so a
test renders what a real Polish row would give.
"""

from __future__ import annotations

from istota.i18n import registry, store

DRAFT = {
    "draft.notice.single": (
        'Czeka na Twoją zgodę: e-mail do {recipients}, "{subject}". '
        "Odpowiedz tutaj, aby go wysłać lub odrzucić, albo najpierw go przejrzyj: {link} "
        "(działa raz, do {until})."
    ),
    "draft.notice.link_only": (
        'Czeka na Twoją zgodę: e-mail do {recipients}, "{subject}". '
        "Przejrzyj go, aby wysłać lub odrzucić: {link} (działa raz, do {until})."
    ),
    "draft.notice.multi_header": (
        "E-maile czekające na Twoją zgodę: {count}. Przejrzyj każdy, aby go wysłać lub odrzucić:"
    ),
    "draft.notice.multi_line": '#{id} do {recipients}, "{subject}": {link}',
    "draft.notice.multi_footer": "Linki działają raz, do {until}.",
    "draft.subject.none": "(bez tematu)",
    "draft.recipients.none": "(brak odbiorców)",
    "draft.recipients.bcc": "(+{count} UDW)",
    "draft.ack.discarded": "Odrzucono #{id}. Nic nie zostało wysłane do {recipients}.",
    "draft.ack.not_waiting": "Szkic #{id} już nie czeka.",
    "draft.ack.sent": "Wysłano #{id} do {recipients} (`{message_id}`).",
    "draft.ack.sent_unrecorded": (
        "#{id} **został wysłany** do {recipients} (`{message_id}`), ale nie udało się "
        "tego zapisać: {error}. Nie wysyłaj go ponownie. Odpowiedź w tym wątku może "
        "nie wrócić do tej rozmowy."
    ),
    "draft.ack.send_refused": "Nie udało się wysłać #{id}: {error}",
    "draft.ack.send_failed": (
        "Wysyłanie #{id} nie powiodło się: {error}. Szkic nadal czeka — "
        "spróbuj ponownie `!drafts send {id}`."
    ),
}



# Some of the review page's strings: enough to tell a translated page from an
# English one, while the rest read as English as an untranslated row would.
PAGE = {
    "page.draft_review.pending_heading": "E-mail czekający na Twoją zgodę",
    "page.draft_review.held_because": "Wstrzymany, ponieważ {reason}.",
    "page.draft_review.expires": "Ten link działa raz, do {expires}.",
    "page.draft_card.subject": "Temat",
    "page.draft_card.send": "Wyślij",
    "page.draft_card.discard": "Odrzuć",
    "page.hold_reason.untrusted_recipient": "odbiorcy nie ma na Twojej liście zaufanych",
    "page.public.dark_mode": "Przełącz na tryb ciemny",
}


# The credential and Google link messages, their caution and the Google levels.
LINK = {
    "link.credential.password": (
        "Wpisz hasło do `{name}` ({hosts}) tutaj: {address}\n"
        "Działa raz i wygasa o {expires}. Wysyłam je tylko wtedy, gdy o nie poprosisz."
    ),
    "link.credential.username_password": (
        "Wpisz nazwę użytkownika i hasło do `{name}` ({hosts}) tutaj: {address}\n"
        "Działa raz i wygasa o {expires}. Wysyłam je tylko wtedy, gdy o nie poprosisz."
    ),
    "link.google.connect": (
        "Połącz swoje konto Google ({services}) tutaj: {address}\n"
        "Działa raz i wygasa o {expires}. Wysyłam je tylko wtedy, gdy o nie poprosisz."
    ),
    "link.caution.lead": "Ten link został wysłany w trakcie innej pracy.",
    "link.caution.credential": "Kontynuuj tylko wtedy, gdy prosiłeś o podanie mi hasła.",
    "link.caution.google_connect": "Kontynuuj tylko wtedy, gdy chcesz połączyć własne konto Google.",
    "link.google.level.off": "Brak dostępu",
    "link.google.level.readonly": "Tylko do odczytu",
    "link.google.level.full": "Odczyt i zapis",
    "link.google.other_service": "Inny dostęp Google",
    "link.google.other_level": "Ustawiony przez ten serwer",
}

# Some of the credential and Google pages' strings.
LINK_PAGES = {
    "page.secret.enter_heading": "Wpisz hasło",
    "page.secret.save": "Zapisz",
    "page.google.heading": "Połącz z Google",
    "page.google.continue": "Przejdź do Google",
    "page.public.dark_mode": "Przełącz na tryb ciemny",
}

# The `/secret` route's own states, drawn before any user is known.
ROUTE = {
    "page.secret_route.dead_heading": "Ten link wygasł lub został już użyty",
    "page.secret_route.dead_body": "Poproś {bot_name} o nowy.",
    "page.secret_route.try_again": "Spróbuj ponownie",
}


def seed(conn, translations: dict[str, str] = DRAFT) -> None:
    """Store each translation as a current ``ok`` row for ``pl``."""
    for template_id, text in translations.items():
        store.store_ok(conn, "pl", registry.get(template_id), text, origin="model", model="general")


def reads_polish(conn, user_id: str = "alice") -> None:
    """Give ``user_id`` a profile whose language is Polish."""
    conn.execute(
        "INSERT INTO user_profiles (user_id, language) VALUES (?, 'pl') "
        "ON CONFLICT (user_id) DO UPDATE SET language = 'pl'",
        (user_id,),
    )
