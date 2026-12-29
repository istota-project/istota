import { describe, expect, it } from 'vitest';
import type { AdminConfigField, MailProvider } from '$lib/api';
import fixture from '$lib/mail/mailProviders.fixture.json';
import { configField } from '$lib/test/adminConfig';
import { emptyDraft, withOp } from './changeSet';
import { choiceOps, undoChoiceOps, type FieldOp } from './mailProvider';

const PROVIDERS = fixture as MailProvider[];

function fields(values: Record<string, unknown> = {}): AdminConfigField[] {
  const defaults = {
    imap_host: '',
    imap_port: 993,
    imap_security: '',
    smtp_host: '',
    smtp_port: 587,
    smtp_security: '',
    authserv_id: '',
  };
  return Object.entries({ ...defaults, ...values }).map(([name, value]) =>
    configField({ path: ['email', name], value, default: '', in_file: name in values }),
  );
}

function apply(ops: FieldOp[], draft = emptyDraft()) {
  return ops.reduce((held, { op, path }) => withOp(held, op, path), draft);
}
const values = (ops: FieldOp[]) =>
  Object.fromEntries(
    ops.map(({ path, op }) => [path[1], op?.op === 'set' ? op.value : (op?.op ?? null)]),
  );

describe('choiceOps', () => {
  it('sets the servers as ordinary pending changes', () => {
    expect(values(choiceOps(PROVIDERS, fields(), {}, '', 'purelymail'))).toEqual({
      imap_host: 'imap.purelymail.com',
      smtp_host: 'smtp.purelymail.com',
      smtp_port: 465,
    });
  });

  it('takes out a stored security the new port contradicts', () => {
    const stored = fields({ smtp_port: 587, smtp_security: 'starttls' });
    expect(values(choiceOps(PROVIDERS, stored, {}, '', 'migadu'))).toMatchObject({
      smtp_port: 465,
      smtp_security: 'unset',
    });
  });

  it('leaves a field this page cannot change', () => {
    const readOnly = fields().map((f) =>
      f.key === 'email.imap_host' ? { ...f, editor: 'readonly' as const } : f,
    );
    expect(values(choiceOps(PROVIDERS, readOnly, {}, '', 'migadu'))).not.toHaveProperty(
      'imap_host',
    );
  });
});

describe('undoChoiceOps', () => {
  it('drops what the pick filled in and keeps what was typed since', () => {
    const stored = fields({ imap_host: 'mail.example.net', smtp_host: 'mail.example.net' });
    let draft = apply(choiceOps(PROVIDERS, stored, {}, '', 'migadu'));
    const typed = stored.find((f) => f.key === 'email.smtp_host')!;
    draft = withOp(draft, { op: 'set', path: typed.path, value: 'relay.example.net' });
    draft = apply(undoChoiceOps(PROVIDERS, stored, draft.ops, 'migadu'), draft);
    expect(Object.values(draft.ops)).toEqual([
      { op: 'set', path: ['email', 'smtp_host'], value: 'relay.example.net' },
    ]);
  });
});
