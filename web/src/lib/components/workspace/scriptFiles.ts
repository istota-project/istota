import type { WorkspaceScript, WorkspaceScriptRef, WorkspaceScriptsIndex } from '$lib/api';

export type ScriptKind = WorkspaceScript['kind'];
export type BrokenScript = WorkspaceScriptsIndex['broken'][number];

const SOURCE_FILES: Record<WorkspaceScriptRef['source'], string> = {
  cron: 'CRON.md',
  heartbeat: 'HEARTBEAT.md',
};

const STATES: Record<WorkspaceScriptRef['state'], string> = {
  enabled: '',
  disabled: 'disabled',
  suspended: 'suspended',
  not_synced: 'not synced yet',
  admin_only: 'admin only',
};

export function scriptRefSource(ref: WorkspaceScriptRef): string {
  return SOURCE_FILES[ref.source];
}

/** What keeps the job from running, or nothing while it runs. */
export function scriptRefState(ref: WorkspaceScriptRef): string {
  return STATES[ref.state];
}

/** A missing path belongs to the prompt files when a job names it as its prompt file. */
export function brokenKind(broken: BrokenScript): ScriptKind {
  return broken.referenced_by.some((ref) => ref.kind === 'prompt_file') ? 'prompt' : 'script';
}
