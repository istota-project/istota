// `$app/navigation` for the viewer, which has no router. `@minot/ui` names it
// for two components the viewer does not use, so none of this is in the build.
function none(): never {
  throw new Error('the relic viewer has no router');
}

export const afterNavigate = none;
export const goto = none;
