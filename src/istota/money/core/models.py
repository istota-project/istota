"""Dataclasses for accounting domain objects."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal


# =============================================================================
# Monarch Money configuration
# =============================================================================


@dataclass
class MonarchCredentials:
    """Credentials for Monarch Money API authentication.

    Monarch's API enforces Django CSRF on `/graphql`, so every request needs
    session cookies plus a matching `X-Csrftoken` header. The cookie pair is
    the only durable credential — paste once from browser DevTools and it
    lasts months on a trusted-device login.

    Programmatic email/password login is handled separately by
    ``MonarchClient.login_with_credentials`` and only ever produces these
    cookies; the plaintext credentials are never stored.
    """
    session_id: str | None = None
    csrftoken: str | None = None


@dataclass
class MonarchSyncSettings:
    """Settings for Monarch Money sync behavior."""
    lookback_days: int = 30
    default_account: str = "Assets:Bank:Checking"
    recategorize_account: str = "Expenses:Personal-Expense"


@dataclass
class MonarchTagFilters:
    """Tag-based transaction filtering."""
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)


@dataclass
class MonarchProfile:
    """Per-ledger Monarch sync profile."""
    name: str
    ledger: str  # ledger name from [[ledgers]]
    sync: MonarchSyncSettings
    accounts: dict[str, str]
    categories: dict[str, str]
    tags: MonarchTagFilters


@dataclass
class MonarchConfig:
    """Complete Monarch Money configuration from ACCOUNTING.md."""
    credentials: MonarchCredentials
    sync: MonarchSyncSettings
    accounts: dict[str, str]  # Monarch account name -> beancount account
    categories: dict[str, str]  # Monarch category -> beancount account (overrides)
    tags: MonarchTagFilters
    profiles: list[MonarchProfile] = field(default_factory=list)


# =============================================================================
# Wash sale analysis
# =============================================================================


@dataclass
class SaleTransaction:
    """Represents a sale transaction for wash sale analysis.

    ``acquired`` is when the sold lot was first bought, which orders same-day
    sales (26 CFR 1.1091-1(b)). ``excluded_lots`` are the purchase lots this
    sale's own transaction disposes of, traced back through transfers: those
    shares are sold, so they cannot be the replacement (#1051).
    """
    date: date
    account: str
    symbol: str
    units: float
    proceeds: float
    cost_basis: float
    gain_loss: float
    acquired: date | None = None
    excluded_lots: frozenset = field(default_factory=frozenset)


@dataclass
class PurchaseTransaction:
    """Represents a purchase transaction for wash sale analysis.

    ``lot`` is ``(account, symbol, cost per unit, lot date)``, the lot the
    purchase created, compared against a sale's ``excluded_lots``.
    """
    date: date
    account: str
    symbol: str
    units: float
    cost: float
    lot: tuple | None = None


# =============================================================================
# Invoicing
# =============================================================================


@dataclass
class CompanyConfig:
    name: str
    address: str = ""
    email: str = ""
    payment_instructions: str = ""
    logo: str = ""  # path relative to accounting_path
    key: str = ""  # entity key, e.g. "personal", "llc"
    ar_account: str = ""  # per-entity A/R override
    bank_account: str = ""  # per-entity bank account override
    currency: str = ""  # per-entity currency override
    payment_detection_enabled: bool = False
    payment_detection_ledger: str = ""
    payment_detection_income_account: str = ""
    # Tax identity (core/vat.py). `number_pattern` names the invoice number
    # series, `business_start` dates the first year's exemption pro rata.
    jurisdiction: str = ""  # "", "US" or "PL"
    tax_id: str = ""  # the NIP for PL
    vat_id: str = ""  # VAT-UE, e.g. PL5260000005
    vat_status: str = ""  # "registered" | "exempt_subjective"
    exemption_basis: str = ""  # "" prints vat.DEFAULT_EXEMPTION_BASIS
    number_pattern: str = ""
    bank_iban: str = ""
    bank_swift: str = ""
    business_start: str = ""  # YYYY-MM-DD
    vat_account: str = ""  # "" books VAT to vat.DEFAULT_VAT_ACCOUNT


@dataclass
class ClientConfig:
    key: str
    name: str
    address: str = ""
    email: str = ""
    terms: int | str = 30
    ar_account: str = ""
    entity: str = ""  # default entity for this client
    schedule: str = "on-demand"
    schedule_day: int = 1
    reminder_days: int = 3
    notifications: str = ""
    days_until_overdue: int = 0
    ledger_posting: bool = True  # post income to ledger on payment
    bundles: list[dict] = field(default_factory=list)
    separate: list[str] = field(default_factory=list)
    country: str = ""  # ISO 3166 alpha-2
    tax_id: str = ""
    vat_id: str = ""
    is_business: bool = True
    currency: str = ""  # billed in; "" is the entity's currency
    vat_treatment: str = ""  # "" is automatic, else a rate code forced on every line
    invoice_language: str = "en"  # "en" | "pl" | "pl-en"


@dataclass
class ServiceConfig:
    key: str
    display_name: str
    rate: float
    type: str = "hours"  # "hours" | "days" | "flat" | "other"
    income_account: str = ""
    vat_rate: str = ""  # a registered seller's domestic rate; "" is 23
    unit: str = ""  # "" follows the type (vat.service_unit)
    pkwiu: str = ""
    ryczalt_rate: str = ""


@dataclass
class InvoicingConfig:
    accounting_path: str
    invoice_output: str
    next_invoice_number: int
    company: CompanyConfig
    clients: dict[str, ClientConfig]
    services: dict[str, ServiceConfig]
    default_ar_account: str = "Assets:Accounts-Receivable"
    default_bank_account: str = "Assets:Bank:Checking"
    currency: str = "USD"
    companies: dict[str, CompanyConfig] = field(default_factory=dict)
    default_entity: str = "default"
    notifications: str = ""
    days_until_overdue: int = 0


@dataclass
class WorkEntry:
    date: date
    client: str
    service: str
    qty: float | None = None
    amount: float | None = None
    discount: float = 0
    description: str = ""
    entity: str = ""
    # Always invoiced on its own, whatever the client's bundling rules say.
    separate: bool = False
    # The next three are read-only on an entry: they come from the entry's
    # active invoice line and that invoice's row, and are filled by the read.
    invoice: str = ""
    invoice_date: date | None = None
    paid_date: date | None = None
    id: int | None = None  # 1-based display index, recomputed on every load
    # Stable identity, stamped by every writer. The display index shifts
    # whenever anything is inserted before an entry, so programmatic callers
    # (the web UI) address entries by ``uid``. Empty until the backfill runs.
    uid: str = ""
    # Keys present in the TOML that the loader doesn't recognise, kept so a
    # hand-authored custom key survives an unrelated programmatic write.
    extra: dict = field(default_factory=dict)


@dataclass
class InvoiceRecord:
    """One row of ``money.db``'s ``invoices`` table, with the entries it covers.

    ``total`` is what the invoice billed when it was issued and never changes.
    ``income_lines`` is that total split by income account at issue, which a
    payment posts. ``entry_uids`` lists every entry the invoice covered,
    voided lines included. ``issued_lines`` is each entry's line as issued, by
    uid; an invoice issued before line snapshots has none. ``currency`` is
    the currency it was issued in, ``''`` on a row from before that was
    stored (``invoicing.invoice_currency`` resolves it). ``series_key`` and
    ``series_seq`` place the number in its entity's series
    (``core/number_series.py``); ``''`` and None for a legacy ``INV-`` number.
    """
    number: str
    client: str
    entity: str
    issue_date: date
    total: float
    status: str  # "open" | "paid" | "voided"
    group_name: str = ""
    paid_date: date | None = None
    voided_at: str | None = None
    was_paid: bool = False
    void_reason: str = ""
    replaced_by: list[str] = field(default_factory=list)
    pdf_path: str = ""
    manual: bool = False
    created_at: str = ""
    entry_uids: list[str] = field(default_factory=list)
    income_lines: dict[str, float] = field(default_factory=dict)
    issued_lines: dict[str, dict] = field(default_factory=dict)
    currency: str = ""
    tax_json: str = "{}"
    series_key: str = ""
    series_seq: int | None = None

    @property
    def tax(self) -> dict:
        """The tax snapshot frozen at issue (``core/vat.build_tax_snapshot``), ``{}`` for none.

        Parsed on each read and never leniently: a snapshot that does not
        parse raises rather than reading as an invoice without its legal content.
        """
        try:
            value = json.loads(self.tax_json or "{}")
        except ValueError as exc:
            raise ValueError(f"{self.number}: its tax snapshot is not valid JSON") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{self.number}: its tax snapshot is not an object")
        return value

    @property
    def charges_vat(self) -> bool:
        """Whether the invoice charged VAT, which makes its total gross; a correction's is negative."""
        return Decimal(self.tax.get("vat_total") or "0") != 0


@dataclass
class InvoiceLineItem:
    display_name: str
    description: str
    quantity: float
    rate: float
    discount: float
    amount: float


@dataclass
class Invoice:
    number: str
    date: date
    due_date: date | None
    client: ClientConfig
    company: CompanyConfig
    items: list[InvoiceLineItem]
    total: float
    currency: str  # resolve_currency's answer for the entity; no default, so none is forgotten
    group_name: str = ""
    tax: dict = field(default_factory=dict)  # the tax snapshot; a non-empty one is what prints


# =============================================================================
# Tax estimation
# =============================================================================


@dataclass
class EarnerInputs:
    """One spouse's year-to-date income inputs."""
    wages: float = 0                  # W-2 box 1, year to date
    ss_wages: float | None = None     # W-2 box 3, year to date; None means same as wages
    federal_withholding: float = 0    # W-2 box 2, year to date
    state_withholding: float = 0      # W-2 box 17, year to date
    w2_months: int = 12               # months the W-2 job lasts this year, 1-12
    se_income_ytd: float = 0          # net SE income, year to date


@dataclass
class TaxConfig:
    """Configuration for estimated quarterly tax calculations."""
    filing_status: str = "mfj"  # one of config_store.FILING_STATUSES
    tax_year: int = 2026
    # Two-letter state code, or "" for no state tax. "" is a real choice — the
    # nine states with no broad-based income tax, or a user who does not want a
    # state estimate — and the taxes page drops the state column entirely for
    # it rather than showing zeros. The default is "" so a fresh user picks
    # their own state rather than inheriting California.
    state: str = ""
    # Each spouse's W-2 and, for the spouse, entered SE income. Your own SE
    # income is never stored: it is the ledger's. The spouse counts only on a
    # joint return.
    you: EarnerInputs = field(default_factory=EarnerInputs)
    spouse: EarnerInputs = field(default_factory=EarnerInputs)
    # Estimated payments, joint (YTD, editable in UI)
    federal_estimated_paid: float = 0
    state_estimated_paid: float = 0
    # Options
    enable_qbi_deduction: bool = False
    # Account patterns for SE income from ledger
    se_income_accounts: list[str] = field(default_factory=lambda: ["Income:ScheduleC"])
    se_expense_accounts: list[str] = field(default_factory=lambda: ["Expenses:Business"])
    # Safe harbor: prior year total tax
    prior_year_federal_tax: float = 0
    prior_year_state_tax: float = 0
    # AGI on the prior year's return, which decides 100% or 110% of the tax
    # above. None is unknown, not zero: a real AGI can be 0 or negative.
    prior_year_agi: float | None = None
    # The prior year's state AGI, for a state whose own rule measures its
    # higher prior-year share on state AGI (California). None, as above, is
    # unknown; the federal AGI then stands in.
    prior_year_state_agi: float | None = None
    # Rate overrides for the configured (tax_year, state, filing_status).
    # None means "use the bundled data"; these are user corrections, not the
    # shipped values. Resolution order per field is override, then bundled,
    # then absent — and absent is a real state the caller must report rather
    # than compute a zero liability from.
    federal_brackets: list[list[float]] | None = None
    state_brackets: list[list[float]] | None = None
    federal_standard_deduction: float | None = None
    state_standard_deduction: float | None = None
    ss_wage_base: float | None = None
    ss_rate: float | None = None
    medicare_rate: float | None = None
    se_taxable_fraction: float | None = None


@dataclass
class QuarterlyTaxEstimate:
    """Result of a quarterly estimated tax calculation."""
    tax_year: int
    quarter: int
    filing_status: str
    w2_months: int
    annualization_months: int
    annualization_period_months: int
    se_income_through: str
    # Income
    se_income_ytd: float
    se_income_annualized: float
    w2_income: float
    w2_income_annualized: float
    # SE tax
    se_tax: float
    half_se_deduction: float
    additional_medicare_tax: float
    # Federal
    federal_agi: float
    federal_standard_deduction: float
    federal_taxable_income: float
    federal_tax: float
    qbi_deduction: float
    # State. The payment-side fields below (state_withholding,
    # state_estimated_paid, state_quarterly_amount) were always neutral, which
    # is what made the ca_-prefixed half of the pair incoherent rather than
    # merely dated.
    state_agi: float
    state_standard_deduction: float
    state_taxable_income: float
    state_tax: float
    # Credits / payments
    federal_withholding: float
    state_withholding: float
    federal_estimated_paid: float
    state_estimated_paid: float
    # Net due
    federal_total_liability: float
    state_total_liability: float
    federal_net_due: float
    state_net_due: float
    federal_required_remaining: float
    state_required_remaining: float
    federal_quarterly_amount: float
    state_quarterly_amount: float
    quarters_remaining: int
    # Jurisdiction. `state_available` False with a reason is distinct from a
    # zero liability: no state selected, a state that levies no income tax, and
    # a state we ship no brackets for all produce no state figures, and the
    # page must say which rather than render zeros.
    state: str = ""
    state_name: str = ""
    # Several flat states (Illinois, Indiana, Michigan) carry an exemption
    # instead of a standard deduction. Without it on the response the taxes
    # page shows a gap between AGI and taxable income with nothing explaining
    # it — for three of the ten bundled flat states.
    state_personal_exemption: float = 0.0
    # Which federal figure the state's tax starts from. On the response because
    # the page's explainers are wrong for a state that starts from federal
    # *taxable* income — where the QBI deduction is already inside the base.
    state_starts_from: str = ""
    state_available: bool = False
    state_unavailable_reason: str = ""
    # Provenance for the rates actually used, as plain dicts so the whole
    # estimate stays JSON-serializable by spreading `__dict__`. Keys: year,
    # requested_year, is_fallback, is_stale, overridden, source, source_url,
    # verified_on. `is_fallback` is what makes the old silent year fallback
    # visible; `state_rates` is None when there is no state to have rates.
    federal_rates: dict = field(default_factory=dict)
    state_rates: dict | None = None
    # The payroll figures actually used, so the page's explainers can quote
    # them instead of carrying their own copy — the SE-tax panel used to name
    # "$176,100" inline, which went stale the moment the wage base moved.
    ss_wage_base: float = 0.0
    se_taxable_fraction: float = 0.0
    # Each spouse's own figures, from `tax._earner_figures`: {"you": {...},
    # "spouse": {...} or None when the spouse is not counted}. Schedule SE is
    # per person, so the wage base left after each one's own W-2 is here.
    earners: dict = field(default_factory=dict)
    # Cumulative fraction of the state liability due by each quarter, so the
    # explainer can describe the schedule in force rather than California's.
    state_installment_schedule: list = field(default_factory=list)
    # The prior-year AGI the federal safe harbor was keyed on (None: not
    # entered, so 110% was assumed) and the federal multiplier used, None when
    # no prior-year federal tax is entered. The state's own shares are on
    # `state_required_annual_payment` and `state_safe_harbor`.
    prior_year_agi: float | None = None
    safe_harbor_multiplier: float | None = None
    # The status as the page prints it, and the federal 110% AGI threshold for
    # it, so neither page carries its own table ($75,000 MFS, $150,000 else).
    filing_status_label: str = ""
    safe_harbor_agi_threshold: float = 0.0
    # Form 1040-ES line 12c per jurisdiction, from `tax.required_annual_payment`:
    # amount, basis ("current_year" | "prior_year"), current_year (line 12a),
    # prior_year (line 12b, None when not applied), current_share, prior_share
    # (None when not applied) and prior_year_excluded (a state's high-income
    # exclusion removed a prior-year tax that was entered).
    federal_required_annual_payment: dict = field(default_factory=dict)
    state_required_annual_payment: dict = field(default_factory=dict)
    # The state's own safe-harbor rule as the page describes it, from
    # `tax._state_safe_harbor_view`; None when no state is computed. `bundled`
    # False means the federal rule was applied, with `omitted_reason` if any.
    state_safe_harbor: dict | None = None
