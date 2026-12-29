/**
 * What picking a mail provider changes on the Configuration page: `[email]
 * provider`, and the connection fields that come with it, as ordinary ops the
 * review lists one by one.
 */
import type { AdminConfigField, ConfigOp, MailProvider } from '$lib/api';
import {
  fieldsAfterChoice,
  findProvider,
  UNSET,
  type MailConnection,
} from '$lib/mail/mailProviders';
import { displayValue, opFor, pathKey, type ConfigDraft } from './changeSet';

export interface FieldOp {
  path: string[];
  op: ConfigOp | null;
}

const CONNECTION = Object.keys(UNSET) as (keyof MailConnection)[];
const SECURITY = ['imap_security', 'smtp_security'] as const;

function editable(fields: AdminConfigField[], name: string): AdminConfigField | undefined {
  return fields.find((f) => f.key === `email.${name}` && f.editor !== 'readonly');
}

/** The ops for the connection fields once `next` is picked in place of `previous`. */
export function choiceOps(
  providers: MailProvider[],
  fields: AdminConfigField[],
  ops: ConfigDraft['ops'],
  previous: string,
  next: string,
): FieldOp[] {
  const shown = (field: AdminConfigField) => displayValue(field, ops[pathKey(field.path)]);
  const current: Record<string, unknown> = { ...UNSET };
  for (const name of CONNECTION) {
    const field = fields.find((f) => f.key === `email.${name}`);
    if (field) current[name] = shown(field) ?? UNSET[name];
  }
  const after = fieldsAfterChoice(providers, previous, next, current as unknown as MailConnection);
  const out: FieldOp[] = [];
  for (const name of CONNECTION) {
    const field = editable(fields, name);
    if (field && after[name] !== current[name])
      out.push({ path: field.path, op: opFor(field, after[name]) });
  }
  // The port says the security unless the file says something else.
  const record = findProvider(providers, next);
  for (const name of SECURITY) {
    const field = editable(fields, name);
    const known = record?.[name];
    if (!field || !known || !shown(field) || shown(field) === known) continue;
    out.push({ path: field.path, op: field.in_file ? { op: 'unset', path: field.path } : null });
  }
  return out;
}

/** Undoing the pick: what it filled in goes, what was typed since stays. */
export function undoChoiceOps(
  providers: MailProvider[],
  fields: AdminConfigField[],
  ops: ConfigDraft['ops'],
  undone: string,
): FieldOp[] {
  const record = findProvider(providers, undone);
  const out: FieldOp[] = [];
  for (const field of fields) {
    const op = ops[pathKey(field.path)];
    const name = field.path[field.path.length - 1];
    if (!op || !record) continue;
    const filled =
      op.op === 'set' &&
      (CONNECTION as string[]).includes(name) &&
      op.value === record[name as keyof MailConnection];
    const cleared = op.op === 'unset' && (SECURITY as readonly string[]).includes(name);
    if (filled || cleared) out.push({ path: field.path, op: null });
  }
  return out;
}
