"""Unit conversion helpers + reference-range / flag computation.

All storage is metric. The display layer reads ``display_units`` from
``health_settings`` and renders values in the user's preferred system.

The conversion table is intentionally short — it covers the common
cross-lab unit clashes the spec calls out (glucose, cholesterol, LDL, HDL,
triglycerides, creatinine, hemoglobin) plus stat-level unit toggles.
Anything we can't convert safely stays as-is.
"""

from __future__ import annotations

import math
import re
from typing import Iterable


# (from_unit, to_unit) -> multiplier on the source value
_CONVERSIONS: dict[tuple[str, str], float] = {
    # weight
    ("kg", "lb"): 2.2046226218,
    ("lb", "kg"): 1.0 / 2.2046226218,
    # length
    ("cm", "in"): 1.0 / 2.54,
    ("in", "cm"): 2.54,
    # cholesterol / LDL / HDL / triglycerides
    # (the SI-vs-conventional split is sometimes 38.67 for cholesterol and
    # 88.57 for triglycerides; ask once, convert once.)
    ("mg/dL", "mmol/L_chol"): 1.0 / 38.67,
    ("mmol/L_chol", "mg/dL"): 38.67,
    ("mg/dL", "mmol/L_tg"): 1.0 / 88.57,
    ("mmol/L_tg", "mg/dL"): 88.57,
    # glucose
    ("mg/dL", "mmol/L_glucose"): 1.0 / 18.0182,
    ("mmol/L_glucose", "mg/dL"): 18.0182,
    # creatinine
    ("mg/dL", "umol/L_creat"): 88.4,
    ("umol/L_creat", "mg/dL"): 1.0 / 88.4,
    # hemoglobin
    ("g/dL", "g/L"): 10.0,
    ("g/L", "g/dL"): 0.1,
}


# Biomarker -> (mg/dL <-> mmol/L tag). When a unit-pair conversion is
# requested between mg/dL and mmol/L, we need to know which constant applies.
_MGDL_MMOL_TAG: dict[str, str] = {
    "Cholesterol_Total": "mmol/L_chol",
    "LDL": "mmol/L_chol",
    "HDL": "mmol/L_chol",
    "Non_HDL_Cholesterol": "mmol/L_chol",
    "VLDL": "mmol/L_chol",
    "Triglycerides": "mmol/L_tg",
    "Glucose": "mmol/L_glucose",
}

# The same for a lab's plain umol/L.
_MGDL_UMOL_TAG: dict[str, str] = {
    "Creatinine": "umol/L_creat",
}

# For a monovalent ion one mEq/L is one mmol/L.
_MEQ_IS_MMOL = frozenset({"Sodium", "Potassium", "Chloride", "CO2"})

# Spellings labs print for the same unit, by normalised form (see `_unit_key`).
# Numerically equal units are one unit here: 10^9/L is 10^3/uL, ug/L is ng/mL.
_UNIT_SPELLINGS: dict[str, str] = {
    **dict.fromkeys(
        ("k/ul", "x10e3/ul", "x10^3/ul", "10e3/ul", "10*3/ul", "thou/ul",
         "thousand/ul", "10^9/l", "x10^9/l", "10e9/l", "x10e9/l", "/nl"),
        "10^3/ul",
    ),
    **dict.fromkeys(
        ("m/ul", "x10e6/ul", "x10^6/ul", "10e6/ul", "10*6/ul", "mill/ul",
         "million/ul", "10^12/l", "x10^12/l", "10e12/l", "x10e12/l"),
        "10^6/ul",
    ),
    "iu/l": "u/l",
    "uiu/ml": "miu/l",
    "mu/l": "miu/l",
    "ug/l": "ng/ml",
    "ng/l": "pg/ml",
    "ml/min/1.73m2": "ml/min/1.73m^2",
    "ml/min/1.73": "ml/min/1.73m^2",
    "mm/h": "mm/hr",
    "%oftotalhgb": "%",
}

_SUPERSCRIPTS = str.maketrans({"\u00b2": "^2", "\u00b3": "^3", "\u2076": "^6", "\u2079": "^9"})
_CALC_SUFFIX = re.compile(r"\(calc(?:ulated)?\)$")


def _unit_key(unit: str | None) -> str:
    s = (unit or "").strip().lower().replace(" ", "")
    s = s.replace("\u00b5", "u").replace("\u03bc", "u").replace("mcg", "ug")
    s = s.replace("\u00b9\u00b2", "^12").translate(_SUPERSCRIPTS)
    s = _CALC_SUFFIX.sub("", s)
    return _UNIT_SPELLINGS.get(s, s)


def same_unit(a: str | None, b: str | None) -> bool:
    """Whether two printed units name the same unit (``µmol/L`` and ``umol/L``, ``K/uL`` and ``10^3/uL``)."""
    return _unit_key(a) == _unit_key(b)


def common_unit(units: Iterable[str | None]) -> str | None:
    """The first non-blank unit when every non-blank one is the same unit, else None."""
    first = None
    for unit in units:
        if not (unit or "").strip():
            continue
        if first is None:
            first = unit
        elif not same_unit(first, unit):
            return None
    return first


def finite_float(raw) -> float:
    """``float(raw)``, refusing NaN and infinity with ``ValueError``.

    Every health value a person or a model typed is parsed through this
    (ISSUE-1182). SQLite stores a NaN as NULL, which a ``REAL NOT NULL``
    column refuses, and an infinity is stored but cannot be rendered as JSON,
    so every later response carrying the row fails.
    """
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {raw!r}")
    return value


_CONVERSIONS_BY_KEY = {(_unit_key(a), _unit_key(b)): m for (a, b), m in _CONVERSIONS.items()}


def f_to_c(f: float) -> float:
    return (f - 32.0) * 5.0 / 9.0


def c_to_f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


def convert_temperature(value: float, from_unit: str, to_unit: str) -> float | None:
    fu, tu = from_unit.strip(), to_unit.strip()
    if fu == tu:
        return value
    if fu in ("C", "°C") and tu in ("F", "°F"):
        return c_to_f(value)
    if fu in ("F", "°F") and tu in ("C", "°C"):
        return f_to_c(value)
    return None


def convert_biomarker_value(
    biomarker_name: str, value: float, from_unit: str, to_unit: str,
) -> float | None:
    """Convert a biomarker value between commonly-clashing units.

    Units are compared as printed by a lab, case and spelling aside
    (:func:`same_unit`). Returns ``None`` when conversion isn't safe — the
    caller should skip the point and surface a unit-mismatch warning rather
    than coerce.
    """
    fu, tu = _unit_key(from_unit), _unit_key(to_unit)
    if fu == tu:
        return value
    if biomarker_name in _MEQ_IS_MMOL and {fu, tu} == {"meq/l", "mmol/l"}:
        return value
    # mmol/L and umol/L are ambiguous without the biomarker context.
    for plain, tags in (("mmol/l", _MGDL_MMOL_TAG), ("umol/l", _MGDL_UMOL_TAG)):
        tag = tags.get(biomarker_name)
        if fu == "mg/dl" and tu == plain:
            return None if tag is None else value * _CONVERSIONS[("mg/dL", tag)]
        if fu == plain and tu == "mg/dl":
            return None if tag is None else value * _CONVERSIONS[(tag, "mg/dL")]
    mult = _CONVERSIONS_BY_KEY.get((fu, tu))
    if mult is None:
        return None
    return value * mult


def flag_biomarker(
    ref,
    sex: str | None,
    value: float,
    unit: str | None,
    *,
    lab_low: float | None = None,
    lab_high: float | None = None,
    lab_flag: str | None = None,
) -> str | None:
    """The flag for one value, against ranges in the value's own unit.

    The one flagging rule for the panel save and the CSV import, which had
    drifted apart. The skill's ``add-biomarker`` stores the flag it is given. The canonical range applies only where the value's
    unit is, or converts to, ``ref.default_unit``; a value in mmol/L was
    judged against mg/dL numbers until ISSUE-1180. Each bound then falls back
    to the lab-printed one, which is in the value's unit already. The widest
    canonical range applies only when the sex picks none and the lab printed
    none.
    """
    canonical_low = canonical_high = None
    if ref is not None:
        canonical_low, canonical_high = pick_canonical_range(ref, sex)
        if (canonical_low, canonical_high, lab_low, lab_high) == (None, None, None, None):
            canonical_low, canonical_high = widest_canonical_range(ref)
        canonical_low, canonical_high = range_in_unit(ref, canonical_low, canonical_high, unit)
    low = canonical_low if canonical_low is not None else lab_low
    high = canonical_high if canonical_high is not None else lab_high
    return compute_flag(value, low=low, high=high, lab_flag=lab_flag)


def range_in_unit(ref, low, high, unit, *, rounded: bool = False) -> tuple[float | None, float | None]:
    """``(low, high)`` from ``ref.default_unit`` into ``unit``; a blank unit is taken as the default.

    ``rounded`` is for a range shown to a person: a converted bound is cut to
    three significant figures, so 99 mg/dL reads 5.49 mmol/L rather than
    5.494444506110488. Flags compare against the unrounded bound.
    """
    default_unit = getattr(ref, "default_unit", "") or ""
    if not _unit_key(default_unit) or not _unit_key(unit):
        return low, high
    out: list[float | None] = []
    for bound in (low, high):
        if bound is None:
            out.append(None)
            continue
        converted = convert_biomarker_value(ref.name, bound, default_unit, unit)
        if converted is None:
            return None, None
        if rounded and converted != bound and converted != 0:
            converted = round(converted, 2 - math.floor(math.log10(abs(converted))))
        out.append(converted)
    return out[0], out[1]


def compute_flag(
    value: float,
    *,
    low: float | None,
    high: float | None,
    lab_flag: str | None = None,
) -> str | None:
    """Compute a flag against a given range.

    ``H`` for above range, ``L`` for below. ``C`` (critical) is only ever
    respected from the lab — we never auto-promote. Missing range bounds
    are treated as open-ended.
    """
    if lab_flag and lab_flag.upper() == "C":
        return "C"
    if high is not None and value > high:
        return "H"
    if low is not None and value < low:
        return "L"
    return None


def widest_canonical_range(ref) -> tuple[float | None, float | None]:
    """Sex-agnostic display range — useful when the user's sex isn't set.

    Returns the widest plausible bounds across both sex-specific ranges and
    the unisex range. Distinct from :func:`pick_canonical_range`, which is
    used for flag computation and stays strict.
    """
    lows = [
        v for v in (
            getattr(ref, "ref_range_low", None),
            getattr(ref, "ref_range_low_m", None),
            getattr(ref, "ref_range_low_f", None),
        )
        if v is not None
    ]
    highs = [
        v for v in (
            getattr(ref, "ref_range_high", None),
            getattr(ref, "ref_range_high_m", None),
            getattr(ref, "ref_range_high_f", None),
        )
        if v is not None
    ]
    return (min(lows) if lows else None, max(highs) if highs else None)


def pick_canonical_range(
    ref,
    sex: str | None,
) -> tuple[float | None, float | None]:
    """Choose the sex-specific range when applicable, fall back to the
    general (unisex) range otherwise.

    ``ref`` is a :class:`BiomarkerRef` (or duck-typed dict-like with the same
    attributes); we read attributes directly so this works for both.
    """
    s = (sex or "").upper()
    if s == "M":
        low = getattr(ref, "ref_range_low_m", None) or ref.ref_range_low
        high = getattr(ref, "ref_range_high_m", None) or ref.ref_range_high
        return low, high
    if s == "F":
        low = getattr(ref, "ref_range_low_f", None) or ref.ref_range_low
        high = getattr(ref, "ref_range_high_f", None) or ref.ref_range_high
        return low, high
    return ref.ref_range_low, ref.ref_range_high


def compute_bmi(weight_kg: float, height_cm: float) -> float | None:
    if height_cm <= 0 or weight_kg <= 0:
        return None
    h = height_cm / 100.0
    return round(weight_kg / (h * h), 2)


def all_units_agree(units: Iterable[str]) -> bool:
    """True when every unit in the iterable is the same non-empty string."""
    seen: set[str] = set()
    for u in units:
        if not u:
            continue
        seen.add(u.strip())
        if len(seen) > 1:
            return False
    return len(seen) == 1
