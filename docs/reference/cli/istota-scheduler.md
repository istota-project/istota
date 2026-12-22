---
sidebar_label: istota-scheduler
---

# istota-scheduler

`istota-scheduler` is the daemon: it polls every channel, starts scheduled work and runs the tasks. On an install the `daemon` container runs it, and you do not. Start and stop the stack with [`istota-stack`](istota-stack.md#running-the-stack).

```bash
istota-scheduler -d [-c PATH] [-v]           # run until it is stopped
istota-scheduler [-c PATH] [--max-tasks N] [--dry-run] [-v]   # one pass, then exit
```

| Option | Effect |
|---|---|
| `-d`, `--daemon` | Keeps running |
| `-c PATH`, `--config PATH` | The configuration file |
| `--max-tasks N` | Stops the single pass after N tasks |
| `--dry-run` | **Not for an install that people use.** The single pass calls no model, but sends each task's whole prompt to where the answer would go, runs `command` and skill jobs for real, and records every task it takes as completed. With `-d` it is ignored, with a warning |
| `-v`, `--verbose` | Debug messages in the log |

The daemon exits 1 when another one runs already, and on Linux when it cannot build the [sandbox](../sandbox.md). What it polls and how often is under [Scheduler](../configuration/scheduler.md).

For development, [`istota serve`](istota.md#setup-and-serve) runs it together with the web server.

A single pass also does one round of polling, so it reads mail and messages and creates tasks from them, with `--dry-run` too.

## Used by

- [Scheduler](../../architecture/scheduler.md)
- [Development setup](../../development/setup.md)
