"""Whether an answer asks its user to approve something, and where it asks.

Pure text rules. The scheduler parks a task on them, and the notification bell
finds the question in a long answer with the same rules, in the web process,
which must not import the scheduler.
"""

from __future__ import annotations

import re

# How much of an answer's end the confirmation classifier reads.
_CONFIRMATION_CLASSIFIER_CHARS = 1500

# Pattern to detect confirmation requests in Claude's output. Matched only
# through `asks_for_confirmation`, never against the whole answer.
CONFIRMATION_PATTERN = re.compile(
    r'(?:'
    r'I need your confirmation|'
    r'Please confirm|'
    r'Reply "?yes"?|'
    r'Reply yes or no|'
    r'Do you want me to proceed|'
    r'Should I proceed|'
    r'Can you confirm'
    r')',
    re.IGNORECASE
)

_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)[^`]*?\1")


def _placed_paragraphs(text: str) -> list[tuple[int, str]]:
    """:func:`prose_paragraphs`, each with the offset in ``text`` it starts at."""
    placed: list[tuple[int, str]] = []
    block: list[str] = []
    start = 0
    fence: str | None = None

    def close() -> None:
        paragraph = "\n".join(block)
        if paragraph.strip():
            indent = len(paragraph) - len(paragraph.lstrip())
            placed.append((start + indent, paragraph.strip()))
        block.clear()

    offset = 0
    for raw in (text or "").splitlines(keepends=True):
        line = raw.splitlines()[0]
        opener = _FENCE_OPEN_RE.match(line)
        kept = False
        if fence is not None:
            if (opener and opener.group(1)[0] == fence[0]
                    and len(opener.group(1)) >= len(fence)
                    and not line.strip().strip(fence[0])):
                fence = None
        elif opener:
            fence = opener.group(1)
        else:
            kept = bool(line.strip(" \t")) and not line.lstrip().startswith(">")
        if kept:
            if not block:
                start = offset
            block.append(line)
        else:
            close()
        offset += len(raw)
    close()
    return placed


_LINK_RE = re.compile(r"!?\[[^\]]*\]\([^()\s]*(?:\([^()]*\)[^()\s]*)*\)|<?https?://[^\s<>]+>?")
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
_SOURCES_LABEL_RE = re.compile(
    r"^\s*(?:#{1,6}\s+)?[*_]*(?:sources?|references?|links|further reading)[*_]*\s*(:?)[*_]*\s*",
    re.IGNORECASE,
)


def _is_links_only(line: str) -> bool:
    """Whether a line is links with nothing said about them."""
    rest, links = _LINK_RE.subn("", _LIST_MARKER_RE.sub("", line))
    return links > 0 and not re.search(r"\w", rest)


def _is_cited(line: str) -> bool:
    """Whether a list item under a label opens with its link: "- [Title](url), May"."""
    item = _LIST_MARKER_RE.sub("", line)
    return item != line and _LINK_RE.match(item) is not None and "?" not in _LINK_RE.sub("", item)


def _drop_source_list(placed: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """``placed`` without the source list an answer ends on.

    The list says where the answer came from, so the paragraph above it is the
    one the answer closes with (#1544). An answer that is nothing else stays.
    """
    end = len(placed)
    cited_end = None
    while end:
        lines = placed[end - 1][1].splitlines()
        label = _SOURCES_LABEL_RE.match(lines[0])
        rest = lines[0][label.end():] if label else ""
        labelled = label is not None and (
            not rest or (bool(label.group(1)) and _is_links_only(rest)))
        items = lines[1:] if labelled else lines
        if labelled and (items or rest or end < len(placed)):
            if not all(_is_links_only(line) or _is_cited(line) for line in items):
                break
            cited_end = end - 1
            break
        if all(_is_links_only(line) for line in items):
            cited_end = end - 1
        elif not all(_is_links_only(line) or _is_cited(line) for line in items):
            break
        end -= 1
    return placed[:cited_end] if cited_end else placed


def prose_paragraphs(text: str) -> list[str]:
    """The paragraphs of ``text`` that are the model's own prose, in order.

    Fenced blocks and ``>`` quoted lines are dropped, each acting as a
    paragraph break, so neither a quoted message nor a code sample is one of
    them. An unclosed fence runs to the end.
    """
    return [paragraph for _, paragraph in _placed_paragraphs(text)]


def final_paragraph(text: str) -> str:
    """The last of ``prose_paragraphs(text)``, or ``""``."""
    paragraphs = prose_paragraphs(text)
    return paragraphs[-1] if paragraphs else ""


# A sentence ends at `.`, `!` or `?`, plus any closing quote or bracket.
_SENTENCE_BREAK_RE = re.compile(r"[.!?][\"'\u201d\u2019)\]]*\s+")
_TRAILING_CLOSERS = "*_\"'\u201d\u2019)] \t"
_HEADING_RE = re.compile(r"^#{1,6}\s")
_TRAILING_ASIDE_RE = re.compile(r"\s*\([^()]*\)$")


def _introduces_what_follows(paragraph: str, approval_questions: bool = True) -> bool:
    """Whether ``paragraph`` ends on a request that the text after it serves.

    The paragraph's last sentence has to end in ``?`` or ``:`` and open with
    the request, or carry it straight after a comma, semicolon or dash ("Before
    I send it, please confirm:"). A phrase in the middle of a sentence, quoted
    or not, is the answer talking about confirmations, and so is a heading.
    """
    if _HEADING_RE.match(paragraph):
        return False
    text = _INLINE_CODE_RE.sub(" ", paragraph).strip()
    text = _TRAILING_ASIDE_RE.sub("", text).rstrip(_TRAILING_CLOSERS)
    if not text.endswith(("?", ":")):
        return False
    last_sentence = _SENTENCE_BREAK_RE.split(text)[-1].lstrip("*_ \t")
    for match in CONFIRMATION_PATTERN.finditer(last_sentence):
        before = last_sentence[:match.start()].rstrip()
        if not before or before[-1] in ",;\u2013\u2014-":
            return True
    if not approval_questions or not text.endswith("?") or _BOLD_LINE_RE.match(paragraph):
        return False
    return _is_approval_question(last_sentence) and bool(_POINTS_AHEAD_RE.search(last_sentence))


# An approval question in the model's own words (#1317): an opener, at the
# sentence's start or after a clause break, followed directly by the action
# ("Shall I send", "Want me to go ahead and post", "Send this").
_APPROVAL_ACTIONS = (
    r"(?:send|post|publish|delete|remove|buy|purchase|pay|submit|proceed|"
    r"book|forward|transfer|cancel)"
)
_APPROVAL_QUESTION_RE = re.compile(
    r"(?:^|[,;\u2013\u2014]\s*|\s-\s*)(?:"
    r"(?:(?:shall|should) I|(?:do|would) you (?:want|like) me to|want me to)"
    rf"\s+(?:go ahead and\s+)?(?:{_APPROVAL_ACTIONS}|go ahead)\b"
    rf"|(?:send|post) (?:this|it)\b|go ahead\b"
    r")",
    re.IGNORECASE,
)
# What sends the classifier a question the rule did not settle: wider than the
# rule's verbs, since a model reads the question rather than its first words.
_CANDIDATE_ACTION_RE = re.compile(
    rf"\b(?:{_APPROVAL_ACTIONS}|go ahead|reply|share|email|message|text|order|invite|"
    r"clear|empty|overwrite|archive)\b",
    re.IGNORECASE,
)
# An earlier paragraph introduces what follows only when it points at it.
_POINTS_AHEAD_RE = re.compile(r"\b(?:this|these|the following|below)\b", re.IGNORECASE)
_BOLD_LINE_RE = re.compile(r"^\s*(\*\*|__).+\1\s*$", re.DOTALL)
# An offer, whatever its verb ("Want me to file both?"): where a question
# starts, so that "How many should I plan for?" is not one (#1544).
_OFFER_RE = re.compile(
    r"(?:^|[,;:\u2013\u2014]\s*|\s-\s*)(?:(?:or|and|so|also|then)[,\s]\s*)?"
    r"(?:(?:shall|should) I|(?:do|would) you (?:want|like) me to|want me to)\b",
    re.IGNORECASE,
)


def _is_approval_question(sentence: str) -> bool:
    return bool(_APPROVAL_QUESTION_RE.search(sentence))


def _closing_question(paragraph: str) -> str | None:
    """The paragraph's last sentence when it is a question, else None."""
    if _HEADING_RE.match(paragraph):
        return None
    text = _INLINE_CODE_RE.sub(" ", paragraph).strip()
    text = _TRAILING_ASIDE_RE.sub("", text).rstrip(_TRAILING_CLOSERS)
    if not text.endswith("?"):
        return None
    return _SENTENCE_BREAK_RE.split(text)[-1].lstrip("*_ \t")


def _question_sentences(paragraph: str) -> list[str]:
    """Every sentence of the paragraph that is a question, in order."""
    if _HEADING_RE.match(paragraph):
        return []
    text = _INLINE_CODE_RE.sub(" ", paragraph).strip()
    text = _TRAILING_ASIDE_RE.sub("", text).rstrip(_TRAILING_CLOSERS)
    # Cut after each terminator rather than splitting on the break, which
    # would drop the `?` that marks a sentence as a question.
    sentences = []
    start = 0
    for match in _SENTENCE_BREAK_RE.finditer(text):
        sentences.append(text[start:match.start() + 1])
        start = match.end()
    sentences.append(text[start:])
    questions = []
    for sentence in sentences:
        sentence = sentence.rstrip(_TRAILING_CLOSERS).lstrip("*_ \t")
        if sentence.endswith("?"):
            questions.append(sentence)
    return questions


def asks_for_confirmation(result: str, *, approval_questions: bool = True) -> bool:
    """Whether an answer asks the user to approve something.

    The final paragraph asks when it carries a request anywhere, with inline
    code removed, or closes on an approval question ("Shall I send this?",
    #1317): an answer that explains the confirmation card, or quotes
    "Please confirm" from somewhere, is not itself a question (#625, a web
    answer about confirmations that was parked as one). An earlier paragraph
    asks when it ends on the request and so introduces what follows, a draft
    or a list put up for approval (#634); an approval question there must
    point at it ("this", "below"), since a draft can quote someone else's.
    Every earlier paragraph is tried, since the draft under a request can hold
    its own questions and headings. ``approval_questions=False`` is the phrase
    rule alone, for work nobody typed.
    """
    return _asking_index(_closing_paragraphs(result), approval_questions) is not None


def _placed_closing(result: str) -> list[tuple[int, str]]:
    return _drop_source_list(_placed_paragraphs(result))


def _closing_paragraphs(result: str) -> list[str]:
    return [paragraph for _, paragraph in _placed_closing(result)]


def _candidate_question(paragraph: str, offers: bool = True) -> str | None:
    """The first question of ``paragraph`` the classifier should judge."""
    for question in _question_sentences(paragraph):
        if _CANDIDATE_ACTION_RE.search(question) or (offers and _OFFER_RE.search(question)):
            return question
    return None


def _asking_index(paragraphs: list[str], approval_questions: bool = True) -> int | None:
    """Which paragraph `asks_for_confirmation` decides on, or None."""
    if not paragraphs:
        return None
    last = len(paragraphs) - 1
    if CONFIRMATION_PATTERN.search(_INLINE_CODE_RE.sub(" ", paragraphs[last])):
        return last
    question = _closing_question(paragraphs[last])
    if approval_questions and question is not None and _is_approval_question(question):
        return last
    for i, paragraph in enumerate(paragraphs[:last]):
        if _introduces_what_follows(paragraph, approval_questions):
            return i
    return None


def _placed_asking(result: str) -> tuple[int, str] | None:
    placed = _placed_closing(result)
    paragraphs = [paragraph for _, paragraph in placed]
    asking = _asking_index(paragraphs)
    if asking is not None:
        return placed[asking]
    for start, paragraph in placed[-2:]:
        if _candidate_question(paragraph) is not None:
            return start, paragraph
    return None


def asking_paragraph(result: str) -> str | None:
    """The paragraph of a parked answer that asks, for a view that cannot show
    the whole answer (#1526): the one the rule parks on, else the one holding
    the question the classifier was given. None for an answer that parked on a
    declared ask and asks nothing in words.
    """
    found = _placed_asking(result)
    return found[1] if found else None


def _placed_request(result: str) -> tuple[int, str] | None:
    """The paragraph `asking_part` starts at, with its offset."""
    found = _placed_asking(result)
    if found is not None:
        return found
    return next((p for p in reversed(_placed_closing(result)[-2:])
                 if _question_sentences(p[1])), None)


_CITED_LABEL_RE = re.compile(r"[\s#*_]*sources?\b", re.IGNORECASE)
_ASKS_ABOUT_A_LIST_RE = re.compile(
    r"\b(?:sources?|references?|links?|urls?|feeds?|pages?|sites?|below|following)\b",
    re.IGNORECASE,
)


def source_list_start(result: str, action: str | None = None) -> int | None:
    """Where the source list directly under the request starts, or None.

    Stricter than `_drop_source_list`: what this names leaves the text a user
    approves. So the list has a "Sources" label, nothing stands between it and
    the request or after it (either could be a draft, with a list of its own),
    and neither the request nor its declared ``action`` is about a list.
    """
    found = _placed_request(result)
    placed = _placed_paragraphs(result)
    dropped = placed[len(_drop_source_list(placed)):]
    if found is None or not dropped or not _CITED_LABEL_RE.match(dropped[0][1]):
        return None
    start, paragraph = found
    if (paragraph.rstrip(_TRAILING_CLOSERS).endswith(":")
            or _ASKS_ABOUT_A_LIST_RE.search(f"{paragraph} {action or ''}")):
        return None
    listed = " ".join([paragraph, *(p for _, p in dropped)])
    return dropped[0][0] if result[start:].split() == listed.split() else None


def asking_span(result: str, action: str | None = None) -> tuple[int, int] | None:
    """Where `asking_part` starts and ends in ``result``."""
    found = _placed_request(result)
    if found is None:
        return None
    end = source_list_start(result, action)
    if end is None:
        return found[0], len(result)
    return found[0], len(result[:end].rstrip())


def asking_part(result: str, action: str | None = None) -> str | None:
    """The end of a parked answer from its `asking_paragraph` on: the request
    and whatever is put up under it, less a `source_list_start` list. What
    comes before is the answer proper. A declared ask can name its action
    nowhere in the words ("Okay to go ahead with these?"), so any question near
    the end will do. None for an answer that ends on no question.
    """
    span = asking_span(result, action)
    return result[span[0]:span[1]] if span else None


# What a yes covers here is a text, a list or a command itself, and naming it
# ("Send the mail to Bob") does not say what is in it.
_TEXT_IS_APPROVED_RE = re.compile(
    r"\b(?:send|post|publish|submit|shar|forward|repl(?:y|i)|e-?mail|messag|text|draft|"
    r"writ|tell|answer|respond|notif(?:y|i)|invit|comment|upload|edit|"
    r"command|script)(?:e|s|es|ed|ing)?\b|\b(?:changes|wording)\b",
    re.IGNORECASE,
)
_POINTS_BACK_RE = re.compile(
    r"\b(?:this|these|that|those|it|its|them|they|ones?|both|all|above)\b", re.IGNORECASE)
_SEVERAL_RE = re.compile(r"\b(?:these|those|them|ones|both|all|each)\b", re.IGNORECASE)
_NAMES_ACTION_RE = re.compile(
    _OFFER_RE.pattern + r"\s+(?:go ahead and\s+)?(?!proceed\b|go ahead\b)\w", re.IGNORECASE)


def relies_on_text_above(result: str, action: str | None = None) -> bool:
    """Whether `asking_part` may leave out what a yes would be for.

    "Shall I send this?" under a draft is approved for the draft, so a view that
    shows only the request would hide it. False only for a request that names
    its action in words this module knows and points at nothing, and for a
    declared ``action`` like that where the answer asks nothing in words.
    Everything else is True, which costs a longer text.
    """
    found = _placed_request(result)
    start, paragraph = found or (len(result), "")
    if not result[:start].strip():
        return False
    if any(_candidate_question(earlier) for earlier in prose_paragraphs(result[:start])):
        return True
    said = f"{paragraph} {action or ''}"
    if (paragraph.rstrip(_TRAILING_CLOSERS).endswith(":") and result[start:].strip() != paragraph
            and not re.search(r"\babove\b", said, re.IGNORECASE)):
        return False
    if _TEXT_IS_APPROVED_RE.search(said) or _POINTS_BACK_RE.search(said):
        return True
    if found is None:
        return action is None
    questions = _question_sentences(paragraph)
    return not questions or not all(_NAMES_ACTION_RE.search(q) for q in questions)


def may_mean_the_list(result: str, action: str | None = None) -> bool:
    """Whether the request points at several things ("Shall I save these?"), so
    that a source list under it can be what it is about."""
    found = _placed_request(result)
    return found is not None and _SEVERAL_RE.search(f"{found[1]} {action or ''}") is not None


def approval_question_candidate(result: str, *, offers: bool = True) -> str | None:
    """The end of an answer the confirmation classifier should judge, or None.

    Only an answer the rule leaves undecided with a question naming an action
    anywhere in its last two paragraphs ("Ready for me to send it?", or "Should
    I delete all five?" with an aside after it), or one that offers to do
    something whatever the verb ("Want me to file both?", #1544); every other
    answer is settled with no model call. ``offers=False`` leaves that second
    kind out, for an answer a park would keep from the people it is for.
    """
    paragraphs = _closing_paragraphs(result)
    if not paragraphs or asks_for_confirmation(result):
        return None
    for paragraph in paragraphs[-2:]:
        question = _candidate_question(paragraph, offers)
        if question is not None:
            return _classifier_window(paragraphs, question)
    return None


def is_offer(result: str) -> bool:
    """Whether all an answer asks at its end is an offer ("Want me to email it
    to Bob too?"), with no verb the rule itself takes for a request to approve.
    """
    questions = [question for paragraph in _closing_paragraphs(result)[-2:]
                 for question in _question_sentences(paragraph)
                 if _CANDIDATE_ACTION_RE.search(question) or _OFFER_RE.search(question)]
    return bool(questions) and all(
        _OFFER_RE.search(question) and not _is_approval_question(question)
        for question in questions)


def _classifier_window(paragraphs: list[str], question: str) -> str:
    """The answer's capped end, with the question that chose it kept in view.

    A question ending the second-to-last paragraph can sit further back than the
    cap when the last paragraph is long, and the classifier would then judge an
    answer without the question that made it a candidate.
    """
    text = "\n\n".join(paragraphs)
    tail = text[-_CONFIRMATION_CLASSIFIER_CHARS:]
    if question in tail:
        return tail
    lead = question[:_CONFIRMATION_CLASSIFIER_CHARS // 3]
    gap = "\n\n[...]\n\n"
    return lead + gap + text[-(_CONFIRMATION_CLASSIFIER_CHARS - len(lead) - len(gap)):]
