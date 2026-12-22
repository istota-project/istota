---
sidebar_label: Request films, shows and music
---

# How to request films, shows and music

This guide shows you how to ask the bot for a film, a show or an album on your operator's media stack, and how to find out where it stays. It works when your operator has [connected the apps](../connect/connect-servarr.md) and given you access.

## Ask for something

Write what you want:

```
Get me the film Paris, Texas.
Get me the latest season of Slow Horses.
```

The bot looks it up, adds it and starts the search. If there are several with that name, it asks which one you mean. For a long show, say how much of it you want. Otherwise it may take every season.

Nothing asks you to confirm an ordinary request. **You cannot take one back through the bot.** Ask the operator to remove it in the app.

If it is there already, the bot says so.

## Use a command instead

`!arr` does the same without the model, and is quicker:

```
!arr film Paris, Texas
!arr add film 1
!arr add show 2 lastSeason
```

The first line lists what was found. The number in the others is the one in your last list in this room. In a shared room, everyone sees the answer.

## Follow it

- "What is stuck?" shows the downloads, with problems first.
- "Why is the new album not there?" gives the state of one item. If the bot says that a new search would help, ask for it. You can do that for your own requests.
- "What did I ask for?" lists your requests.

## If it does not work

| The bot says | What it means |
|---|---|
| You are not authorized | Ask the operator to add you |
| Only an admin can do this | Choosing a quality or a folder, or adding all albums of an artist |
| A choice is required | The operator has to set a default |
| The artist is being refreshed | Wait a minute and ask for the same album again |
| It does not know whether the request arrived | Ask it to look before you request again |

An album by an artist who was there before does not appear among your requests, but it is asked for all the same.

## Related

- [Servarr](../../reference/servarr.md)
- [Commands](../../reference/commands.md)
