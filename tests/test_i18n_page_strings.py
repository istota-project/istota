"""The signed-out pages' English held equal to the registry's.

Each converted page calls ``t('<id>', '<english>', …)`` with the English
literal beside the id, so a page that cannot reach the server still has
words. The registry is what the translator reads. This reads each file off
disk and requires every id it calls to exist with identical English, and
every registry id of the file's prefix to be called, so neither copy can
drift or be left behind. A file read off disk is invisible to `scripts/qt`;
name this file in any change to a converted page.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from istota.i18n import registry

WEB = Path(__file__).resolve().parents[1] / "web" / "src"

# Each converted file, and the id prefix it owns.
PAGES = {
    "lib/components/public/DraftReviewLink.svelte": "page.draft_review.",
    "lib/components/chat/DraftCard.svelte": "page.draft_card.",
    "lib/components/chat/holdReason.ts": "page.hold_reason.",
    "lib/components/public/PublicPage.svelte": "page.public.",
    "lib/components/public/CredentialLink.svelte": "page.secret.",
    "lib/components/public/GoogleLink.svelte": "page.google.",
    "lib/components/public/RelicDevice.svelte": "page.relic_device.",
    "lib/components/public/RelicShare.svelte": "page.relic_share.",
    "lib/components/relics/ShareChoices.svelte": "page.relic_choices.",
    "routes/(public)/secret/+page.svelte": "page.secret_route.",
    "lib/components/public/JobApprovalLink.svelte": "page.job_approval.",
    "lib/components/settings/JobText.svelte": "page.job_text.",
    "lib/components/settings/HiddenCharactersNotice.svelte": "page.hidden_characters.",
}

# The files each secret link's page draws with, by the link's intent, and the
# `/secret` route's own states, drawn before any intent is known.
INTENT_PAGES = {
    "draft_review": ("lib/components/public/DraftReviewLink.svelte", "lib/components/chat/DraftCard.svelte",
                     "lib/components/chat/holdReason.ts", "lib/components/public/PublicPage.svelte"),
    "credential": ("lib/components/public/CredentialLink.svelte", "lib/components/public/PublicPage.svelte"),
    "google_connect": ("lib/components/public/GoogleLink.svelte", "lib/components/public/PublicPage.svelte"),
    "relic_device": ("lib/components/public/RelicDevice.svelte", "lib/components/public/PublicPage.svelte"),
    "relic_share": ("lib/components/public/RelicShare.svelte", "lib/components/relics/ShareChoices.svelte",
                    "lib/components/public/PublicPage.svelte"),
    "job_approval": ("lib/components/public/JobApprovalLink.svelte", "lib/components/settings/JobText.svelte",
                     "lib/components/settings/HiddenCharactersNotice.svelte",
                     "lib/components/public/PublicPage.svelte"),
    "secret_route": ("routes/(public)/secret/+page.svelte", "lib/components/public/PublicPage.svelte"),
}

# A call with a literal id and a literal English, the English in single quotes
# with no quote or backslash inside, as prettier writes it.
_CALL = re.compile(r"\bt\(\s*'(page\.[a-z0-9_.]+)'\s*,\s*'([^'\\\n]*)'")
# Any call naming a page id, however it is written.
_ANY_CALL = re.compile(r"\bt\(\s*['\"`](page\.)")


def _calls(relative: str) -> list[tuple[str, str]]:
    source = (WEB / relative).read_text(encoding="utf-8")
    calls = _CALL.findall(source)
    assert len(calls) == len(_ANY_CALL.findall(source)), (
        f"{relative}: a t() call whose id or English is not a single-quoted literal")
    return calls


@pytest.mark.parametrize("relative", sorted(PAGES))
def test_every_called_id_has_the_registrys_english(relative):
    calls = _calls(relative)
    assert calls, f"{relative} calls no t()"
    for template_id, english in calls:
        assert template_id in registry.TEMPLATES, f"{relative}: {template_id} is not in the registry"
        assert english == registry.get(template_id).english, f"{relative}: {template_id} differs"


@pytest.mark.parametrize("relative", sorted(PAGES))
def test_every_registry_id_of_the_page_is_called(relative):
    prefix = PAGES[relative]
    called = {template_id for template_id, _ in _calls(relative)}
    owned = {template_id for template_id in registry.TEMPLATES if template_id.startswith(prefix)}
    assert owned - called == set(), f"{relative} never calls {sorted(owned - called)}"
    assert {i for i in called if not i.startswith(prefix)} == set(), (
        f"{relative} calls ids another file owns")


@pytest.mark.parametrize("intent", sorted(INTENT_PAGES))
def test_each_pages_answers_carry_exactly_the_prefixes_it_draws(intent):
    prefixes = tuple(PAGES[relative] for relative in INTENT_PAGES[intent])
    ids = registry.page_ids(intent)
    for prefix in prefixes:
        assert any(i.startswith(prefix) for i in ids), prefix
    assert set(ids) == {i for i in registry.TEMPLATES if i.startswith(prefixes)}

