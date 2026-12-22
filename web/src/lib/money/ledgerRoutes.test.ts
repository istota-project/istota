import { describe, expect, it } from 'vitest';
import type { LedgerRoutesView } from './api';
import { refusedRouteField, routesWithLedger, type RouteForm } from './ledgerRoutes';

const DEFAULTED: LedgerRoutesView = {
  status: 'ok',
  routes: [],
  default_route: {
    ledger: 'main',
    takes: 'all',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
  },
};

const MAIN = {
  ledger: 'main',
  takes: 'all',
  tag: '',
  default_contra: '',
  hold_model_routing: true,
};

const TAGGED: RouteForm = {
  takes: 'tagged',
  tag: 'business',
  default_contra: ' Equity:Owner-Contributions ',
  hold_model_routing: true,
  books_from: '',
};

describe('routesWithLedger', () => {
  it('writes the default route down when another ledger starts taking a tag', () => {
    expect(routesWithLedger(DEFAULTED, 'studio', TAGGED, false)).toEqual([
      MAIN,
      {
        ledger: 'studio',
        takes: 'tagged',
        tag: 'business',
        default_contra: 'Equity:Owner-Contributions',
        hold_model_routing: true,
      },
    ]);
  });

  it('does not repeat the default for the ledger that has it', () => {
    const routes = routesWithLedger(DEFAULTED, 'main', { ...TAGGED, takes: 'all' }, false);
    expect(routes.map((r) => [r.ledger, r.tag])).toEqual([['main', '']]);
  });

  it('sends null for a cleared cutover', () => {
    expect(routesWithLedger(DEFAULTED, 'studio', TAGGED, true)[1].books_from).toBeNull();
  });

  it('leaves out a ledger that takes nothing', () => {
    const routes = routesWithLedger(DEFAULTED, 'studio', { ...TAGGED, takes: 'none' }, true);
    expect(routes).toEqual([MAIN]);
  });
});

describe('refusedRouteField', () => {
  const routes = routesWithLedger(DEFAULTED, 'studio', TAGGED, false);

  it("names the field of this ledger's route only", () => {
    expect(refusedRouteField('routes[1].default_contra', routes, 'studio')).toBe('default_contra');
    expect(refusedRouteField('routes[0].default_contra', routes, 'studio')).toBeNull();
    expect(refusedRouteField('routes[1].ledger', routes, 'studio')).toBeNull();
    expect(refusedRouteField('routes', routes, 'studio')).toBeNull();
  });
});
