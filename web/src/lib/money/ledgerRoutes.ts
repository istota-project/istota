import type { LedgerRouteInput, LedgerRoutesView, LedgerTakes } from './api';

/** What one ledger takes from imports, as the ledger's settings page edits it. */
export interface RouteForm {
  takes: LedgerTakes;
  tag: string;
  default_contra: string;
  hold_model_routing: boolean;
  /** `YYYY-MM-DD`, or '' for no cutover. */
  books_from: string;
}

export const ROUTE_FIELDS = [
  'takes',
  'tag',
  'default_contra',
  'hold_model_routing',
  'books_from',
] as const satisfies readonly (keyof RouteForm)[];

/**
 * One ledger's route as stored now, with only the fields the user changed laid
 * over it, so a page open for a while does not send back an old value.
 */
export function mergedRoute(
  view: LedgerRoutesView,
  ledger: string,
  changed: Partial<RouteForm>,
): RouteForm {
  const stored =
    view.routes.find((r) => r.ledger === ledger) ??
    (view.default_route?.ledger === ledger ? view.default_route : null);
  const form: RouteForm = {
    takes: stored?.takes ?? 'none',
    tag: stored?.tag ?? '',
    default_contra: stored?.default_contra ?? '',
    hold_model_routing: stored?.hold_model_routing ?? true,
    books_from: stored?.books_from ?? '',
  };
  for (const field of ROUTE_FIELDS) {
    if (field in changed) Object.assign(form, { [field]: changed[field] });
  }
  return form;
}

/** Whether another ledger routes, archived ones aside: with none, the first ledger takes everything. */
export function othersRoute(view: LedgerRoutesView, ledger: string): boolean {
  return view.routes.some((r) => r.ledger !== ledger && !r.archived_at);
}

/**
 * The whole route list with one ledger's route replaced, as the PUT takes it.
 * That ledger's route goes last, and is left out when it takes nothing.
 *
 * While nothing routes, the first ledger takes everything by default; a first
 * route written for another ledger writes that default down too, or it would
 * stop taking anything the moment the other ledger started. `books_from` goes
 * out only when it changed: a route sent without it keeps the stored one.
 */
export function routesWithLedger(
  view: LedgerRoutesView,
  ledger: string,
  form: RouteForm,
  booksFromChanged: boolean,
): LedgerRouteInput[] {
  const others = view.routes.filter((r) => r.ledger !== ledger);
  if (view.default_route && view.default_route.ledger !== ledger) {
    others.push({ ...view.default_route, archived_at: null, missing: false, tag_archived: false });
  }
  const routes: LedgerRouteInput[] = others.map((r) => ({
    ledger: r.ledger,
    takes: r.takes,
    tag: r.tag,
    default_contra: r.default_contra,
    hold_model_routing: r.hold_model_routing,
  }));
  if (form.takes === 'none') return routes;
  const route: LedgerRouteInput = {
    ledger,
    takes: form.takes,
    tag: form.takes === 'tagged' ? form.tag : '',
    default_contra: form.default_contra.trim(),
    hold_model_routing: form.hold_model_routing,
  };
  if (booksFromChanged) route.books_from = form.books_from || null;
  routes.push(route);
  return routes;
}

/**
 * The form field a refused `routes[i].<field>` names, or null when it names
 * another ledger's route or a field the form does not show.
 */
export function refusedRouteField(field: string, routes: LedgerRouteInput[], ledger: string) {
  const match = field.match(/^routes\[(\d+)\]\.(\w+)$/);
  if (!match || routes[Number(match[1])]?.ledger !== ledger) return null;
  return ROUTE_FIELDS.find((name) => name === match[2]) ?? null;
}
