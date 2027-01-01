import { base } from '$app/paths';

// One class, not two. This module declared a byte-identical `AuthError` of its
// own and exported it, so `e instanceof AuthError` was `false` across the two
// modules — latent only because no file imported from both.
import { AuthError } from '$lib/api';
import { limitRequest, type RequestLimits } from '$lib/requestLimits';

/**
 * A non-OK response, carrying the status and the parsed error envelope.
 *
 * Callers that only render `.message` are unaffected; the work page needs
 * `.status` to tell a 409 conflict from an ordinary failure, and `.payload`
 * to show the current server-side row.
 */
class ApiError extends Error {
  status: number;
  payload: any;

  constructor(status: number, payload: any) {
    // A refusal that names a code in `error` words it for people in `detail`.
    super(
      (typeof payload?.detail === 'string' && payload.detail) ||
        payload?.error ||
        `API error: ${status}`,
    );
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

async function apiFetch<T>(
  path: string,
  init?: RequestInit,
  callerLimits: RequestLimits = {},
): Promise<T> {
  const limits = limitRequest(callerLimits);
  try {
    // `base` is istota's URL prefix (e.g. /istota). Money's routes live under /api/money.
    const resp = await fetch(`${base}/api/money${path}`, {
      ...init,
      credentials: 'same-origin',
      // As `lib/api.ts` has it: a stalled read would hold back its own retry.
      ...(limits.signal ? { signal: limits.signal, cache: 'no-store' } : {}),
    });
    if (resp.status === 401) throw new AuthError();
    if (!resp.ok) {
      let payload: any = null;
      try {
        payload = await resp.json();
      } catch {
        // Non-JSON error body — the status alone has to carry the message.
      }
      throw new ApiError(resp.status, payload);
    }
    // Awaited, so the limit covers the body too.
    return await resp.json();
  } finally {
    limits.release();
  }
}

export interface PositionRow {
  account: string;
  'sum(position)': string;
  /** The row in the ledger's operating currency, a decimal string; null when nothing in it converted. Present only when the ledger holds anything else. */
  converted?: string | null;
  /** Native amounts left out of `converted` for want of a rate or a cost. */
  unconverted?: string[];
}

export type AccountRow = PositionRow;

export interface AccountsResponse {
  status: string;
  accounts: AccountRow[];
  operating_currency?: string | null;
  /** The date balance-sheet accounts convert at; present when the conversion ran. */
  rate_date?: string;
  /** The unrealized currency translation, in ledger sign (a gain is negative); null when it lacks a rate, absent with no second currency. */
  translation?: string | null;
  translation_unavailable?: string[];
}

export interface TransactionRow {
  date: string;
  flag: string;
  payee: string;
  narration: string;
  account: string;
  position: string;
  /** Stable transaction id (beancount `id:` metadata). Empty for un-backfilled legacy rows. */
  id?: string;
  /** The stored imported transaction this entry was booked from, or null. */
  imported_id?: number | null;
  /** The invoice this entry's credit paid, or null. */
  paid_invoice?: string | null;
  /** The entry's beancount tags, without the `#`. */
  tags?: string[];
  /**
   * The entry has no income or expense posting. This is its one row, on the
   * account the money leaves where the entry has one.
   */
  transfer?: boolean;
}

export interface TransactionsResponse {
  status: string;
  transactions: TransactionRow[];
  total: number;
  page: number;
  per_page: number;
  /** No account is selected and the ledger's setting leaves transfers out. */
  transfers_hidden: boolean;
}

/**
 * Accounts with their figures. With `year`, balance-sheet accounts are their
 * balance at the year's end (today in the current year) and income and
 * expenses the year's total. `yearTotals` instead sums only the year's
 * postings and lists only accounts posted to that year.
 */
export async function getAccounts(opts?: {
  ledger?: string;
  year?: number;
  yearTotals?: boolean;
}): Promise<AccountsResponse> {
  const params = new URLSearchParams();
  if (opts?.ledger) params.set('ledger', opts.ledger);
  if (opts?.year) params.set('year', String(opts.year));
  if (opts?.yearTotals) params.set('year_totals', 'true');
  const qs = params.toString();
  return apiFetch<AccountsResponse>(`/accounts${qs ? '?' + qs : ''}`);
}

export async function getTransactions(opts?: {
  ledger?: string;
  /** A regular expression matched against the account name. */
  account?: string;
  /** One account name: that account and its sub-accounts only. */
  exact_account?: string;
  year?: number;
  filter?: string;
  page?: number;
  per_page?: number;
}): Promise<TransactionsResponse> {
  const params = new URLSearchParams();
  if (opts?.ledger) params.set('ledger', opts.ledger);
  if (opts?.account) params.set('account', opts.account);
  if (opts?.exact_account) params.set('exact_account', opts.exact_account);
  if (opts?.year) params.set('year', String(opts.year));
  if (opts?.filter) params.set('filter', opts.filter);
  if (opts?.page) params.set('page', String(opts.page));
  if (opts?.per_page) params.set('per_page', String(opts.per_page));
  const qs = params.toString();
  return apiFetch<TransactionsResponse>(`/transactions${qs ? '?' + qs : ''}`);
}

export interface ReportResponse {
  status: string;
  report_type: string;
  year: number;
  row_count: number;
  results: AccountRow[];
}

export interface CheckResponse {
  status: string;
  message: string;
  error_count: number;
  errors?: string[];
}

export async function getReport(
  type: string,
  opts?: { ledger?: string; year?: number },
): Promise<ReportResponse> {
  const params = new URLSearchParams();
  if (opts?.ledger) params.set('ledger', opts.ledger);
  if (opts?.year) params.set('year', String(opts.year));
  const qs = params.toString();
  return apiFetch<ReportResponse>(`/report/${type}${qs ? '?' + qs : ''}`);
}

export interface CashFlowRow extends PositionRow {
  year: string;
  month: string;
}

export interface CashFlowResponse {
  status: string;
  report_type: string;
  year: number;
  row_count: number;
  results: CashFlowRow[];
  operating_currency?: string | null;
}

export async function getCashFlow(opts?: {
  ledger?: string;
  year?: number;
}): Promise<CashFlowResponse> {
  const params = new URLSearchParams();
  if (opts?.ledger) params.set('ledger', opts.ledger);
  if (opts?.year) params.set('year', String(opts.year));
  const qs = params.toString();
  return apiFetch<CashFlowResponse>(`/report/cash-flow${qs ? '?' + qs : ''}`);
}

export async function checkLedger(opts?: { ledger?: string }): Promise<CheckResponse> {
  const params = new URLSearchParams();
  if (opts?.ledger) params.set('ledger', opts.ledger);
  const qs = params.toString();
  return apiFetch<CheckResponse>(`/check${qs ? '?' + qs : ''}`);
}

export interface PostingRow {
  account: string;
  position: string;
}

export interface PostingsResponse {
  status: string;
  postings: PostingRow[];
}

export async function getPostings(opts: {
  ledger?: string;
  date: string;
  payee: string;
  narration: string;
  account?: string;
  position?: string;
}): Promise<PostingsResponse> {
  const params = new URLSearchParams();
  if (opts.ledger) params.set('ledger', opts.ledger);
  params.set('date', opts.date);
  params.set('payee', opts.payee);
  params.set('narration', opts.narration);
  if (opts.account) params.set('account', opts.account);
  if (opts.position) params.set('position', opts.position);
  return apiFetch<PostingsResponse>(`/postings?${params.toString()}`);
}

export interface EntityRow {
  payment_detection_enabled: boolean;
  payment_detection_ledger: string;
  payment_detection_income_account: string;
  key: string;
  name: string;
  address: string;
  email: string;
  payment_instructions: string;
  logo: string;
  ar_account: string;
  bank_account: string;
  currency: string;
  /** `''`, `'US'` or `'PL'`. Only `'PL'` puts tax content on an invoice. */
  jurisdiction: string;
  /** The NIP for a PL entity. */
  tax_id: string;
  vat_id: string;
  /** `''`, `'registered'` or `'exempt_subjective'`. */
  vat_status: string;
  exemption_basis: string;
  number_pattern: string;
  bank_iban: string;
  bank_swift: string;
  /** `YYYY-MM-DD`, or `''`. */
  business_start: string;
  /** Where a VAT invoice's VAT books on payment; `''` is `Liabilities:VAT:Payable`. */
  vat_account: string;
}

export interface ServiceRow {
  key: string;
  display_name: string;
  rate: number;
  type: string;
  income_account: string;
  /** A registered PL seller's domestic rate: `'23'`, `'8'`, `'5'`, `'0'`; `''` is 23. */
  vat_rate: string;
  /** `''` follows the type: h, d, szt. */
  unit: string;
  pkwiu: string;
  ryczalt_rate: string;
}

export interface BusinessDefaults {
  currency: string;
  default_entity: string;
  default_ar_account: string;
  default_bank_account: string;
  invoice_output: string;
  next_invoice_number: number;
  notifications: string;
  days_until_overdue: number;
}

export interface BusinessSettingsResponse {
  status: string;
  entities: EntityRow[];
  services: ServiceRow[];
  /** null when the user has no invoicing configuration yet. */
  defaults: BusinessDefaults | null;
}

export async function getBusinessSettings(): Promise<BusinessSettingsResponse> {
  return apiFetch<BusinessSettingsResponse>('/business-settings');
}

export interface ClientRow {
  key: string;
  name: string;
  email: string;
  address: string;
  terms: number | string;
  entity: string;
  entity_name: string;
  schedule: string;
  schedule_day: number;
  ar_account: string;
}

export interface ClientsResponse {
  status: string;
  clients: ClientRow[];
}

export async function getClients(): Promise<ClientsResponse> {
  return apiFetch<ClientsResponse>('/clients');
}

/**
 * Invoicing configuration — the editable side of clients, entities and
 * services.
 *
 * Two rules every caller here depends on:
 *
 * - **Send `""`, never `null`, to clear an optional field.** The store skips
 *   `null` values when merging, so a null silently preserves the old value
 *   while the form shows the field as cleared.
 * - **Omit `bundles` and `separate` entirely.** The merge preserves what's
 *   stored, which is why the client form can leave them out without shipping
 *   a nested-list editor.
 */
export interface ClientConfigRow {
  key: string;
  name: string;
  address: string;
  email: string;
  terms: number | string;
  ar_account: string;
  /** Raw — `''` means "fall back to default_entity", unlike ClientRow.entity. */
  entity: string;
  schedule: string;
  schedule_day: number;
  reminder_days: number;
  notifications: string;
  days_until_overdue: number;
  ledger_posting: boolean;
  bundles: Record<string, unknown>[];
  separate: string[];
  /** ISO 3166 alpha-2. */
  country: string;
  tax_id: string;
  vat_id: string;
  is_business: boolean;
  /** The currency the client is billed in; `''` is the entity's. */
  currency: string;
  /** `''` is automatic, else a rate code forced on every line. */
  vat_treatment: string;
  /** `'en'`, `'pl'` or `'pl-en'`. */
  invoice_language: string;
}

export type ClientInput = Partial<Omit<ClientConfigRow, 'key' | 'bundles' | 'separate'>>;
export type EntityInput = Partial<Omit<EntityRow, 'key'>>;
export type ServiceInput = Partial<Omit<ServiceRow, 'key'>>;

/**
 * The record-key rule, mirroring `config_store._KEY_RE`.
 *
 * Defined once here and imported by every form: a change to the rule (the
 * lowercase client requirement below arrived that way) otherwise has to be
 * chased through each of them, and a form that drifts rejects a key the
 * server accepts or vice versa.
 */
export const KEY_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
export const KEY_HINT = 'Letters, digits, - and _ only';

/**
 * Client keys are lowercase-only, unlike entities and services.
 *
 * `add_work_entry` stores the client lowercased, so a mixed-case key matches
 * no work entry and every one of that client's rows is skipped at invoice
 * time — the work is silently never billed. The form lowercases as you type so
 * the key you see is the key you get; the server rejects the rest.
 */
export function normalizeClientKey(value: string): string {
  return value.toLowerCase();
}

/** Counts of what pointed at a record — carried on delete responses and 409s. */
export interface ConfigReferences {
  work_entries?: number;
  invoices?: number;
  clients?: string[];
  default_entity?: boolean;
  /** Clients with a blank entity — they bill under whichever one is default. */
  default_for_clients?: number;
}

export interface ConfigDeleteResponse {
  status: string;
  removed: boolean;
  references: ConfigReferences;
}

/**
 * Clients as stored, with no defaults resolved into them.
 *
 * Distinct from `getClients()`, which resolves `entity` and `ar_account`
 * through the business defaults for display. Binding an edit form to the
 * resolved shape would *materialise* the default onto the record on save, so
 * a later change to `default_entity` would stop propagating to a client that
 * never had an explicit one.
 */
export async function getClientConfigs(): Promise<{
  status: string;
  clients: ClientConfigRow[];
}> {
  return apiFetch('/config/clients');
}

function writeJson<T>(path: string, method: string, body: unknown): Promise<T> {
  return apiFetch<T>(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/**
 * PUT a record that must already exist.
 *
 * The routes upsert by default, for `ensure`-style CLI callers. The forms only
 * ever edit a record they just loaded, so `?create=false` makes a key another
 * tab deleted meanwhile a 404 instead of resurrecting a partial record built
 * from this form's fields plus defaults for everything the form doesn't show.
 */
function updateExisting<T>(path: string, body: unknown): Promise<T> {
  return writeJson<T>(`${path}?create=false`, 'PUT', body);
}

export async function createClient(
  key: string,
  input: ClientInput,
): Promise<{ status: string; client: ClientConfigRow }> {
  return writeJson('/config/clients', 'POST', { key, ...input });
}

export async function updateClient(
  key: string,
  input: ClientInput,
): Promise<{ status: string; client: ClientConfigRow }> {
  return updateExisting(`/config/clients/${encodeURIComponent(key)}`, input);
}

export async function deleteClient(key: string): Promise<ConfigDeleteResponse> {
  return apiFetch(`/config/clients/${encodeURIComponent(key)}`, { method: 'DELETE' });
}

export async function createEntity(
  key: string,
  input: EntityInput,
): Promise<{ status: string; company: EntityRow }> {
  return writeJson('/config/companies', 'POST', { key, ...input });
}

export async function updateEntity(
  key: string,
  input: EntityInput,
): Promise<{ status: string; company: EntityRow }> {
  return updateExisting(`/config/companies/${encodeURIComponent(key)}`, input);
}

export async function deleteEntity(key: string): Promise<ConfigDeleteResponse> {
  return apiFetch(`/config/companies/${encodeURIComponent(key)}`, { method: 'DELETE' });
}

export async function createService(
  key: string,
  input: ServiceInput,
): Promise<{ status: string; service: ServiceRow }> {
  return writeJson('/config/services', 'POST', { key, ...input });
}

export async function updateService(
  key: string,
  input: ServiceInput,
): Promise<{ status: string; service: ServiceRow }> {
  return updateExisting(`/config/services/${encodeURIComponent(key)}`, input);
}

export async function deleteService(key: string): Promise<ConfigDeleteResponse> {
  return apiFetch(`/config/services/${encodeURIComponent(key)}`, { method: 'DELETE' });
}

export interface InvoiceRow {
  invoice_number: string;
  client: string;
  client_key: string;
  date: string;
  /** What the invoice billed when it was issued; never recomputed. */
  total: number;
  /** The currency it was issued in; `total` and its payment's `amount` are in it. */
  currency: string;
  /** `outstanding`, `paid` or `voided`. */
  status: string;
  paid_date?: string;
  paid_by_sync_date?: string;
  /** The ledger credit a paid invoice is linked to, or null when it was marked paid by hand. */
  payment?: InvoicePayment | null;
  voided_at: string | null;
  void_reason: string;
  replaced_by: string[];
  /** Present on a voided invoice only. */
  was_paid?: boolean;
  /** A PDF is on disk for this number (a voided one keeps its `-VOID` copy). */
  has_pdf: boolean;
}

export interface InvoicePayment {
  ledger_txn_id: string;
  date: string;
  payee: string;
  amount: number;
  account: string;
  ledger: string;
  /** `auto` when the sync matched it, `user` when it was chosen. */
  decided_by: string;
}

export interface PaymentCandidate {
  ledger_txn_id: string;
  date: string;
  amount: number;
  currency: string;
  payee: string;
  account: string;
  ledger: string;
  /** The amount is the invoice's total; a link to one that is not is refused. */
  fits: boolean;
  in_review: boolean;
  /** An invoice marked paid by hand that this credit probably paid. */
  may_have_paid?: string | null;
}

export interface PaymentCandidatesResponse {
  status: string;
  invoice_number: string;
  total: number;
  /** The invoice's currency; every candidate is a credit in it. */
  currency: string;
  bank_account: string;
  ledger: string;
  candidates: PaymentCandidate[];
}

/** Ledger credits that could pay an open invoice, nearest its total first. */
export async function getPaymentCandidates(
  invoiceNumber: string,
): Promise<PaymentCandidatesResponse> {
  return apiFetch(`/invoices/${encodeURIComponent(invoiceNumber)}/payment-candidates`);
}

/** Mark an invoice paid by a ledger credit; posts nothing to the ledger. */
export async function linkInvoicePayment(
  invoiceNumber: string,
  ledgerTxnId: string,
): Promise<void> {
  await apiFetch(`/invoices/${encodeURIComponent(invoiceNumber)}/match`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ledger_txn_id: ledgerTxnId }),
  });
}

export interface InvoiceCandidate {
  invoice_number: string;
  client: string;
  date: string;
  total: number;
  currency: string;
  fits: boolean;
}

export interface InvoiceCandidatesResponse {
  status: string;
  credit: {
    ledger_txn_id: string;
    date: string;
    amount: number;
    currency: string;
    payee: string;
    account: string;
  };
  /** Set when the credit already paid an invoice. */
  paid_invoice: string | null;
  invoices: InvoiceCandidate[];
}

/** Open invoices a credit could pay, nearest its amount first. */
export async function getInvoiceCandidates(
  ledgerTxnId: string,
  ledger?: string,
): Promise<InvoiceCandidatesResponse> {
  const qs = ledger ? `?${new URLSearchParams({ ledger })}` : '';
  return apiFetch(`/transactions/${encodeURIComponent(ledgerTxnId)}/invoice-candidates${qs}`);
}

export interface InvoicePaymentReview {
  ledger_txn_id: string;
  txn_date: string;
  amount: number;
  payee: string;
  account: string;
  /** The credit's currency, which is its candidates'; null with none left. */
  currency: string | null;
  candidate_details: { invoice_number: string; client: string; total: number; currency: string }[];
}

export interface InvoicesResponse {
  status: string;
  invoice_count: number;
  outstanding_count: number;
  invoices: InvoiceRow[];
  payment_reviews: InvoicePaymentReview[];
}

export async function getInvoices(opts?: {
  client?: string;
  show_all?: boolean;
  include_voided?: boolean;
}): Promise<InvoicesResponse> {
  const params = new URLSearchParams();
  if (opts?.client) params.set('client', opts.client);
  if (opts?.show_all) params.set('show_all', 'true');
  if (opts?.include_voided === false) params.set('include_voided', 'false');
  const qs = params.toString();
  return apiFetch<InvoicesResponse>(`/invoices${qs ? '?' + qs : ''}`);
}

export async function settleInvoiceReview(
  ledgerTxnId: string,
  invoiceNumber: string,
): Promise<void> {
  await apiFetch(`/invoices/review/${encodeURIComponent(ledgerTxnId)}/settle`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ invoice_number: invoiceNumber }),
  });
}

export async function dismissInvoiceReview(ledgerTxnId: string): Promise<void> {
  await apiFetch(`/invoices/review/${encodeURIComponent(ledgerTxnId)}/dismiss`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  });
}

export interface InvoiceDetailItem {
  description: string;
  detail: string;
  quantity: number;
  rate: number;
  discount: number;
  amount: number;
}

export interface InvoiceDetailsResponse {
  status: string;
  invoice_number: string;
  /** The invoice's currency, which every line's rate and amount are in. */
  currency: string;
  /** Each line as issued, or recomputed for an invoice issued before lines were stored. */
  items: InvoiceDetailItem[];
  /** Some lines are at today's rates, so they may not add up to the total as issued. */
  lines_at_current_rates: boolean;
}

export async function getInvoiceDetails(invoice_number: string): Promise<InvoiceDetailsResponse> {
  const params = new URLSearchParams({ invoice_number });
  return apiFetch<InvoiceDetailsResponse>(`/invoice-details?${params.toString()}`);
}

/** What undoing a payment did to the income entry `invoice paid` had booked. */
export interface PaymentBooking {
  /** `kept`: an entry is still in the ledger; `unknown`: a ledger could not be read. */
  status: 'removed' | 'kept' | 'none' | 'unknown';
  message: string;
}

export interface InvoiceActionResponse {
  status: string;
  invoice_number: string;
  count: number;
  paid_date?: string;
  /** On mark-pending. */
  booking?: PaymentBooking;
}

/** Mark an invoice paid (sets paid_date; does not post a ledger payment). */
export async function markInvoicePaid(
  invoice_number: string,
  opts?: { paid_date?: string },
): Promise<InvoiceActionResponse> {
  return apiFetch<InvoiceActionResponse>(
    `/invoices/${encodeURIComponent(invoice_number)}/mark-paid`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paid_date: opts?.paid_date }),
    },
  );
}

/** Un-pay an invoice: keeps its number and undoes the income its payment booked. */
export async function markInvoicePending(invoice_number: string): Promise<InvoiceActionResponse> {
  return apiFetch<InvoiceActionResponse>(
    `/invoices/${encodeURIComponent(invoice_number)}/mark-pending`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' },
  );
}

export interface GenerateInvoicesRequest {
  period?: string;
  client?: string;
  entity?: string;
  /** Bill exactly these entries; `period` is ignored. Never empty. */
  entry_uids?: string[];
  /** uid to etag; a changed entry answers 409 with `stale` uids. */
  etags?: Record<string, string>;
  dry_run: boolean;
}

export interface GeneratedInvoice {
  invoice_number: string;
  client_key: string;
  client: string;
  group: string;
  items: number;
  total: number;
  /** What it bills in: the client's currency, else the entity's. */
  currency: string;
  terms: string;
  entity?: string;
  /** On a preview: its NBP rate is not stored yet, and issuing fetches it. */
  rate_pending?: boolean;
  entry_uids: string[];
  entry_descriptions: string[];
  /** An exempt PL entity's VAT exemption limit after this invoice; a preview's is a running total. */
  exempt_limit?: ExemptLimitStatus | null;
}

/** `core/vat.ExemptLimitStatus.as_dict`: amounts are PLN decimal strings. */
export interface ExemptLimitStatus {
  entity: string;
  year: number;
  limit: string;
  full_limit: string;
  prorated: boolean;
  used: string;
  /** What the preview or the caller is about to issue. */
  pending: string;
  total: string;
  percent: string;
  level: 'ok' | 'warning' | 'over';
  limit_year: number;
  /** The data file had no limit for `year`; `limit_year`'s was used. */
  fallback: boolean;
  source: string;
  checked: string;
}

export interface RevenueRegisterRow {
  lp: number;
  revenue_date: string;
  entry_date: string;
  document: string;
  client: string;
  currency: string;
  amount: string;
  rate: { rate: string; ref: string; rate_date: string } | null;
  /** null when no NBP rate could be found. */
  amount_pln: string | null;
  /** Ryczałt rate to PLN; `?` for lines with no rate. */
  by_rate: Record<string, string>;
  note: string;
  /** A line with no ryczałt rate, or no PLN amount: shown first. */
  flagged: boolean;
}

export interface RevenueRegisterResponse {
  status: string;
  entity: string;
  entity_name: string;
  /** null for every year; `exempt_limit` is then the current year's. */
  year: number | null;
  rates: string[];
  rows: RevenueRegisterRow[];
  totals: { by_rate: Record<string, string>; total: string; unconverted: number };
  exempt_limit: ExemptLimitStatus | null;
}

export async function getRevenueRegister(
  entity: string,
  year?: number,
): Promise<RevenueRegisterResponse> {
  const params = new URLSearchParams({ entity });
  if (year) params.set('year', String(year));
  return apiFetch<RevenueRegisterResponse>(`/revenue-register?${params.toString()}`);
}

export function revenueRegisterCsvUrl(entity: string, year?: number): string {
  const params = new URLSearchParams({ entity });
  if (year) params.set('year', String(year));
  params.set('format', 'csv');
  return `${base}/api/money/revenue-register?${params.toString()}`;
}

/** A client a Polish entity's run would not invoice: `core/vat.InvoiceTaxError`'s code and message. */
export interface InvoiceRefusal {
  client_key: string;
  client: string;
  /** The entity's key: a client billed by two entities can be refused under each. */
  entity: string;
  error: string;
  detail: string;
}

export interface GenerateInvoicesResponse {
  status: string;
  dry_run: boolean;
  invoice_count: number;
  total: number;
  invoices: GeneratedInvoice[];
  /** A preview's clients that issuing would refuse; `invoices` leaves them out. */
  refused?: InvoiceRefusal[];
  /** No client is emailed. */
  notifications: 'none';
}

/**
 * Preview (`dry_run: true`) or issue invoices. A 409 carries `stale` (uids
 * whose etag changed) or an already-invoiced entry; read `ApiError.status`.
 */
export async function generateInvoices(
  body: GenerateInvoicesRequest,
): Promise<GenerateInvoicesResponse> {
  return apiFetch<GenerateInvoicesResponse>('/invoices/generate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

export interface VoidInvoiceRequest {
  reason?: string;
  replaced_by?: string[];
  /** Required to void a paid invoice; without it the answer is 409, code `paid`. */
  force?: boolean;
  delete_pdf?: boolean;
}

export interface VoidInvoiceResponse {
  status: string;
  invoice: InvoiceRow;
  entries_released: number;
  booking?: PaymentBooking;
}

/**
 * Void an invoice. Errors carry `payload.code`: `not_found` (404), `paid` or
 * `already_voided` (409), `unknown_replacement` (400).
 */
export async function voidInvoice(
  invoice_number: string,
  body: VoidInvoiceRequest = {},
): Promise<VoidInvoiceResponse> {
  return apiFetch<VoidInvoiceResponse>(`/invoices/${encodeURIComponent(invoice_number)}/void`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

export interface ManualInvoiceItem {
  /** A configured service billed by `qty`, or omit for a manual `amount`. */
  service?: string;
  qty?: number;
  amount?: number;
  description: string;
  /** A manual amount line on a Polish entity's invoice; a service line takes these from its service. */
  unit?: string;
  pkwiu?: string;
  ryczalt_rate?: string;
  /** `23`, `8`, `5` or `0`; charged only by a VAT-registered entity to a buyer in Poland. */
  vat_rate?: string;
}

export interface CreateInvoiceRequest {
  client: string;
  entity?: string;
  items: ManualInvoiceItem[];
}

export interface CreateInvoiceResponse {
  status: string;
  invoice: InvoiceRow;
}

/** Create a manual invoice, the same as `invoice create`. */
export async function createInvoice(body: CreateInvoiceRequest): Promise<CreateInvoiceResponse> {
  return apiFetch<CreateInvoiceResponse>('/invoices', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** URL for the generated invoice PDF — open in a new tab / download. */
export function invoicePdfUrl(invoice_number: string): string {
  return `${base}/api/money/invoices/${encodeURIComponent(invoice_number)}/pdf`;
}

export type WorkExportFormat = 'csv' | 'json';

/** Download URL for the work log export: CSV per entry, or the complete JSON record. */
export function workExportUrl(format: WorkExportFormat, year?: string): string {
  const q = new URLSearchParams({ format });
  if (year) q.set('year', year);
  return `${base}/api/money/work/export?${q.toString()}`;
}

/** Work entries — the input side of invoicing. */
export interface WorkEntryRow {
  /** Stable id. Empty until the backfill runs; such a row isn't editable. */
  uid: string;
  /** 1-based display index. Presentation only — it shifts under concurrent writes. */
  index: number | null;
  /** Content hash, echoed back on write so a stale edit 409s instead of silently reverting. */
  etag: string;
  date: string;
  client: string;
  client_name: string;
  service: string;
  service_name: string;
  service_type: string;
  qty: number | null;
  amount: number | null;
  discount: number;
  description: string;
  entity: string;
  /** Always invoiced on its own, whatever the client's bundling rules say. */
  separate: boolean;
  invoice: string;
  paid_date: string | null;
  /**
   * What this entry will bill for, using the same rate rules the invoice uses,
   * or, once invoiced, what its invoice line billed (`amount_as_billed`).
   */
  computed_amount: number | null;
  /** `computed_amount` is the invoiced line as issued, not today's rate. */
  amount_as_billed: boolean;
  editable: boolean;
  /** False while any invoice lists the entry, a voided one included. */
  deletable: boolean;
  /** 'unknown_service' | 'unknown_client' | 'no_uid' */
  warnings: string[];
}

export interface WorkTotals {
  uninvoiced_count: number;
  uninvoiced_amount: number;
  invoiced_count: number;
  paid_count: number;
}

export interface WorkEntriesResponse {
  status: string;
  entries: WorkEntryRow[];
  totals: WorkTotals;
}

export type WorkStatusFilter = 'uninvoiced' | 'invoiced' | 'paid' | 'all';

export interface WorkEntryInput {
  date: string;
  client: string;
  service: string;
  qty?: number | null;
  amount?: number | null;
  discount?: number;
  description?: string;
  entity?: string;
  separate?: boolean;
}

export async function getWorkEntries(opts?: {
  client?: string;
  period?: string;
  status?: WorkStatusFilter;
}): Promise<WorkEntriesResponse> {
  const params = new URLSearchParams();
  if (opts?.client) params.set('client', opts.client);
  if (opts?.period) params.set('period', opts.period);
  if (opts?.status) params.set('status', opts.status);
  const qs = params.toString();
  return apiFetch<WorkEntriesResponse>(`/work${qs ? '?' + qs : ''}`);
}

export async function createWorkEntry(
  input: WorkEntryInput,
): Promise<{ status: string; entry: WorkEntryRow }> {
  return apiFetch<{ status: string; entry: WorkEntryRow }>('/work', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
}

/** Update an entry by uid. Pass the row's `etag` so a concurrent edit conflicts. */
export async function updateWorkEntry(
  uid: string,
  patch: Partial<WorkEntryInput> & { etag?: string },
): Promise<{ status: string; entry: WorkEntryRow }> {
  return apiFetch<{ status: string; entry: WorkEntryRow }>(`/work/${encodeURIComponent(uid)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

export async function deleteWorkEntry(
  uid: string,
  opts?: { etag?: string },
): Promise<{ status: string; uid: string }> {
  const params = new URLSearchParams();
  if (opts?.etag) params.set('etag', opts.etag);
  const qs = params.toString();
  return apiFetch<{ status: string; uid: string }>(
    `/work/${encodeURIComponent(uid)}${qs ? '?' + qs : ''}`,
    { method: 'DELETE' },
  );
}

export interface TransactionUpdate {
  // Stable id of the transaction to edit.
  id: string;
  // Identifies which posting (leg) to edit when an account repeats.
  old_account?: string;
  old_position?: string;
  // New values.
  new_payee?: string;
  new_narration?: string;
  new_account?: string;
  new_position?: string;
  new_date?: string;
  ledger?: string;
}

/**
 * Edit a transaction, located by its stable `id:` metadata. The backend
 * rewrites the directive in place and re-validates with `bean-check`; an edit
 * that unbalances the entry is rolled back and surfaced as a 422 error.
 */
export async function updateTransaction(payload: TransactionUpdate): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(`/transactions/update`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function getLedgers(): Promise<string[]> {
  const resp = await apiFetch<{ ledgers: string[] }>('/ledgers');
  return resp.ledgers;
}

/**
 * Form 1040-ES line 12c: the smaller of this year's tax times `current_share`
 * (line 12a) and the prior-year tax times `prior_share` (line 12b, null when
 * not entered, not offered or excluded). `basis` names the side that applied.
 */
export interface RequiredAnnualPayment {
  amount: number;
  basis: 'current_year' | 'prior_year';
  current_year: number;
  prior_year: number | null;
  /** 0.9 federally; a state's own share where its rule is bundled (0.7 in Colorado). */
  current_share: number;
  /** The share applied to last year's tax, or null when that side does not apply. */
  prior_share: number | null;
  /** A prior-year tax was entered and the state's high-income exclusion removed it. */
  prior_year_excluded: boolean;
}

/**
 * The state's safe-harbor rule as the estimate applied it. Unbundled, the
 * shares and threshold are the federal ones the fallback applies.
 */
export interface EstimateStateSafeHarbor {
  bundled: boolean;
  /** Null when no rule is bundled. */
  provenance: RateProvenance | null;
  current_year_share: number;
  has_prior_year_option: boolean;
  prior_year_share: number | null;
  higher_share: number | null;
  /** The configured status's threshold for the higher share. */
  higher_when_agi_over: number | null;
  /** Which return's prior-year AGI the threshold is measured on. */
  agi_basis: 'federal' | 'state' | null;
  /** Which AGI was actually compared: `federal` where it stood in for a blank state AGI. */
  agi_source: 'federal' | 'state' | null;
  agi_used: number | null;
  /** No AGI was entered on the rule's basis, so the higher share was taken. */
  agi_assumed: boolean;
  excluded_when_current_agi_at_least: number | null;
  /** Why the state's own rule is not bundled, or ''. */
  omitted_reason: string;
}

export interface TaxEstimateResponse {
  status: string;
  tax_year: number;
  quarter: number;
  filing_status: FilingStatus;
  /** `config_store.FILING_STATUS_LABELS`, so the page needs no table of its own. */
  filing_status_label: string;
  /** The federal 110% threshold for the configured status: $75,000 separately. */
  safe_harbor_agi_threshold: number;
  w2_months: number;
  annualization_months: number;
  annualization_period_months: number;
  se_income_through: string;
  se_income_in_progress: { through: string; amount: number } | null;
  /** The tax ledger SE income is read from; null when no ledger is set. */
  se_income_ledger: string | null;
  /** False when there is no tax ledger to read, or its file is gone. */
  se_income_available: boolean;
  se_income_unavailable_reason: TaxLedgerUnavailable | null;
  /** The tax ledger's accounts with postings this year that no pattern counts; null when unread. */
  se_accounts_uncounted: TaxAccountTotal[] | null;
  se_income_ytd: number;
  se_income_annualized: number;
  w2_income: number;
  w2_income_annualized: number;
  se_tax: number;
  half_se_deduction: number;
  additional_medicare_tax: number;
  federal_agi: number;
  federal_standard_deduction: number;
  federal_taxable_income: number;
  federal_tax: number;
  qbi_deduction: number;
  state_agi: number;
  state_standard_deduction: number;
  state_taxable_income: number;
  /** Non-zero for the states that carry an exemption instead of a deduction. */
  state_personal_exemption: number;
  state_tax: number;
  federal_withholding: number;
  state_withholding: number;
  federal_estimated_paid: number;
  state_estimated_paid: number;
  federal_total_liability: number;
  state_total_liability: number;
  /** The projected balance at filing: total liability less withholding and payments made. */
  federal_net_due: number;
  state_net_due: number;
  /** What the required annual payment still asks for after withholding and payments made. */
  federal_required_remaining: number;
  state_required_remaining: number;
  federal_quarterly_amount: number;
  state_quarterly_amount: number;
  quarters_remaining: number;
  /**
   * The payroll figures actually used. Carried so the page's explainers quote
   * the resolved values rather than holding their own copy — the SE-tax panel
   * used to name '$176,100' inline and went stale the moment it moved.
   */
  ss_wage_base: number;
  se_taxable_fraction: number;
  /**
   * Each spouse's own figures: Schedule SE runs once per person. `spouse` is
   * null when not counted, which is any status but `mfj`. The combined fields
   * above are their sums.
   */
  earners: { you: EarnerFigures; spouse: EarnerFigures | null };
  /** The inputs as stored, so the page fills its fields from what was saved. */
  inputs: TaxInputs;
  /** Cumulative fraction of the state liability due by each quarter. */
  state_installment_schedule: number[];
  /** The prior-year AGI the multiplier keyed on; null when none is entered. */
  prior_year_agi: number | null;
  /**
   * The federal rule's 1.1 or 1 of the prior year's tax; null when no
   * prior-year federal tax is entered. Never the state's.
   */
  safe_harbor_multiplier: number | null;
  federal_required_annual_payment: RequiredAnnualPayment;
  /** The state's own rule, or the federal one; a zero payment when there is no state. */
  state_required_annual_payment: RequiredAnnualPayment;
  /** Null when no state is computed. */
  state_safe_harbor: EstimateStateSafeHarbor | null;
  /** Two-letter code, or '' for no state tax. */
  state: string;
  state_name: string;
  /**
   * Which federal figure the state's tax starts from. The page's explainers
   * depend on it: for `federal_taxable_income` the QBI deduction is already
   * inside the base, so saying it does not apply is false.
   */
  state_starts_from: '' | 'federal_agi' | 'federal_taxable_income' | 'gross_compensation';
  /**
   * False with a reason is distinct from a zero liability: no state selected,
   * a state that levies no income tax, and a state we ship no brackets for all
   * produce no figures, and the page says which rather than rendering zeros.
   */
  state_available: boolean;
  state_unavailable_reason: '' | 'no_state' | 'no_income_tax' | 'no_brackets' | 'unknown_state';
  federal_rates: RateProvenance;
  /** Null when there is no state to have rates. */
  state_rates: RateProvenance | null;
}

/** Where a set of figures came from, and whether it can be trusted for the year. */
export interface RateProvenance {
  /** The year actually used — differs from `requested_year` on a fallback. */
  year: number | null;
  requested_year: number | null;
  is_fallback: boolean;
  is_stale: boolean;
  overridden: boolean;
  source: string;
  source_url: string;
  verified_on: string;
}

/** One spouse's W-2 inputs, year to date (`config_store.earner_inputs_dict`). */
export interface EarnerInputs {
  /** W-2 box 1. */
  wages: number;
  /** W-2 box 3; null means the same as `wages`. */
  ss_wages: number | null;
  federal_withholding: number;
  state_withholding: number;
  /** Months the W-2 job lasts this year, 1 to 12. */
  w2_months: number;
}

/** The spouse's inputs. Your SE income is the ledger's and is never entered. */
export interface SpouseInputs extends EarnerInputs {
  /** Net SE income, year to date; may be negative. */
  se_income_ytd: number;
}

export interface TaxInputs {
  you: EarnerInputs;
  spouse: SpouseInputs;
  federal_estimated_paid: number;
  state_estimated_paid: number;
}

/** One spouse's block of the estimate (`tax._earner_figures`), annualized. */
export interface EarnerFigures {
  se_income_ytd: number;
  se_income_annualized: number;
  /** Net earnings from self-employment; 0 under the $400 floor. */
  se_net_earnings: number;
  se_tax: number;
  half_se_deduction: number;
  wages_annualized: number;
  ss_wages_annualized: number;
  /** The Social Security wage base left for SE income after box 3 wages. */
  ss_wage_base_left: number;
  /** The box 5 stand-in, `max(box 1, box 3)`. */
  medicare_wages: number;
  federal_withholding: number;
  state_withholding: number;
  w2_months: number;
}

/**
 * The POST body: only the groups edited. An earner is partial, and a field
 * left out is left alone. The backend refuses any other key.
 */
export interface TaxEstimateInputs {
  you?: Partial<EarnerInputs>;
  spouse?: Partial<SpouseInputs>;
  federal_estimated_paid?: number;
  state_estimated_paid?: number;
}

/** SE income always comes from the tax ledger, whatever ledger the header selects. */
export async function getTaxEstimate(): Promise<TaxEstimateResponse> {
  return apiFetch<TaxEstimateResponse>('/tax/estimate');
}

export async function recalculateTaxEstimate(
  inputs: TaxEstimateInputs,
): Promise<TaxEstimateResponse> {
  return apiFetch<TaxEstimateResponse>('/tax/estimate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(inputs),
  });
}

// --- Portfolio (positions snapshots) ---

export interface PortfolioSnapshotRow {
  id: number;
  exported_at: string;
  exported_at_estimated: boolean;
  imported_at: string;
  source: string;
  source_file: string | null;
  position_count: number;
  /** Read-time total over non-excluded accounts. */
  total_value: number;
}

export interface PortfolioGroupSlice {
  key: string;
  value: number;
  pct: number;
}

export interface PortfolioAccountSlice extends PortfolioGroupSlice {
  account_id: number;
  group: string;
  account_type: string;
}

export interface PortfolioHolding {
  symbol: string;
  description: string;
  quantity: number | null;
  value: number;
  cost_basis: number | null;
  /** Value of the rows that report a cost basis: what `gain` is measured on. */
  basis_value: number | null;
  gain: number | null;
  gain_pct: number | null;
  /** Some of the holding's accounts report no cost basis, so `gain` covers only the rest. */
  gain_partial: boolean;
  asset_class: string;
  sub_class: string;
  geography: string;
  accounts: number;
}

export interface PortfolioSummary {
  snapshot_id: number;
  exported_at: string;
  exported_at_estimated: boolean;
  total_value: number;
  position_count: number;
  by_asset_class: PortfolioGroupSlice[];
  by_account: PortfolioAccountSlice[];
  by_account_type: PortfolioGroupSlice[];
  by_group: PortfolioGroupSlice[];
  by_geography: PortfolioGroupSlice[];
  holdings: PortfolioHolding[];
}

export interface PortfolioHistoryPoint {
  snapshot_id: number;
  exported_at: string;
  exported_at_estimated: boolean;
  total: number;
  groups?: Record<string, number>;
}

export interface PortfolioAccount {
  id: number;
  account_name: string;
  account_number: string;
  group: string;
  account_type: string;
  excluded: boolean;
  first_seen_at: string;
  last_seen_at: string;
}

export interface PortfolioClassification {
  symbol: string;
  asset_class: string;
  sub_class: string;
  geography: string;
  /** 'seed' | 'auto' | 'user' | '' (row predating provenance). */
  source: string;
  updated_at: string;
}

export interface PortfolioAutoClassified {
  symbol: string;
  asset_class: string;
  sub_class: string;
  geography: string;
  method: 'lookup' | 'heuristic';
}

export interface PortfolioImportResult {
  status: string;
  snapshot_id?: number;
  exported_at?: string;
  exported_at_estimated?: boolean;
  position_count?: number;
  total_value?: number;
  new_accounts?: string[];
  unclassified_symbols?: string[];
  auto_classified?: PortfolioAutoClassified[];
  warnings?: string[];
  source_file?: string;
  dry_run?: boolean;
  snapshots?: {
    exported_at: string;
    exported_at_estimated: boolean;
    source: string;
    position_count: number;
    total_value: number;
    warnings: string[];
  }[];
  /** Multi-snapshot (fina history) import. */
  imported?: number;
  duplicates?: number;
  results?: PortfolioImportResult[];
  /** Same-day collision. */
  existing?: { id: number; exported_at: string; position_count: number };
}

export interface PortfolioDiffEntry {
  symbol: string;
  account_name: string;
  quantity: number;
  value: number;
}

export interface PortfolioDiffChange {
  symbol: string;
  account_name: string;
  quantity_from: number;
  quantity_to: number;
  value_from: number;
  value_to: number;
}

export interface PortfolioDiff {
  older_id: number;
  newer_id: number;
  opened: PortfolioDiffEntry[];
  closed: PortfolioDiffEntry[];
  changed: PortfolioDiffChange[];
}

export interface PortfolioSymbolHistory {
  symbol: string;
  points: {
    snapshot_id: number;
    exported_at: string;
    quantity: number | null;
    price: number | null;
    value: number | null;
  }[];
}

export async function importPortfolioFile(
  file: File,
  opts?: { dryRun?: boolean; replace?: number; force?: boolean; source?: string },
): Promise<PortfolioImportResult> {
  const params = new URLSearchParams();
  if (opts?.dryRun) params.set('dry_run', '1');
  if (opts?.replace != null) params.set('replace', String(opts.replace));
  if (opts?.force) params.set('force', '1');
  if (opts?.source) params.set('source', opts.source);
  const qs = params.toString();
  const form = new FormData();
  form.append('file', file);
  return apiFetch<PortfolioImportResult>(`/portfolio/import${qs ? '?' + qs : ''}`, {
    method: 'POST',
    body: form,
  });
}

export async function getPortfolioSnapshots(): Promise<{
  status: string;
  snapshots: PortfolioSnapshotRow[];
}> {
  return apiFetch('/portfolio/snapshots');
}

export async function getPortfolioSnapshotSummary(
  id: number,
  opts?: { group?: string },
): Promise<{ status: string; summary: PortfolioSummary }> {
  const params = new URLSearchParams();
  if (opts?.group) params.set('group', opts.group);
  const qs = params.toString();
  return apiFetch(`/portfolio/snapshots/${id}${qs ? '?' + qs : ''}`);
}

export async function deletePortfolioSnapshot(
  id: number,
): Promise<{ status: string; deleted: number }> {
  return apiFetch(`/portfolio/snapshots/${id}`, { method: 'DELETE' });
}

export async function getPortfolioSummary(opts?: {
  group?: string;
}): Promise<{ status: string; summary: PortfolioSummary | null }> {
  const params = new URLSearchParams();
  if (opts?.group) params.set('group', opts.group);
  const qs = params.toString();
  return apiFetch(`/portfolio/summary${qs ? '?' + qs : ''}`);
}

export async function getPortfolioHistory(opts?: {
  groupBy?: 'total' | 'group' | 'account_type' | 'asset_class';
  group?: string;
}): Promise<{ status: string; group_by: string; series: PortfolioHistoryPoint[] }> {
  const params = new URLSearchParams();
  if (opts?.groupBy) params.set('group_by', opts.groupBy);
  if (opts?.group) params.set('group', opts.group);
  const qs = params.toString();
  return apiFetch(`/portfolio/history${qs ? '?' + qs : ''}`);
}

export async function getPortfolioDiff(
  older: number,
  newer: number,
): Promise<{ status: string; diff: PortfolioDiff }> {
  return apiFetch(`/portfolio/diff?older=${older}&newer=${newer}`);
}

export async function getPortfolioSymbolHistory(
  symbol: string,
): Promise<{ status: string; history: PortfolioSymbolHistory }> {
  return apiFetch(`/portfolio/symbols/${encodeURIComponent(symbol)}/history`);
}

export async function getPortfolioAccounts(): Promise<{
  status: string;
  accounts: PortfolioAccount[];
}> {
  return apiFetch('/portfolio/accounts');
}

export async function patchPortfolioAccount(
  id: number,
  fields: { group?: string; account_type?: string; excluded?: boolean },
): Promise<{ status: string; account: PortfolioAccount }> {
  return apiFetch(`/portfolio/accounts/${id}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  });
}

export async function getPortfolioClassifications(): Promise<{
  status: string;
  classifications: PortfolioClassification[];
}> {
  return apiFetch('/portfolio/classifications');
}

export async function putPortfolioClassification(
  symbol: string,
  fields: { asset_class: string; sub_class?: string; geography?: string },
): Promise<{ status: string; classification: PortfolioClassification }> {
  return apiFetch(`/portfolio/classifications/${encodeURIComponent(symbol)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  });
}

export async function autoClassifyPortfolio(): Promise<{
  status: string;
  classified: PortfolioAutoClassified[];
  unresolved: string[];
  // False when the ticker-metadata tier could not be used at all — the
  // optional dependency is missing, the operator turned the lookup off, or
  // every attempt failed. Distinguishes "we tried and could not tell" from
  // "we never asked", which is otherwise invisible from the outside.
  lookups_available?: boolean;
}> {
  return apiFetch('/portfolio/classifications/auto', { method: 'POST' });
}

export async function deletePortfolioClassification(symbol: string): Promise<{ status: string }> {
  return apiFetch(`/portfolio/classifications/${encodeURIComponent(symbol)}`, {
    method: 'DELETE',
  });
}

export { AuthError, ApiError };

// =============================================================================
// Tax configuration
// =============================================================================

/** `config_store.FILING_STATUSES`; the labels come from `GET /config/tax/jurisdictions`. */
export type FilingStatus = 'single' | 'mfj' | 'mfs' | 'hoh';

export interface TaxSettings {
  filing_status: FilingStatus;
  tax_year: number;
  /** Two-letter code, or '' for no state tax. */
  state: string;
  you: EarnerInputs;
  spouse: SpouseInputs;
  federal_estimated_paid: number;
  state_estimated_paid: number;
  enable_qbi_deduction: boolean;
  prior_year_federal_tax: number;
  prior_year_state_tax: number;
  /** AGI on last year's return; null when not entered (110% is assumed). */
  prior_year_agi: number | null;
  /**
   * State AGI on last year's return; read only for a state whose rule measures
   * its threshold on state AGI. Null when not entered (federal AGI stands in).
   */
  prior_year_state_agi: number | null;
}

export interface TaxJurisdiction {
  code: string;
  name: string;
  /** False for the nine states with no broad-based income tax. */
  taxes_income: boolean;
  /** False means selectable but override-driven — say so before they pick. */
  has_bundled_data: boolean;
  note: string;
}

export interface FilingStatusOption {
  value: FilingStatus;
  label: string;
}

export interface TaxJurisdictions {
  jurisdictions: TaxJurisdiction[];
  /** Absent from an older server; the page then offers only the current status. */
  filing_statuses?: FilingStatusOption[];
  /** The federal 110% safe-harbor AGI threshold per status. */
  safe_harbor_agi_threshold?: Partial<Record<FilingStatus, number>>;
}

/** A state's own safe-harbor rule, with thresholds for the requested status only. */
export interface StateSafeHarborRule {
  current_year_share: number;
  /** Null for a state with no prior-year option. */
  prior_year: {
    share: number;
    higher_share: number | null;
    higher_when_agi_over: number | null;
    agi_basis: 'federal' | 'state' | null;
    excluded_when_current_agi_at_least: number | null;
  } | null;
  provenance: RateProvenance;
}

/** One rate field, plus whether it is the user's number or the shipped one. */
export interface ResolvedField<T> {
  value: T;
  overridden: boolean;
}

export interface ResolvedStateRates {
  code: string;
  name: string;
  taxes_income: boolean;
  available: boolean;
  reason: '' | 'no_income_tax' | 'no_brackets' | 'unknown_state';
  starts_from: string;
  installment_schedule: number[] | null;
  standard_deduction: ResolvedField<number | null>;
  brackets: ResolvedField<number[][]>;
  provenance: RateProvenance;
  /** Null when no rule is bundled: the estimate applies the federal rule to the state's tax. */
  safe_harbor: StateSafeHarborRule | null;
  /** Why the state's rule is not bundled, or ''. */
  safe_harbor_omitted_reason: string;
}

export interface ResolvedRates {
  status: string;
  tax_year: number;
  filing_status: string;
  federal: {
    standard_deduction: ResolvedField<number | null>;
    brackets: ResolvedField<number[][]>;
    provenance: RateProvenance;
  };
  payroll: Record<string, ResolvedField<number | null>>;
  /** Null when no state is selected. */
  state: ResolvedStateRates | null;
}

export interface TaxSchedule {
  tax_year: number;
  jurisdiction: string;
  filing_status: string;
  brackets: number[][] | null;
  standard_deduction: number | null;
}

export interface TaxPatterns {
  se_income: string[];
  se_expense: string[];
}

export type TaxLedgerUnavailable = 'no_tax_ledger' | 'tax_ledger_missing';

/** An account and its total for the year in USD; income is negated, so revenue is positive. */
export interface TaxAccountTotal {
  account: string;
  amount: number;
}

export interface TaxAccount extends TaxAccountTotal {
  /** Has postings in the year (an open account with none is listed with 0). */
  posted: boolean;
  /** The kinds whose saved patterns count it. */
  counted_as: (keyof TaxPatterns)[];
  /** Currencies it holds with no USD rate, which the estimate refuses. */
  unconverted: string[];
}

export interface TaxPatternMatches {
  pattern: string;
  /** The account a picked pattern names, or null for a hand-written one. */
  account: string | null;
  subtree: boolean | null;
  accounts: TaxAccountTotal[];
  amount: number;
}

/** `GET /config/tax/accounts`: `ledger` null (with `reason`) when there is none to read. */
export type TaxAccountsView =
  | { status: string; ledger: string | null; reason: TaxLedgerUnavailable }
  | {
      status: string;
      ledger: string;
      reason: null;
      year: number;
      accounts: TaxAccount[];
      patterns: Record<keyof TaxPatterns, TaxPatternMatches[]>;
      uncounted: TaxAccountTotal[];
    };

/** The tax ledger's Income and Expenses accounts, as the saved patterns count them. */
export async function getTaxAccounts(year?: number): Promise<TaxAccountsView> {
  const qs = year ? `?year=${year}` : '';
  return apiFetch<TaxAccountsView>(`/config/tax/accounts${qs}`);
}

export async function getTaxPatterns(): Promise<TaxPatterns> {
  const resp = await apiFetch<{ patterns: TaxPatterns }>('/config/tax/patterns');
  return resp.patterns;
}

export async function putTaxPatterns(patterns: TaxPatterns): Promise<void> {
  await apiFetch('/config/tax/patterns', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patterns),
  });
}

export async function getTaxSettings(): Promise<TaxSettings> {
  const resp = await apiFetch<{ tax: TaxSettings }>('/config/tax');
  return resp.tax;
}

export async function updateTaxSettings(patch: Partial<TaxSettings>): Promise<void> {
  await apiFetch('/config/tax', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

export async function getTaxJurisdictions(): Promise<TaxJurisdictions> {
  return apiFetch<TaxJurisdictions>('/config/tax/jurisdictions');
}

export async function getResolvedTaxRates(opts?: {
  year?: number;
  filingStatus?: string;
  /** '' is a real selection (no state tax); omit the key to use the saved one. */
  state?: string;
}): Promise<ResolvedRates> {
  const params = new URLSearchParams();
  if (opts?.year) params.set('year', String(opts.year));
  if (opts?.filingStatus) params.set('filing_status', opts.filingStatus);
  if (opts?.state !== undefined) params.set('state', opts.state);
  const qs = params.toString();
  return apiFetch<ResolvedRates>(`/config/tax/resolved${qs ? '?' + qs : ''}`);
}

/**
 * Upsert one override.
 *
 * An omitted key leaves that field alone; an explicit `null` reverts it to the
 * bundled value. `null` cannot mean both, which is why the two are distinct.
 */
export async function putTaxSchedule(
  year: number,
  jurisdiction: string,
  filingStatus: string,
  patch: { brackets?: number[][] | null; standard_deduction?: number | null },
): Promise<void> {
  await apiFetch(`/config/tax/schedules/${year}/${jurisdiction}/${filingStatus}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

export async function deleteTaxSchedule(
  year: number,
  jurisdiction: string,
  filingStatus: string,
): Promise<void> {
  await apiFetch(`/config/tax/schedules/${year}/${jurisdiction}/${filingStatus}`, {
    method: 'DELETE',
  });
}

export async function putTaxYearRates(
  year: number,
  patch: Record<string, number | null>,
): Promise<void> {
  await apiFetch(`/config/tax/years/${year}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

// =============================================================================
// Transaction rules
// =============================================================================
//
// A rule is one or more conditions, all of which must match, and one or more
// actions. Rules have no ledger scope: an effect for one ledger is an action
// naming it (`skip` or `book` with a `ledger`), stored lowercased. `source`
// is '' for any source and is sent explicitly on a create.
//
// A refusal is a 400 whose `field` is a path into the submitted body
// (`conditions[1].value`, `actions[0].account`), read off `ApiError.payload`
// by `fieldError`. Writes before the one-time migration are a 409.

/** An amount `between` takes both bounds, inclusive, as decimal strings. */
export interface AmountRange {
  min: string;
  max: string;
}

export interface RuleCondition {
  /** One of `FIELDS` in `$lib/money/rules`, or whatever a hand-edited row carries. */
  field: string;
  op: string;
  value: string | AmountRange;
}

export type BookSlot = 'posting' | 'contra';

export type RuleAction =
  | { type: 'skip'; ledger?: string }
  | { type: 'rename'; payee: string }
  | { type: 'category'; category_id: number }
  | { type: 'notes'; notes: string }
  | { type: 'tags'; add: string[] }
  | { type: 'book'; ledger?: string; slot: BookSlot; account: string }
  | { type: 'split'; parts: SplitPart[] };

export interface TransactionRule {
  id: number;
  /** Optional display text; the list generates a sentence when it is ''. */
  name: string;
  /** An `ImportSource.name` — 'monarch-api', 'monarch-csv' — or '' for any. */
  source: string;
  /** Evaluation order, low first; the id breaks a tie. */
  priority: number;
  enabled: boolean;
  /** 'seed' | 'migrated' | 'user'. */
  origin: string;
  note: string;
  /** What it sets is a suggestion the classifier may overrule. True for every shipped rule. */
  hint: boolean;
  conditions: RuleCondition[];
  actions: RuleAction[];
  created_at: string;
  updated_at: string;
}

/** What a create or an update sends. An update replaces the whole rule. */
export interface TransactionRuleInput {
  name: string;
  source: string;
  priority: number;
  enabled: boolean;
  note: string;
  hint: boolean;
  conditions: RuleCondition[];
  actions: RuleAction[];
}

/** One slot a rule filled: `payee`, `category`, `tags`, `skip`, `skip:<ledger>`, `book:<ledger>:<slot>`. */
export interface RuleSlotHit {
  rule_id: number;
  slot: string;
  /** The slot's value: a payee, a category id, the rule's tags, an account. */
  value: unknown;
  /** Filled by a hint, which the classifier may replace. */
  hint: boolean;
}

export interface Classification {
  /** Skipped everywhere. */
  skip: boolean;
  /** Ledgers this transaction is not booked into, lowercased. */
  skip_ledgers: string[];
  /** null keeps the source payee. */
  payee: string | null;
  category_id: number | null;
  category_label: string | null;
  notes: string | null;
  tags: string[];
  /** The split a firm rule gave; empty when it books whole. */
  splits?: SplitPart[];
  considered: number;
  hits: RuleSlotHit[];
}

/** What one action of a matching rule did. */
export interface RuleTraceSlot {
  slot: string | null;
  outcome: 'applied' | 'shadowed' | 'ignored';
  shadowed_by: number | null;
  /** Why an action was ignored: `hint` for a suggestion rule's split. */
  reason?: string;
}

/**
 * What one enabled rule in scope did on a test pass.
 *
 * `partly_applied` is a rule some of whose actions found their slot already
 * filled; `slots` says which, and by whom. `superseded_by_skip` is a rule a
 * later skip-everywhere emptied; `not_evaluated` one that skip ended the
 * pass before.
 */
export interface RuleTraceEntry {
  rule_id: number;
  name: string;
  priority: number;
  source: string;
  origin: string;
  hint: boolean;
  conditions: RuleCondition[];
  actions: RuleAction[];
  outcome:
    'applied' | 'partly_applied' | 'shadowed' | 'no_match' | 'superseded_by_skip' | 'not_evaluated';
  slots: RuleTraceSlot[];
}

export interface RuleTestInput {
  ledger: string;
  source: string;
  description?: string;
  payee?: string;
  category?: string;
  subcategory?: string;
  type?: string;
  account?: string;
  /** The account it books against in the household ledger, for a `ledger_account` condition. */
  ledger_account?: string;
  notes?: string;
  tags?: string[];
  /** Signed, negative for money out, at most two places. */
  amount?: string;
}

export interface RuleTestReport {
  status: string;
  classification: Classification;
  /** null where the transaction is skipped in the chosen ledger. */
  booking: { posting: string; contra: string | null } | null;
  trace: RuleTraceEntry[];
  /** Ids of rows the engine could not compile, so it dropped them. */
  dropped: number[];
  /** Each ledger's postings, as an import would book them; null with no routes. */
  shares?: RuleTestShares | null;
}

/** One ledger's entry for a rule test's made-up transaction. */
export interface RuleTestLedgerShare {
  ledger: string;
  /** Signed as the posting lines carry them: positive for an expense. */
  postings: { account: string; amount: string }[];
  /** The entry's sum, signed like the postings. */
  amount: string;
  /** A rule's `book` contra, or null for the import account's mapping. */
  contra: string | null;
  contra_source: 'rule' | 'import_default';
}

export interface RuleTestShares {
  /** The amount the shares were figured on, signed like the transaction. */
  amount: string;
  /** The test had no amount, so a made-up one was used. */
  amount_assumed: boolean;
  /** The split's fixed parts take more than the amount, so it books nowhere. */
  split_unfit: boolean;
  ledgers: RuleTestLedgerShare[];
  archived: string[];
  missing: string[];
}

export interface RulePreviewExample {
  date: string;
  payee: string;
  amount: number;
  posted_account: string | null;
}

export interface RulePreview {
  status: string;
  matched: number;
  scanned: number;
  /** True when only the newest rows were read, as the editor's live preview does. */
  sample: boolean;
  total: number;
  offset: number;
  limit: number;
  examples: RulePreviewExample[];
}

export interface RuleVocabulary {
  status: string;
  fields: string[];
  string_ops: string[];
  amount_ops: string[];
  ops_by_field: Record<string, string[]>;
  directions: string[];
  actions: string[];
  book_slots: string[];
  kinds: string[];
}

export interface RuleCoverageValue {
  /** A source category or source account as the import carried it. */
  value: string;
  count: number;
  last_seen: string | null;
  /** What the most recent row posted to, not what the rules say now. */
  posted_account: string | null;
  /** The category that row was classified into, when it went through one. */
  category_id: number | null;
  category_label: string | null;
}

export async function getTransactionRules(filters?: {
  source?: string;
  q?: string;
  origin?: string;
}): Promise<{ status: string; rules: TransactionRule[] }> {
  const params = new URLSearchParams();
  if (filters?.source !== undefined) params.set('source', filters.source);
  if (filters?.q) params.set('q', filters.q);
  if (filters?.origin) params.set('origin', filters.origin);
  const qs = params.toString();
  return apiFetch(`/config/transaction-rules${qs ? '?' + qs : ''}`);
}

export async function createTransactionRule(
  rule: TransactionRuleInput,
): Promise<{ status: string; rule: TransactionRule }> {
  return apiFetch('/config/transaction-rules', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(rule),
  });
}

/** Replaces the whole rule: conditions and actions are lists, never merged. */
export async function updateTransactionRule(
  id: number,
  rule: TransactionRuleInput,
): Promise<{ status: string; rule: TransactionRule }> {
  return apiFetch(`/config/transaction-rules/${id}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(rule),
  });
}

/** `removed: false` for an id that was already gone — not an error. */
export async function deleteTransactionRule(
  id: number,
): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/config/transaction-rules/${id}`, { method: 'DELETE' });
}

/**
 * Classify a made-up transaction and book it for one ledger.
 *
 * Evaluates enabled rules only, the same set an import runs against. A 409
 * means the one-time rule migration has not completed; read it off
 * `ApiError.status`.
 */
export async function testTransactionRule(input: RuleTestInput): Promise<RuleTestReport> {
  return apiFetch('/config/transaction-rules/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
}

/**
 * How many of the newest stored rows an unsaved rule's conditions match: a
 * sample, which the answer says (`sample`). Writes nothing.
 */
export async function previewTransactionRule(rule: {
  source: string;
  conditions: RuleCondition[];
}): Promise<RulePreview> {
  return apiFetch('/config/transaction-rules/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(rule),
  });
}

export async function getTransactionRuleVocabulary(): Promise<RuleVocabulary> {
  return apiFetch('/config/transaction-rules/vocabulary');
}

/**
 * Distinct source values recent imports carried, and what they posted to.
 *
 * `untraced` comes back only for `field: 'category'` — it counts rows with no
 * stored source category, which is the set the category list excludes and
 * says nothing about the account column.
 *
 * `profile` scopes the read to one profile's rows; omitting it is every
 * profile, and `''` selects what a profile-less sync wrote.
 */
export async function getTransactionRuleCoverage(opts?: {
  field?: 'category' | 'account';
  limit?: number;
  profile?: string;
}): Promise<{
  status: string;
  field: string;
  values: RuleCoverageValue[];
  untraced?: number;
}> {
  const params = new URLSearchParams();
  if (opts?.field !== undefined) params.set('field', opts.field);
  if (opts?.limit !== undefined) params.set('limit', String(opts.limit));
  if (opts?.profile !== undefined) params.set('profile', opts.profile);
  const qs = params.toString();
  return apiFetch(`/config/transaction-rules/coverage${qs ? '?' + qs : ''}`);
}

// =============================================================================
// Monarch profiles
// =============================================================================
//
// A profile syncs Monarch into one ledger. A blank `default_account` or
// `recategorize_account` inherits the global setting; a null `lookback_days`
// does too. The exclude tags are skip rules and live in the rule list, so only
// the include list is edited here.

export interface MonarchProfile {
  id: number;
  name: string;
  ledger: string;
  lookback_days: number | null;
  default_account: string | null;
  recategorize_account: string | null;
  /** Synced rows this profile has recategorized. Read-only. */
  recategorized: number;
}

export type MonarchProfileInput = Partial<
  Pick<MonarchProfile, 'ledger' | 'lookback_days' | 'default_account' | 'recategorize_account'>
>;

export async function getMonarchProfiles(): Promise<{
  status: string;
  profiles: MonarchProfile[];
}> {
  return apiFetch('/config/monarch/profiles');
}

/** 409 with `field: 'name'` when the name is taken. */
export async function createMonarchProfile(
  fields: MonarchProfileInput & { name: string; ledger: string },
): Promise<{ status: string; state: string; profile: MonarchProfile }> {
  return apiFetch('/config/monarch/profiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  });
}

export async function deleteMonarchProfile(
  name: string,
): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/config/monarch/profiles/${encodeURIComponent(name)}`, {
    method: 'DELETE',
  });
}

/** A key left out is left alone, and so is a null. */
export async function updateMonarchProfile(
  name: string,
  fields: MonarchProfileInput,
): Promise<{ status: string; state: string; profile: MonarchProfile }> {
  return apiFetch(`/config/monarch/profiles/${encodeURIComponent(name)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  });
}

export async function getMonarchTagFilters(
  profile: string,
): Promise<{ status: string; tags: { include: string[]; exclude: string[] } }> {
  return apiFetch(`/config/monarch/tag-filters?profile=${encodeURIComponent(profile)}`);
}

/** Replaces both lists, so a caller changing one sends the other back as read. */
export async function replaceMonarchTagFilters(
  profile: string,
  tags: { include: string[]; exclude: string[] },
): Promise<{ status: string }> {
  return apiFetch(`/config/monarch/tag-filters?profile=${encodeURIComponent(profile)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(tags),
  });
}

// =============================================================================
// Categories and tags
// =============================================================================
//
// A validation refusal is a 400 whose body names the field it is about
// (`field`, a path into the submitted body such as `name` or
// `ledger_accounts.business`), so a form can put the message beside that
// input. A delete of something a rule still uses is a 409 carrying
// `rule_ids`. Both arrive on `ApiError.payload`.

export type CategoryKind = 'expense' | 'income' | 'transfer';

export interface Category {
  id: number;
  name: string;
  /** '' for a top-level category. */
  group_name: string;
  kind: CategoryKind;
  /** The account it books to in a ledger with no override of its own. */
  account: string;
  archived: boolean;
  origin: 'seed' | 'user';
  sort: number;
  note: string;
  /** Lowercased ledger name → account. */
  ledger_accounts: Record<string, string>;
  /** `group › name`, or `name` alone. */
  label: string;
  /** Rules whose actions set this category. */
  rule_count: number;
  created_at: string;
  updated_at: string;
}

export interface CategoryInput {
  name?: string;
  group_name?: string;
  kind?: CategoryKind;
  account?: string;
  archived?: boolean;
  sort?: number;
  note?: string;
  /** When sent, replaces the whole map. */
  ledger_accounts?: Record<string, string>;
}

/** Why an import left an account out: a category already books to it, or one holds its name. */
export interface CategoryImportSkip {
  account: string;
  reason: 'used' | 'exists';
  category_id: number;
}

export type TagColor = 'neutral' | 'danger' | 'warn' | 'success' | 'info' | 'partial';

export interface Tag {
  id: number;
  /** Lowercased, and written to a booked entry as `#name`. */
  name: string;
  color: TagColor;
  description: string;
  archived: boolean;
  origin: 'seed' | 'user';
  /** Rules that add this tag. */
  rule_count: number;
  created_at: string;
  updated_at: string;
}

export interface TagInput {
  name?: string;
  color?: TagColor;
  description?: string;
  archived?: boolean;
}

const JSON_HEADERS = { 'Content-Type': 'application/json' };

export async function getCategories(opts?: {
  includeArchived?: boolean;
}): Promise<{ status: string; categories: Category[] }> {
  const qs = opts?.includeArchived === false ? '?include_archived=false' : '';
  return apiFetch(`/config/categories${qs}`);
}

export async function createCategory(
  input: CategoryInput,
): Promise<{ status: string; category: Category }> {
  return apiFetch('/config/categories', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(input),
  });
}

/** Merges onto the stored category; an omitted key is left alone. */
export async function updateCategory(
  id: number,
  patch: CategoryInput,
): Promise<{ status: string; category: Category }> {
  return apiFetch(`/config/categories/${id}`, {
    method: 'PUT',
    headers: JSON_HEADERS,
    body: JSON.stringify(patch),
  });
}

/** 409 while a rule names it; `removed: false` for an id that was already gone. */
export async function deleteCategory(id: number): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/config/categories/${id}`, { method: 'DELETE' });
}

/** One derived category per account; every account must be open in `ledger`. */
export async function importCategoriesFromAccounts(
  ledger: string,
  accounts: string[],
): Promise<{ status: string; created: Category[]; skipped: CategoryImportSkip[] }> {
  return apiFetch('/config/categories/import-accounts', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ ledger, accounts }),
  });
}

export async function getTags(opts?: {
  includeArchived?: boolean;
}): Promise<{ status: string; tags: Tag[] }> {
  const qs = opts?.includeArchived === false ? '?include_archived=false' : '';
  return apiFetch(`/config/tags${qs}`);
}

export async function createTag(input: TagInput): Promise<{ status: string; tag: Tag }> {
  return apiFetch('/config/tags', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(input),
  });
}

/** What a rename did to ledger entries: one in `left` still carries the old name. */
export interface TagRenameEntries {
  rebooked: number;
  in_place: number;
  left: { ledger: string; entry: string; reason: string }[];
}

/**
 * Merges onto the stored tag. `booking` is the re-booking a rename ran, null
 * when no stored row carries the tag; `entries` is null when the name stayed.
 */
export async function updateTag(
  id: number,
  patch: TagInput,
): Promise<{
  status: string;
  tag: Tag;
  booking: BookingResult | null;
  entries: TagRenameEntries | null;
}> {
  return apiFetch(`/config/tags/${id}`, {
    method: 'PUT',
    headers: JSON_HEADERS,
    body: JSON.stringify(patch),
  });
}

/** 409 while a rule adds it. */
export async function deleteTag(id: number): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/config/tags/${id}`, { method: 'DELETE' });
}

// =============================================================================
// Ledgers, ledger routes and import accounts
// =============================================================================
//
// A ledger is a `*.beancount` file in the user's ledgers folder; its settings
// row (`ledger_routes`) holds the order, what it takes from imports and its
// archive date. The ledger order has one writer, `setLedgerOrder`; the route
// list's own order means nothing.

/** `all` and `tagged` route; `none` takes nothing from imports. */
export type LedgerTakes = 'all' | 'tagged' | 'none';

/**
 * `legacy` is an entry the old Monarch sync booked, which the store never
 * rewrites; `excluded` is a row dated before the ledger's `books_from`,
 * left out until the user books it there.
 */
export type BookingState = 'booked' | 'held' | 'removed' | 'diverged' | 'legacy' | 'excluded';

/** Why a booking is held or excluded, or `accepted` on a diverged one whose hand edit was accepted; '' otherwise. */
export type BookingReason =
  | ''
  | 'model_tag'
  | 'before_books_from'
  | 'possible_legacy_duplicate'
  | 'currency_not_allowed'
  | 'accepted';

export interface LedgerSettingsRow {
  name: string;
  file: string;
  /** The first unarchived ledger: the default everywhere a ledger is not named. */
  default: boolean;
  archived_at: string | null;
  /**
   * What the ledger takes now, so the first ledger reads `all` when nothing
   * routes. For an archived ledger, the stored value unarchiving brings back.
   */
  takes: LedgerTakes;
  tag: string;
  default_contra: string;
  hold_model_routing: boolean;
  /** The stored cutover, kept while the ledger takes nothing. */
  books_from?: string | null;
  /** The one ledger tax calculations read SE income from. */
  tax_ledger: boolean;
  /** Its transaction list includes entries with no income or expense posting. */
  show_transfers: boolean;
  counts: {
    monarch_profiles: number;
    import_accounts: number;
    category_overrides: number;
    bookings: Record<BookingState, number>;
  };
}

/** Every discovered ledger in order, archived ones last. Loads no ledger. */
export async function getLedgerSettings(): Promise<{
  status: string;
  ledgers: LedgerSettingsRow[];
}> {
  return apiFetch('/config/ledgers');
}

export interface LedgerCreateInput {
  name: string;
  title?: string;
  currency?: string;
  /** Start from the starter chart of accounts rather than an empty file. */
  starter?: boolean;
}

/** 400 with `field` (`name`, `currency`, `starter` with `errors`); 409 when the file exists. */
export async function createLedger(
  input: LedgerCreateInput,
): Promise<{ status: string; ledger: { name: string; file: string } }> {
  return writeJson('/config/ledgers', 'POST', input);
}

/** Every unarchived ledger exactly once, in the new order. */
export async function setLedgerOrder(
  ledgers: string[],
): Promise<{ status: string; ledgers: LedgerSettingsRow[] }> {
  return writeJson('/config/ledgers/order', 'PUT', { ledgers });
}

/** One thing that keeps a ledger from being archived (the 409's `references`). */
export type LedgerReference =
  | { kind: 'monarch_profile'; name: string }
  | { kind: 'payment_detection'; company: string }
  | { kind: 'bookings'; count: number }
  | { kind: 'only_ledger' };

/** 409 with `references: LedgerReference[]` while anything points at it. */
export async function archiveLedger(name: string): Promise<{ status: string }> {
  return apiFetch(`/config/ledgers/${encodeURIComponent(name)}/archive`, { method: 'POST' });
}

export async function unarchiveLedger(name: string): Promise<{ status: string }> {
  return apiFetch(`/config/ledgers/${encodeURIComponent(name)}/unarchive`, { method: 'POST' });
}

/** Turning it on moves "use for tax calculations" from any other ledger. */
export async function setTaxLedger(
  name: string,
  enabled: boolean,
): Promise<{ status: string; ledgers: LedgerSettingsRow[] }> {
  return writeJson(`/config/ledgers/${encodeURIComponent(name)}/tax`, 'PUT', { enabled });
}

/** Whether the ledger's transaction list includes transfers. Any number of ledgers can. */
export async function setShowTransfers(
  name: string,
  enabled: boolean,
): Promise<{ status: string; ledgers: LedgerSettingsRow[] }> {
  return writeJson(`/config/ledgers/${encodeURIComponent(name)}/transfers`, 'PUT', { enabled });
}

export interface LedgerRouteInput {
  ledger: string;
  takes: LedgerTakes;
  /** A `money_tags` name; only a tagged route has one. */
  tag?: string;
  /** Required for a tagged route. */
  default_contra?: string;
  hold_model_routing?: boolean;
  /**
   * The ledger's cutover: an imported row dated before it is held or left out
   * there rather than booked. Left out of a write, the stored one is kept;
   * null clears it.
   */
  books_from?: string | null;
}

type StoredRoute = Required<Omit<LedgerRouteInput, 'books_from'>> & {
  books_from?: string | null;
};

export interface LedgerRoute extends StoredRoute {
  archived_at: string | null;
  /** The legacy Monarch profile whose entries this ledger already holds; '' for none. Read-only. */
  adopts_profile?: string;
  /** No ledger file has this name any more. */
  missing: boolean;
  tag_archived: boolean;
}

export interface LedgerRoutesView {
  status: string;
  routes: LedgerRoute[];
  /** The first ledger taking everything because nothing routes; else null. */
  default_route: StoredRoute | null;
}

export async function getLedgerRoutes(): Promise<LedgerRoutesView> {
  return apiFetch('/config/ledger-routes');
}

/** Replaces the whole list; a ledger left out takes nothing. 400 `field` is `routes[i].<field>`. */
export async function replaceLedgerRoutes(routes: LedgerRouteInput[]): Promise<LedgerRoutesView> {
  return writeJson('/config/ledger-routes', 'PUT', { routes });
}

export interface ImportAccountInput {
  source?: string;
  /** The export's account string, matched exactly. */
  source_account?: string;
  label?: string;
  /** Rows dated before it are not imported. `YYYY-MM-DD` or null. */
  starts_on?: string | null;
  /** Rows dated on or after it are not imported. `YYYY-MM-DD` or null. */
  ends_on?: string | null;
  /** The Monarch account this one replaces from `starts_on`. */
  monarch_account?: string;
  enabled?: boolean;
  /** A standard CSV account's one ISO 4217 code; '' takes each row's own. */
  currency?: string;
  /** Contra account per ledger; on an update the whole map is replaced. */
  ledgers?: Record<string, string>;
  /**
   * Another import account's id, ended on this one's `starts_on` in the same
   * write. Not stored; needs `starts_on`.
   */
  replaces?: number;
  /**
   * The tags a rule adds to every row of this account. The rule is written,
   * edited or removed to match; `[]` removes them. Not stored on the account.
   */
  tags?: string[];
}

export interface ImportAccount {
  id: number;
  source: string;
  source_account: string;
  label: string;
  starts_on: string | null;
  ends_on: string | null;
  monarch_account: string;
  enabled: boolean;
  /**
   * The one currency every row must be in (a standard CSV account only);
   * '' takes each row's own, USD when the row names none.
   */
  currency: string;
  /** The tags the enabled rules on this account (`account exact`) add to every row. */
  tags: string[];
  ledgers: Record<string, string>;
  /** Ledgers in `ledgers` that no longer exist. */
  missing_ledgers: string[];
}

/** One side of a source overlap, as the import account was when listed. */
export interface SourceOverlapSide {
  id: number;
  source: string;
  source_account: string;
  label: string;
  starts_on: string | null;
  ends_on: string | null;
}

/**
 * Two enabled import accounts of different sources mapped to one household
 * account over overlapping dates. A notice, not a refusal: both still import,
 * and rows near each other are held as possible duplicates. `from` and
 * `until` are null where the overlap is open.
 */
export interface SourceOverlap {
  ledger: string;
  account: string;
  from: string | null;
  until: string | null;
  import_accounts: SourceOverlapSide[];
}

export async function getImportAccounts(opts?: {
  source?: string;
}): Promise<{ status: string; import_accounts: ImportAccount[]; overlaps?: SourceOverlap[] }> {
  const qs = opts?.source ? `?source=${encodeURIComponent(opts.source)}` : '';
  return apiFetch(`/config/import-accounts${qs}`);
}

/**
 * What saving an import account did with the stored rows that waited on it
 * (a Monarch account the sync met before it was mapped): booked, or skipped
 * by reason (`before_start`, `after_end`, `not_imported`). `skipped` with
 * reason `busy` when an import held the lock; the next sync books them.
 */
export type ImportAccountRebook =
  | { status: 'ok'; booked: number; skipped: Record<string, number> }
  | { status: 'skipped'; reason: string }
  | null;

export async function createImportAccount(
  input: ImportAccountInput & { source: string; source_account: string },
): Promise<{ status: string; import_account: ImportAccount; rebook?: ImportAccountRebook }> {
  return writeJson('/config/import-accounts', 'POST', input);
}

export async function updateImportAccount(
  id: number,
  patch: ImportAccountInput,
): Promise<{ status: string; import_account: ImportAccount; rebook?: ImportAccountRebook }> {
  return writeJson(`/config/import-accounts/${id}`, 'PUT', patch);
}

export async function deleteImportAccount(
  id: number,
): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/config/import-accounts/${id}`, { method: 'DELETE' });
}

// =============================================================================
// Monarch into the transaction store
// =============================================================================
//
// The category conversion turns the Monarch-category `book` rules into
// categories with an account per ledger; the switch moves the Monarch sync
// from the legacy profiles to the store. Both are previewed before they write.
// The switch is one way: nothing here writes `intake_mode` back.

export type MonarchIntakeMode = 'profiles' | 'store';

export interface MonarchIntakeState {
  status: string;
  intake_mode: MonarchIntakeMode;
  /** A Monarch session is stored, from Connections. */
  connected: boolean;
  conversion: { applied: boolean; convertible: number };
  /** The last day the backfill stored, `YYYY-MM-DD`, or null. */
  backfill_through: string | null;
}

export async function getMonarchIntake(): Promise<MonarchIntakeState> {
  return apiFetch('/config/monarch/intake');
}

/** One failed switch precondition. */
export interface SwitchProblem {
  precondition: string;
  message: string;
  accounts?: string[];
  rule_ids?: number[];
}

export interface SwitchNotice {
  kind: string;
  message: string;
}

/** One Monarch account, with what its import account books or would book. */
export interface SwitchAccountProposal {
  /** Monarch's account id; null for an account-map name no fetched row showed. */
  source_account: string | null;
  label: string;
  /** Seen in a row of the lookback window. */
  seen: boolean;
  import_account_id: number | null;
  enabled: boolean | null;
  /** Its account per ledger, suggestions included. */
  ledgers: Record<string, string>;
  /** The ledgers in `ledgers` that are suggestions rather than stored. */
  suggested: string[];
  /** It has an import account with a household account, or a disabled one. */
  ready: boolean;
}

/** One field of a route the user set that the switch changes. */
export interface SwitchRouteChange {
  field: 'takes' | 'tag' | 'default_contra' | 'hold_model_routing';
  before: string | boolean;
  after: string | boolean;
}

export interface SwitchRoute {
  ledger: string;
  takes: LedgerTakes;
  tag: string;
  default_contra: string;
  hold_model_routing: boolean;
  books_from: string | null;
  adopts_profile: string;
  /** Empty for a ledger whose route the user had not set, or one left as it was. */
  changes: SwitchRouteChange[];
}

export interface SwitchPlan {
  status: string;
  dry_run: true;
  ready: boolean;
  problems: SwitchProblem[];
  notices: SwitchNotice[];
  cutover: string;
  household: string | null;
  routes: SwitchRoute[];
  accounts: SwitchAccountProposal[];
  /** A Monarch include tag and the route tags of the ledgers it books into. */
  include_rules: { tag: string; adds: string[] }[];
  rescope: { id: number; name: string; ledger: string }[];
  first_sync: { fetched: number; counts?: Record<string, number> };
  resync: { rows: number };
}

export interface SwitchResult {
  /** `partial` when booking the stored rows again did not finish; the next sync finishes it. */
  status: 'ok' | 'partial';
  error?: string;
  dry_run: false;
  intake_mode: 'store';
  cutover: string;
  household: string;
  notices: SwitchNotice[];
}

export interface SwitchInput {
  /** `YYYY-MM-DD`, on or before today; today when left out. */
  cutover?: string;
  household?: string;
}

/**
 * The switch's plan, written nowhere. 400 with `field: 'cutover'` for a bad or
 * future date, 502 when Monarch did not answer.
 */
export async function planMonarchSwitch(input: SwitchInput): Promise<SwitchPlan> {
  const resp = await writeJson<{ status: string; result: SwitchPlan }>(
    '/config/monarch/switch',
    'POST',
    { ...input, dry_run: true },
  );
  return resp.result;
}

/** 409 with `problems: SwitchProblem[]` when a check fails, and while an import runs. */
export async function applyMonarchSwitch(input: SwitchInput): Promise<SwitchResult> {
  const resp = await writeJson<{ status: string; result: SwitchResult }>(
    '/config/monarch/switch',
    'POST',
    { ...input, dry_run: false },
  );
  return resp.result;
}

/** The category an entry converts into: an existing one (`id`), or a new one (`id: null`). */
export interface ConversionCategory {
  id: number | null;
  name: string;
  group_name: string;
  kind: CategoryKind;
  label: string;
}

export interface ConversionEntry {
  /** The Monarch category names collapsed into this entry. */
  monarch_names: string[];
  category: ConversionCategory;
  /** The category's default account: what a ledger with no account of its own books. */
  account: string;
  /** Lowercased ledger → the account the replaced rules booked there. */
  ledger_accounts: Record<string, string>;
  /** The rules it replaces, each with the `updated_at` the proposal read. */
  rule_ids: { id: number; updated_at: string }[];
}

export type ConversionSkipReason = 'disabled' | 'conditions' | 'actions' | 'no_ledger';

export interface ConversionProposal {
  /** When the conversion was applied, or null. */
  converted_at: string | null;
  ledgers: string[];
  entries: ConversionEntry[];
  not_converted: { id: number; reason: ConversionSkipReason }[];
}

/** One case the converted rules would book differently (a 400's `cases`). */
export interface ConversionCase {
  reason: string;
  monarch_category?: string;
  ledger?: string;
  was?: string;
  would_be?: string;
  rows?: number;
  by_rule?: number;
  category_id?: number;
  rule_ids?: number[];
}

export interface ConversionResult {
  converted: number;
  categories_created: number[];
  categories_updated: number[];
  fidelity_repointed: number;
  converted_at: string;
}

export async function getMonarchConversion(): Promise<ConversionProposal> {
  const resp = await apiFetch<{ status: string; proposal: ConversionProposal }>(
    '/config/categories/convert-monarch',
  );
  return resp.proposal;
}

/**
 * The checks over an edited plan, writing nothing. 409 for a rule changed
 * since the proposal; 400 with `cases` for a case that would book
 * differently, or with `field` for a malformed plan.
 */
export async function checkMonarchConversion(entries: ConversionEntry[]): Promise<{
  checked: boolean;
  rules: number;
  rows_checked: number;
}> {
  const resp = await writeJson<{
    status: string;
    result: { checked: boolean; rules: number; rows_checked: number };
  }>('/config/categories/convert-monarch', 'POST', { plan: { entries }, check: true });
  return resp.result;
}

/** The checks, then the conversion in one transaction. Refuses as the check does. */
export async function applyMonarchConversion(
  entries: ConversionEntry[],
): Promise<ConversionResult> {
  const resp = await writeJson<{ status: string; result: ConversionResult }>(
    '/config/categories/convert-monarch',
    'POST',
    { plan: { entries } },
  );
  return resp.result;
}

// =============================================================================
// Transaction import
// =============================================================================
//
// One upload is one batch. Staging previews it and writes no ledger; commit
// stores, classifies and books every row it can, and the classifier refines
// the rest in the daemon afterwards. Errors: 400 (staging refusal, validation
// with `field`), 404, 409 (`unmapped_accounts`, or `busy: true` while another
// import runs), 413 over 25 MiB.

export type ClassMethod = 'user' | 'rule' | 'seed' | 'model' | 'none';
export type ModelState = '' | 'pending' | 'running' | 'done' | 'failed';
export type ReviewFlag =
  | 'possible_duplicate'
  | 'unmapped_account'
  | 'source_changed'
  | 'source_missing'
  | 'held'
  | 'model_unsure'
  | 'uncategorized'
  | 'model'
  | 'diverged'
  | 'split_unfit';

/**
 * One part of a split: a percent or a fixed amount of the transaction, or the
 * one `rest` part, which takes what is left. Shares are strings with at most
 * two decimal places, written positive; the transaction's sign applies to
 * every part. A part with no `category_id` books to the row's category,
 * `tags` add to the row's tags for this part (a tag a ledger routes on sends
 * the part there), and `skip_ledgers` keeps this part out of those ledgers.
 * The server leaves out an empty list or an unset category.
 */
export interface SplitPart {
  percent?: string;
  amount?: string;
  rest?: true;
  category_id?: number;
  tags?: string[];
  skip_ledgers?: string[];
}

export interface BookingResult {
  appended: number;
  replaced: number;
  unchanged: number;
  removed: number;
  held: number;
  adopted: number;
  diverged: number;
  /** Entries the old Monarch sync booked, left as they are. */
  legacy?: number;
  /** Rows dated before a ledger's cutover, left out of it. */
  excluded?: number;
  waiting_duplicates: number;
  /** Rows on an account no import account maps yet. */
  waiting_unmapped?: number;
  archived: Record<string, number>;
  missing: Record<string, number>;
  /** A ledger's errors when its write was refused; none of its changes were made. */
  failed: Record<string, string[]>;
  warnings: string[];
}

export interface ParseError {
  line: number;
  column: string;
  message: string;
}

/** The classifier's progress over a batch's rows. */
export interface ModelCounts {
  pending: number;
  done: number;
  failed: number;
  updated: number;
}

/** `file` is an uploaded export; `sync` and `backfill` come from the Monarch API and have no undo. */
export type ImportBatchKind = 'file' | 'sync' | 'backfill';

export interface ImportBatch {
  id: number;
  source: string;
  source_label: string;
  kind: ImportBatchKind;
  filename: string;
  sha256: string;
  /** `undoing` while an undo runs, or after one was cut short: undo it again. */
  state: 'staged' | 'committed' | 'undoing' | 'undone';
  model_state: ModelState;
  created_at: string;
  committed_at: string | null;
  /** When the daily sweep may delete a staged batch; null once committed. */
  expires_at?: string | null;
  counts: {
    rows?: number;
    renamed_by_fidelity?: number;
    title?: string;
    parse_errors?: ParseError[];
    inserted?: number;
    already_imported?: number;
    before_start?: number;
    not_imported?: number;
    possible_duplicates?: number;
    uncategorized?: number;
    by_method?: Partial<Record<ClassMethod, number>>;
    booking?: BookingResult;
    model?: ModelCounts;
  };
  model: ModelCounts | null;
  /** The statement this batch was converted from; null for a file staged as it was. */
  conversion?: ConversionRef | null;
}

/** Where a staged standard CSV came from: the conversion, its method and the original file. */
export interface ConversionRef {
  id: number;
  method: ConversionMethod;
  filename: string;
  sha256: string;
  layout_id: number | null;
}

export interface ImportClassification {
  class_method: ClassMethod;
  payee: string | null;
  category_id: number | null;
  category_label: string | null;
  tags: string[];
  notes: string | null;
  skip: boolean;
  skip_ledgers: string[];
  /** `[]` for a row booked whole. */
  splits: SplitPart[];
  rule_ids: number[];
}

export interface PreviewRow {
  n: number;
  date: string;
  description: string;
  /** Decimal string, expenses negative. */
  amount: string;
  /** The ISO 4217 code the amount is in. */
  currency: string;
  source_account: string;
  src_category: string;
  src_subcategory: string;
  src_type: string;
  state: 'new' | 'possible_duplicate';
  duplicate_of: { kind: 'import' | 'monarch'; id: number } | null;
  classification: ImportClassification;
  ledgers: { ledger: string; held: boolean }[];
}

export interface ImportPreviewCounts {
  unmapped: number;
  not_imported: number;
  before_start: number;
  already_imported: number;
  possible_duplicate: number;
  new: number;
  rows: number;
  parse_errors: number;
  renamed_by_fidelity: number;
}

export interface UnmappedAccount {
  source_account: string;
  rows: number;
  first_date: string;
  last_date: string;
}

export interface ImportPreview {
  batch_id: number;
  source: string;
  filename: string;
  title: string;
  sha256: string;
  created_at: string;
  /** When a committed batch had the same file; committing again stores nothing. */
  previously_imported_at: string | null;
  counts: ImportPreviewCounts;
  rows: PreviewRow[];
  unmapped_accounts: UnmappedAccount[];
  not_imported: { source_account: string; label: string; rows: number }[];
  parse_errors: ParseError[];
  notices: string[];
  conversion?: ConversionRef | null;
}

export interface ImportCommitResult {
  batch_id: number;
  inserted: number;
  already_imported: number;
  before_start: number;
  not_imported: number;
  possible_duplicates: number;
  uncategorized: number;
  by_method: Partial<Record<ClassMethod, number>>;
  parse_errors: ParseError[];
  booking: BookingResult;
}

export interface AccountMapping {
  source_account: string;
  label?: string;
  ledgers?: Record<string, string>;
  starts_on?: string | null;
  ends_on?: string | null;
  monarch_account?: string;
  enabled?: boolean;
  /** Another import account's id, ended on this one's `starts_on`. */
  replaces?: number;
}

/** A staged batch: what uploading a file a store source reads answers, and staging a conversion. */
export interface StagedImport {
  status: string;
  batch_id: number;
  batch: ImportBatch;
  preview: ImportPreview;
}

/** Any other statement: converted here (`done`) or waiting on the daemon's model (`pending`). */
export interface ConversionAnswer {
  status: string;
  conversion: Conversion;
}

export type ImportAnswer = StagedImport | ConversionAnswer;

export function isConversionAnswer(answer: ImportAnswer): answer is ConversionAnswer {
  return 'conversion' in answer && !('batch' in answer);
}

/**
 * Upload a statement. Writes no ledger. A file a store source reads is staged
 * at once; any other answers a conversion. 400 for a file of a source the
 * store does not read, 422 for one nothing reads or that needs the model
 * while it is off, 429 while three statements are already being read.
 */
export async function stageTransactionImport(
  file: File,
  opts?: { source?: string },
): Promise<ImportAnswer> {
  const qs = opts?.source ? `?source=${encodeURIComponent(opts.source)}` : '';
  const form = new FormData();
  form.append('file', file);
  return apiFetch(`/transactions/import${qs}`, { method: 'POST', body: form });
}

/** The preview while staged (null afterwards), and the batch's counts. */
export async function getTransactionImport(
  batchId: number,
  limits?: RequestLimits,
): Promise<{ status: string; batch: ImportBatch; preview: ImportPreview | null }> {
  return apiFetch(`/transactions/import/${batchId}`, undefined, limits);
}

/** 409 with `unmapped_accounts` while any account in the batch is unmapped. */
export async function commitTransactionImport(
  batchId: number,
  accountMappings?: AccountMapping[],
): Promise<{
  status: string;
  batch: ImportBatch;
  result: ImportCommitResult;
  mapped_accounts: number[];
  classifier_queued: boolean;
}> {
  return writeJson(
    `/transactions/import/${batchId}/commit`,
    'POST',
    accountMappings ? { account_mappings: accountMappings } : {},
  );
}

/** Book a committed batch's rows again after a ledger refused them. */
export async function retryTransactionImport(
  batchId: number,
): Promise<{ status: string; batch: ImportBatch; booking: BookingResult }> {
  return apiFetch(`/transactions/import/${batchId}/retry`, { method: 'POST' });
}

export interface ImportUndoResult {
  batch_id: number;
  state: 'deleted' | 'undone' | 'committed';
  deleted: number;
  /** Rows kept: reclassified by the user, edited in a ledger, or a ledger that refused. */
  kept: { id: number; reason: 'user' | 'diverged' | 'ledger_missing' | 'ledger_error' }[];
  failed: Record<string, string[]>;
}

/**
 * `batches` are past staging (file imports, Monarch syncs and backfill months);
 * `waiting` were previewed and neither committed nor discarded. Newest first.
 */
export async function getRecentTransactionImports(opts?: {
  limit?: number;
}): Promise<{ status: string; batches: ImportBatch[]; waiting?: ImportBatch[] }> {
  const qs = opts?.limit != null ? `?limit=${opts.limit}` : '';
  return apiFetch(`/transactions/import${qs}`);
}

/** Delete a staged batch. 409 when it was committed meanwhile, which keeps it. */
export async function discardTransactionImport(
  batchId: number,
): Promise<{ status: string; result: ImportUndoResult }> {
  return apiFetch(`/transactions/import/${batchId}/discard`, { method: 'POST' });
}

/**
 * Undo a committed batch; a staged one is simply deleted. 409 for a Monarch
 * sync or backfill batch: the next sync would store the same rows again.
 */
export async function undoTransactionImport(
  batchId: number,
): Promise<{ status: string; result: ImportUndoResult }> {
  return apiFetch(`/transactions/import/${batchId}`, { method: 'DELETE' });
}

// Statement conversion: any other file turned into a standard CSV before staging.
// Not the Monarch category conversion above (`ConversionProposal` and its kin).

export type ConversionState = 'pending' | 'running' | 'done' | 'failed' | 'staged';
/** Empty until a run has produced rows. */
export type ConversionMethod = '' | 'layout' | 'model_layout' | 'ofx' | 'pdf';
export type ConversionKind = 'ofx' | 'pdf' | 'delimited' | 'xlsx';

/** Whether a running balance column agrees with the amounts, read in file order. */
export type BalanceCheck = 'consistent' | 'reversed' | 'inconsistent' | 'unavailable';

/** A statement's opening and closing balances against the sum of its rows (PDF; OFX has a closing balance only). */
export interface Reconciliation {
  state: 'reconciled' | 'mismatch' | 'unavailable';
  opening: string | null;
  closing: string | null;
  difference: string | null;
  kind: 'bank' | 'card' | null;
}

/**
 * What a conversion found, shown before the preview. Aggregates and
 * positions only: no message names a row's description or amount.
 */
export interface ConversionChecks {
  rows?: number;
  errors?: ParseError[];
  first_date?: string | null;
  last_date?: string | null;
  outflow_count?: number;
  /** Decimal string, negative. */
  outflow_total?: string;
  inflow_count?: number;
  inflow_total?: string;
  balance_check?: BalanceCheck;
  reconciliation?: Reconciliation;
  /** PDF rows left out because their amount was not on the page they named. */
  ungrounded?: { page: number; message: string }[];
  period?: { start: string; end: string } | null;
  outside_period?: number;
  /** PDF pages read. */
  pages?: number;
  accounts_in_file?: boolean;
  account_hint?: string;
  warnings?: string[];
}

/** One converted row, in the standard CSV's columns; an optional column may be absent. */
export interface ConversionRow {
  date: string;
  /** Decimal string, money leaving the account negative. */
  amount: string;
  description: string;
  /** Empty when the statement names no account. */
  account: string;
  [column: string]: string;
}

export interface Conversion {
  id: number;
  filename: string;
  kind: ConversionKind;
  state: ConversionState;
  method: ConversionMethod;
  /** The model's name for the layout, or the saved layout's label. */
  label: string;
  layout_id: number | null;
  /** Why a `failed` conversion failed, safe to show. */
  error: string;
  batch_id: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  checks: ConversionChecks;
  /** The file names each row's account, so the page asks for none. */
  accounts_in_file: boolean;
  /** The saved layout's account, or the converter's guess from the file. */
  account_hint: string;
  /** The first 20 rows. */
  rows: ConversionRow[];
  /** When a committed import came from the same original file. */
  previously_imported_at: string | null;
}

/** Fields of `POST /transactions/conversions/{id}/stage`. */
export interface StageConversionInput {
  /** Fills every row; ignored when the file names its accounts. */
  account?: string;
  flip_signs?: boolean;
  /** For a layout the model wrote: save it for the next file with this header (default true). */
  remember_layout?: boolean;
  layout_label?: string;
}

/** The page polls this while the daemon reads the statement. 404 once cancelled. */
export async function getConversion(id: number, limits?: RequestLimits): Promise<ConversionAnswer> {
  return apiFetch(`/transactions/conversions/${id}`, undefined, limits);
}

/**
 * Stage a `done` conversion as a standard CSV batch; answers as an upload of a
 * native file does. 409 when it is not `done` (a second stage among them),
 * 422 for a missing or multi-line account.
 */
export async function stageConversion(
  id: number,
  input: StageConversionInput,
): Promise<StagedImport> {
  return writeJson(`/transactions/conversions/${id}/stage`, 'POST', input);
}

/** Cancel a conversion; a staged one is refused (discard its preview instead). */
export async function cancelConversion(id: number): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/transactions/conversions/${id}`, { method: 'DELETE' });
}

/**
 * The download link for a conversion's rows as a standard CSV, with the
 * account and the sign applied as staging would apply them. A blank account
 * leaves the column empty.
 */
export function conversionCsvUrl(
  id: number,
  opts: { account?: string; flipSigns?: boolean } = {},
): string {
  const params = new URLSearchParams();
  if (opts.account?.trim()) params.set('account', opts.account.trim());
  if (opts.flipSigns) params.set('flip_signs', 'true');
  const qs = params.toString();
  return `${base}/api/money/transactions/conversions/${id}/csv${qs ? '?' + qs : ''}`;
}

/** A saved file layout: how a bank's delimited export is read, keyed by its header. */
export interface ImportLayout {
  id: number;
  label: string;
  /** The account the conversion step pre-fills for the next file; empty for none. */
  account: string;
  created_at: string;
  last_used_at: string | null;
  use_count: number;
}

/** Saved file layouts, most recently used first. */
export async function getImportLayouts(): Promise<{ status: string; layouts: ImportLayout[] }> {
  return apiFetch('/config/import-layouts');
}

/** Rename a layout or change its account. 400 with `field`, 422 for a label that is not one line. */
export async function updateImportLayout(
  id: number,
  fields: { label?: string; account?: string },
): Promise<{ status: string; layout: ImportLayout }> {
  return writeJson(`/config/import-layouts/${id}`, 'PATCH', fields);
}

/** Delete a layout; the next file with its header goes to the model again. */
export async function deleteImportLayout(
  id: number,
): Promise<{ status: string; removed: boolean }> {
  return apiFetch(`/config/import-layouts/${id}`, { method: 'DELETE' });
}

// Imported rows: the review queue and reclassification.

/**
 * One field Monarch changed on a stored row, keyed by its column
 * (`txn_date`, `amount`, `src_payee`, `src_tags_json` as JSON text, ...):
 * the first old value and the last new one.
 */
export interface SourceFieldChange {
  old: string | null;
  new: string | null;
}

/**
 * Why a change from Monarch wants a decision: the user had classified the
 * row, or a ledger's entry is one Istota does not rewrite (edited by hand,
 * or booked by the old Monarch sync).
 */
export type SourceChangeReason =
  | { reason: 'user_classified' }
  | { reason: 'diverged_entry'; ledger: string }
  | { reason: 'legacy_entry'; ledger: string };

/** What each review flag a row carries has to say, keyed by flag. */
export interface ReviewDetail {
  source_changed?: {
    changes: Record<string, SourceFieldChange>;
    reasons: SourceChangeReason[];
    at: string;
  };
  /** `replaced_by` is the row Monarch re-created this one as. */
  source_missing?: { since: string; replaced_by?: number };
  possible_duplicate?: { kind: 'replaced'; id: number };
  /** The transaction's amount and what the split's parts before `rest` take, unsigned. */
  split_unfit?: { total: string; fixed: string };
  /**
   * By ledger, why it refuses the row's currency, with the `held` flag: the
   * account whose `open` does not take it and the currencies it does, or the
   * `commodity` directive the ledger's check_commodity plugin finds missing.
   */
  currency_not_allowed?: Record<string, CurrencyRefusal>;
}

export type CurrencyRefusal =
  | { account: string; currency: string; allowed: string[] }
  | { directive: 'commodity'; currency: string };

export interface ImportedTransaction {
  id: number;
  batch_id: number;
  source: string;
  source_account: string;
  /** The account as the source names it, where `source_account` is an id (Monarch); else ''. */
  source_account_name: string;
  account_label: string;
  date: string;
  amount: string;
  /** The ISO 4217 code the amount is in. */
  currency: string;
  description: string;
  /** The payee the source gave (Monarch's merchant), apart from any rename; may be ''. */
  src_payee: string;
  src_category: string;
  src_subcategory: string;
  src_type: string;
  payee: string | null;
  category_id: number | null;
  category_label: string | null;
  tags: string[];
  notes: string | null;
  skip: boolean;
  skip_ledgers: string[];
  /** The row's split as classified; `[]` for a row booked whole. */
  splits: SplitPart[];
  /** Ledgers the user booked the row into past their cutover or a hold ("Book into"). */
  book_into: string[];
  class_method: ClassMethod;
  rule_ids: number[];
  model_state: ModelState;
  model: {
    category_id: number | null;
    tags: string[];
    payee: string | null;
    keyword: string | null;
    confidence: number;
    reason: string;
  } | null;
  review_flags: ReviewFlag[];
  /** Only for the flags the row carries now. */
  review_detail: ReviewDetail;
  confirmed_at: string | null;
  created_at: string;
  updated_at: string;
  bookings: ImportedBooking[];
  /**
   * What a possible duplicate may duplicate. `replaced` is the row Monarch
   * re-created this one from, under a new id.
   */
  duplicate_of: {
    kind: 'import' | 'monarch' | 'replaced';
    id: number;
    source?: string;
    date: string;
    description: string;
    amount: string;
    posted_account?: string;
  } | null;
}

export interface ImportedBooking {
  ledger: string;
  state: BookingState;
  /** Why it is held or excluded; '' otherwise. */
  reason: BookingReason;
  entry_id: string | null;
  posting_account: string | null;
  contra_account: string | null;
  booked_at: string | null;
  /**
   * The entry as the ledger holds it now, on a diverged booking whose edit
   * is not yet accepted; null otherwise.
   */
  in_ledger?: LedgerEntryView | null;
  /**
   * A split row's entry as written: each posting with its amount, signed as
   * the posting line is (an expense positive), and `amount`, their sum, which
   * is less than the row's for a ledger that takes a share. Null for a row
   * booked whole.
   */
  postings?: { account: string; amount: string }[] | null;
  amount?: string | null;
}

/**
 * An entry read from a ledger by its id: `present` with its posting
 * accounts and header, `missing` (deleted by hand), `ambiguous` (more than
 * one entry carries the id) or `unreadable`. On a review row, `differs`
 * lists each header field where the ledger's entry and the stored row's
 * own entry disagree.
 */
export interface LedgerEntryView {
  status: 'present' | 'missing' | 'ambiguous' | 'unreadable';
  accounts: string[];
  payee?: string;
  narration?: string;
  tags?: string[];
  differs?: LedgerEntryDifference[];
}

export type LedgerEntryDifference =
  | { field: 'payee' | 'narration'; stored: string; ledger: string }
  | { field: 'tags'; stored: string[]; ledger: string[] };

/**
 * What "Reset the ledger entry" would do in one ledger. `replace` rewrites
 * the entry from the row's classification; `remove` takes it out where the
 * row no longer routes; `book` books it again where it was deleted by hand;
 * `held`, `excluded` and `legacy` write nothing, the ledger not taking it
 * now; `none` writes nothing, `reason` saying why.
 */
export interface ResetPreviewLedger {
  ledger: string;
  accepted: boolean;
  stored: { posting_account: string | null; contra_account: string | null };
  in_ledger: LedgerEntryView;
  action: 'replace' | 'remove' | 'book' | 'held' | 'excluded' | 'legacy' | 'none';
  reason: BookingReason | 'blocked' | 'no_contra' | 'ambiguous' | 'unreadable' | 'gone';
  entry: string | null;
  posting_account: string | null;
  contra_account: string | null;
}

export interface ResetPreview {
  status: string;
  /**
   * Reset leaves the row alone while it is a possible duplicate, on an
   * account no import account maps, or in an import being undone.
   */
  blocked: 'possible_duplicate' | 'unmapped_account' | 'undoing' | null;
  ledgers: ResetPreviewLedger[];
}

/** What `resetImportedTransaction(id, 'ledger')` would write, per diverged booking. Writes nothing. */
export async function previewResetImportedTransaction(id: number): Promise<ResetPreview> {
  return apiFetch(`/transactions/imported/${id}/reset-preview`);
}

export interface ReclassifyInput {
  payee?: string | null;
  category_id?: number | null;
  tags?: string[];
  notes?: string | null;
  skip?: boolean;
  skip_ledgers?: string[];
  /**
   * Replaces the row's split; `[]` books it whole again. A split whose fixed
   * amounts take more than the transaction is a 400 with `field`
   * `splits[n].amount`, and any other refused part names its own path.
   */
  splits?: SplitPart[];
}

/** `flag` is a review flag or `any`; absent lists every stored row. */
export async function getImportedTransactions(opts?: {
  flag?: ReviewFlag | 'any';
  batch?: number;
  /** Only rows booked, held or excluded in this ledger. */
  ledger?: string;
  limit?: number;
  offset?: number;
}): Promise<{ status: string; total: number; transactions: ImportedTransaction[] }> {
  const params = new URLSearchParams();
  if (opts?.flag) params.set('flag', opts.flag);
  if (opts?.batch != null) params.set('batch', String(opts.batch));
  if (opts?.ledger) params.set('ledger', opts.ledger);
  if (opts?.limit != null) params.set('limit', String(opts.limit));
  if (opts?.offset != null) params.set('offset', String(opts.offset));
  const qs = params.toString();
  return apiFetch(`/transactions/imported${qs ? '?' + qs : ''}`);
}

/** Counts per flag; `total` is the rows with any flag (the Review badge). */
export async function getImportedSummary(): Promise<{
  status: string;
  counts: Record<ReviewFlag, number> & { total: number; stored: number };
}> {
  return apiFetch('/transactions/imported/summary');
}

export async function getImportedTransaction(
  id: number,
): Promise<{ status: string; transaction: ImportedTransaction }> {
  return apiFetch(`/transactions/imported/${id}`);
}

export async function reclassifyImportedTransaction(
  id: number,
  changes: ReclassifyInput,
): Promise<{ status: string; transaction: ImportedTransaction; booking: BookingResult }> {
  return writeJson(`/transactions/imported/${id}`, 'PATCH', changes);
}

export interface ReclassifyPreview {
  status: string;
  classification: Omit<ImportClassification, 'class_method' | 'rule_ids'>;
  waiting_duplicate: boolean;
  /**
   * Each ledger the row routes into. `legacy` (the old Monarch sync's entry)
   * and `diverged` are left as they are; `held` and `excluded` carry their
   * `reason`, and a reclassify releases neither: only Book into does.
   */
  ledgers: {
    ledger: string;
    action: 'append' | 'replace' | 'diverged' | 'legacy' | 'held' | 'excluded';
    reason: BookingReason;
    entry: string | null;
    posting_account: string | null;
    contra_account: string | null;
  }[];
  removed_from: string[];
  archived: string[];
  missing: string[];
}

/** The classification and each ledger's entry the changes would give. Writes nothing. */
export async function previewImportedTransaction(
  id: number,
  changes: ReclassifyInput,
): Promise<ReclassifyPreview> {
  return writeJson(`/transactions/imported/${id}/preview`, 'POST', changes);
}

/** Confirms the row (and `ids`), booking held routings. */
export async function acceptImportedTransactions(
  id: number,
  ids?: number[],
): Promise<{ status: string; transactions: ImportedTransaction[]; booking: BookingResult }> {
  return writeJson(`/transactions/imported/${id}/accept`, 'POST', ids ? { ids } : {});
}

/**
 * `book` books it as it stands (for a row Monarch re-created, "Keep both"),
 * `discard` skips it everywhere, and `replace` ("Use the new one") is only for
 * a re-created row: it books and the old one is skipped.
 */
export type DuplicateDecision = 'book' | 'discard' | 'replace';

export async function decideImportedDuplicate(
  id: number,
  decision: DuplicateDecision,
): Promise<{ status: string; transaction: ImportedTransaction; booking: BookingResult }> {
  return writeJson(`/transactions/imported/${id}/duplicate`, 'POST', { decision });
}

/**
 * "Book into <ledger>": books the row (and `ids`) there past the ledger's
 * cutover and any hold, through every later reclassify. 409 when a row does
 * not route into the ledger or its entry there is the old Monarch sync's;
 * then no row is changed.
 */
export async function bookImportedInto(
  id: number,
  ledger: string,
  ids?: number[],
): Promise<{ status: string; transactions: ImportedTransaction[]; booking: BookingResult }> {
  return writeJson(`/transactions/imported/${id}/book-into`, 'POST', {
    ledger,
    ...(ids ? { ids } : {}),
  });
}

/** "Leave out of <ledger>": keeps the row (and `ids`) out of it for good. 409 as Book into. */
export async function leaveImportedOutOf(
  id: number,
  ledger: string,
  ids?: number[],
): Promise<{ status: string; transactions: ImportedTransaction[]; booking: BookingResult }> {
  return writeJson(`/transactions/imported/${id}/leave-out`, 'POST', {
    ledger,
    ...(ids ? { ids } : {}),
  });
}

/** `ledger` rewrites diverged entries; `rules` recomputes the classification. */
export async function resetImportedTransaction(
  id: number,
  to: 'ledger' | 'rules',
): Promise<{ status: string; transaction: ImportedTransaction; booking: BookingResult }> {
  return writeJson(`/transactions/imported/${id}/reset`, 'POST', { to });
}

/** 409 while the classifier is switched off. */
/** Send the failed and uncategorized rows to the classifier again. */
export async function classifyImportsAgain(): Promise<{
  status: string;
  requeued: number;
  batches: number[];
  queued: number;
}> {
  return apiFetch('/transactions/imported/classify-again', { method: 'POST' });
}

interface RuleApplySide {
  category_id: number | null;
  category_label: string | null;
  tags: string[];
  payee: string | null;
}

export interface RuleApplyBooking {
  posting: string;
  contra: string | null;
  /** A split row's postings, signed as the posting lines carry them. */
  postings?: { account: string; amount: string }[];
  /** A split row's entry sum, signed like its postings. */
  amount?: string;
}

export type RuleApplyKind =
  | 'tag_added'
  | 'category_changed'
  | 'payee_changed'
  | 'notes_changed'
  | 'skipped'
  | 'split_changed'
  /** The rule's split does not fit the row; it waits, its entries left as they are. */
  | 'split_unfit';

export interface RuleApplyChange {
  id: number;
  date: string;
  description: string;
  amount: string;
  source: string;
  /** A row the user classified; only the rule's tags reach it. */
  user: boolean;
  kinds: RuleApplyKind[];
  before: RuleApplySide;
  after: RuleApplySide;
  notes: { before: string | null; after: string | null };
  /** Each ledger whose postings or contra move; null where it books nowhere. */
  bookings: { ledger: string; before: RuleApplyBooking | null; after: RuleApplyBooking | null }[];
}

export interface RuleApplySummary {
  tag_added: number;
  category_changed: number;
  payee_changed: number;
  notes_changed: number;
  skipped: number;
  split_changed: number;
  split_unfit: number;
  booking_moved: Record<string, number>;
  /** Rows the user classified that the rule touches (with `includeUser`). */
  user_rows: number;
  /** Rows the user classified that the rule matches and leaves alone. */
  user_rows_left: number;
}

export interface RuleApplyResult {
  status: string;
  rule_id: number;
  dry_run: boolean;
  include_user: boolean;
  /** Rows the rule's conditions match, user rows included. */
  in_scope: number;
  changed: number;
  summary: RuleApplySummary;
  /** One page of the changes, `offset` onward. */
  changes: RuleApplyChange[];
  limit: number;
  offset: number;
  /** What applying must send back. */
  token: string;
  booking: BookingResult | null;
}

/**
 * Apply one rule's own actions to the imported rows it matches. A dry run
 * changes nothing and answers a page of changes and a `token`; applying needs
 * the token, and answers 409 with `stale` when the rows changed since.
 */
export async function applyTransactionRule(
  id: number,
  opts: {
    dryRun: boolean;
    includeUser?: boolean;
    limit?: number;
    offset?: number;
    token?: string;
  },
): Promise<RuleApplyResult> {
  const body: Record<string, unknown> = { dry_run: opts.dryRun };
  if (opts.includeUser) body.include_user = true;
  if (opts.limit !== undefined) body.limit = opts.limit;
  if (opts.offset !== undefined) body.offset = opts.offset;
  if (opts.token !== undefined) body.token = opts.token;
  return writeJson(`/config/transaction-rules/${id}/apply`, 'POST', body);
}
