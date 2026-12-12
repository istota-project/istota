/**
 * The transaction-file sources an import account can belong to, with the
 * label a page shows. The values are importer-registry names, which the
 * server validates (`config_store._import_sources`); the transaction import
 * itself reads only the first.
 */
export const IMPORT_SOURCES = [
  { value: 'fidelity-fullview-csv', label: 'Fidelity Full View' },
  { value: 'monarch-csv', label: 'Monarch CSV' },
];

export function sourceLabel(source: string): string {
  return IMPORT_SOURCES.find((s) => s.value === source)?.label ?? source;
}
