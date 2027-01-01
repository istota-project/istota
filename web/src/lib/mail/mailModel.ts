import { EFFORT_LEVELS } from '$lib/components/chat/modelPicker';

/** `user_profiles.mail_model` is one string, `model[:effort]`. Only a known level is
 *  split off, since a model id may hold a colon of its own. */
export function splitMailModel(stored: string): { model: string; effort: string } {
  const at = stored.lastIndexOf(':');
  const effort = at > 0 ? stored.slice(at + 1).trim() : '';
  return (EFFORT_LEVELS as readonly string[]).includes(effort)
    ? { model: stored.slice(0, at), effort }
    : { model: stored, effort: '' };
}

/** An effort with no model is nothing, since the setting is the model. */
export function joinMailModel(model: string, effort: string): string {
  if (!model.trim()) return '';
  return effort ? `${model.trim()}:${effort}` : model;
}
