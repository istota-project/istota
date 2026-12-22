# Experimental feature flags

A flag keeps a feature in the tree and off until it is good enough to support. Operators see the ones there are in [Experimental features](../reference/experimental-features.md). `src/istota/experimental.py` is the registry and the gate.

Flags are for the whole install and opt-in. There is no flag for one user. To let users opt out of a finished feature, use `disabled_skills` or `disabled_modules`.

## Naming convention

- `module_<name>`: a whole module, with its pages, API and scheduled jobs
- `skill_<name>`: a whole skill. Its instructions are not in the prompt and its CLI does nothing
- anything else: one CLI subcommand in a skill that ships

## Adding a new flag

1. Add an entry to `KNOWN_FEATURES` in `src/istota/experimental.py`.
2. Put the check where the feature starts:
   - A CLI subcommand: `@requires_feature("name")` from `istota.experimental`. It reads `ISTOTA_EXPERIMENTAL_FEATURES` where a task set it. Otherwise it reads the loaded config that the Click context carries as `framework_config`, so that the operator's CLI follows the flag too.
   - A whole skill: `experimental: true` in the front matter of its `skill.md`. The flag is `skill_<skill name>`.
   - A whole module: `"<name>": "module_<name>"` in `EXPERIMENTAL_MODULES` in `src/istota/modules.py`, and the module in `MODULE_NAMES`.
   - A web route: answer 404 when `config.experimental.is_enabled("…")` is false.
3. Add a row to `docs/reference/experimental-features.md`, with what is unfinished.

`[experimental] features` stays empty by default, so an existing install does not get the feature with an update.

## Graduation

A feature is no longer experimental when:

- its tests cover it and the suite is green
- its supported surface is documented: a page in the web app, a stable CLI, or both
- somebody other than an operator has used it from start to end without help

For `money_tax`, that also means that the lot model was checked against a ledger outside the US, and that the `tax_config` schema is documented. For `money_wash_sales`, the detector either works for other jurisdictions or fails loudly outside the US, and is tested against historical broker data.

Then remove the registry entry, the checks and the row in the reference page. An install that still has the name in its settings gets a warning in the log.

## Removal

A flag that nobody has switched on six months after it was added is dead weight. Look for those by hand now and then, and drop the flag together with its code.
