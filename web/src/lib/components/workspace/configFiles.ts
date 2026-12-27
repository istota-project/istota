import type { WorkspaceConfigFile } from '$lib/api';

const DESCRIPTIONS: Record<string, (botName: string) => string> = {
  'USER.md': (bot) => `What ${bot} remembers about you, read at the start of every task.`,
  'CRON.md': () => 'Your scheduled jobs.',
  'TASKS.md': (bot) => `Tasks ${bot} picks up from a checklist.`,
  'HEARTBEAT.md': (bot) => `Checks ${bot} runs on a schedule and alerts you about.`,
};

export function configFileLabel(file: WorkspaceConfigFile): string {
  return file.kind === 'skill' ? file.name.slice('skills/'.length) : file.name;
}

export function configFileDescription(file: WorkspaceConfigFile, botName: string): string {
  if (file.kind === 'skill')
    return `Your instructions for the ${configFileLabel(file)} skill, added to its own whenever it loads.`;
  return DESCRIPTIONS[file.name]?.(botName) ?? '';
}
