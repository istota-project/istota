"""The languages Debian trixie packages for Tesseract, and fakes that hold them.

`CODES` is what `tesseract --list-langs` names with every `tesseract-ocr-*`
package but the `script-*` ones, taken from the archive's file lists on 2026-12-27.
"""

from __future__ import annotations

from istota.i18n import document_languages

CODES = tuple("""
    afr amh ara asm aze aze_cyrl bel ben bod bos bre bul cat ceb ces chi_sim chi_sim_vert
    chi_tra chi_tra_vert chr cos cym dan deu div dzo ell eng enm epo est eus fao fas fil fin fra
    frk frm fry gla gle glg grc guj hat heb hin hrv hun hye iku ind isl ita ita_old jav jpn
    jpn_vert kan kat kat_old kaz khm kir kmr kor kor_vert lao lat lav lit ltz mal mar mkd mlt
    mon mri msa mya nep nld nor oci ori osd pan pol por pus que ron rus san sin slk slv snd spa
    spa_old sqi srp srp_latn sun swa swe syr tam tat tel tgk tha tir ton tur uig ukr urd uzb
    uzb_cyrl vie yid yor
""".split())


def listing(*codes: str) -> str:
    """What `tesseract --list-langs` prints."""
    return "\n".join((f'List of available languages in "/packs/" ({len(codes)}):', *codes, ""))


def install(monkeypatch, *codes: str) -> document_languages.Installed:
    """Have `installed` answer ``codes``, or every one of Debian's."""
    found = document_languages.Installed.of(codes or CODES)
    monkeypatch.setattr(document_languages, "installed", lambda: found)
    return found


def missing(monkeypatch) -> None:
    """A server whose Tesseract is not there."""
    monkeypatch.setattr(document_languages, "installed", lambda: None)
