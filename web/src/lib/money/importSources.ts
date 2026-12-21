/**
 * The transaction-file sources an import account can belong to, with the
 * label a page shows. The values are importer-registry names, which the
 * server validates (`config_store._import_sources`); the import page's source
 * picker offers only the first. Statements (every converted file, and a
 * standard CSV) are offered so an account's currency can be set before its
 * first import.
 */
export const IMPORT_SOURCES = [
  { value: 'fidelity-fullview-csv', label: 'Fidelity Full View' },
  { value: 'monarch-csv', label: 'Monarch CSV' },
  { value: 'standard-csv', label: 'Statements' },
];

/**
 * Sources an import account can have that the add form does not offer: a
 * Monarch import account keys on Monarch's account id, which only the Monarch
 * card's mapping knows, so it is made there.
 */
const OTHER_SOURCE_LABELS: Record<string, string> = {
  'monarch-api': 'Monarch',
};

export function sourceLabel(source: string): string {
  return (
    IMPORT_SOURCES.find((s) => s.value === source)?.label ?? OTHER_SOURCE_LABELS[source] ?? source
  );
}
