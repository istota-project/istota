/** Some of a record's text fields as a form holds them: every one a string, '' for none. */
export function textForm<K extends string>(
  record: Partial<Record<K, string | null>>,
  keys: readonly K[],
): Record<K, string> {
  const form = {} as Record<K, string>;
  for (const key of keys) form[key] = record[key] ?? '';
  return form;
}

/** Form text as a route takes it: trimmed, and an emptied field `null`, which clears it. */
export function textFields<T extends Record<string, unknown>>(
  form: T,
): { [K in keyof T]: T[K] | null } {
  const fields: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(form)) {
    fields[key] = typeof value === 'string' ? value.trim() || null : value;
  }
  return fields as { [K in keyof T]: T[K] | null };
}
