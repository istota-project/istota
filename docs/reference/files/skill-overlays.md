---
sidebar_label: Skill overlays
---

# Skill overlays

An overlay is a user's own text for one skill, in `Users/<user>/<bot>/config/skills/<skill>.md`. It is added after the skill's instructions whenever that skill is loaded for this user. The bot is told that where the two conflict, the overlay wins.

It is additive. An operator's `config/skills/<skill>/skill.md`, in the install's own configuration, is something else: it replaces the skill for everyone, and later versions of the shipped skill no longer arrive.

## The file

| | |
|---|---|
| Name | The skill's exact name, in the same case |
| Format | Markdown. Front matter is ignored |
| Headings | `###` and deeper. A `#` or `##` heading is lowered to `####`, so that the text stays with its skill |
| Size | Over 24 KB is reported. Over 32 KB is not loaded |
| Not accepted for | `sensitive_actions`, `untrusted_input` |
| Folder | `config/skills` and the folders above it must be real folders, not links. Otherwise none of the user's overlays load |

An overlay needs a workspace. A change counts from the next task on. No notice says that skills have changed.

Memory search finds the text of overlays. Its index is refreshed every six hours ([`skill_overlay_reindex_interval`](../configuration/scheduler.md)) and after a start.

An overlay is not loaded on a turn that answers somebody else's mail, when the user's `correspondent_user_md` is `off`.

## Checking

| Command, run by the bot in a chat | Shows |
|---|---|
| `istota-skill skills overlays` | Each file, and whether it loads, as `binds`. If not, `reason` says why |
| `istota-skill skills overlay <skill>` | The text of one |

| `reason` | Meaning |
|---|---|
| `unknown_skill` | No skill has this name. Usually a misspelling |
| `denylisted` | The skill accepts none |
| `skill_disabled` | The skill is switched off for the user |
| `empty` | There is no text apart from front matter |
| `over_cap` | Over 32 KB |
| `overlay_not_utf8`, `overlay_is_a_symlink`, `overlay_not_a_regular_file`, `overlay_unreadably_large`, `overlay_unreadable` | The file cannot be used |

`istota doctor --only config.skill_overlays` looks at every user's folder. It fails for a name that is close to a real skill's, or built around one, such as `Developer.md` or `developer.local.md`, and says which skill was probably meant. It warns about copies such as `notes.bak.md` and names it does not recognize, and reports a linked folder as `dir_not_openable`.

## Used by

- [How to adjust a skill](../../how-to/extend/adjust-a-skill.md)
- [Skills](../../features/skills.md)
