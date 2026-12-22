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
| `--dry-run` | Prints what the single pass would run: the prompt of each pending task, the name of a briefing, or the command or skill of a job. Changes nothing: the tasks stay pending, nothing is sent, and there is no polling. With `-d` it is ignored, with a warning |
| `-v`, `--verbose` | Debug messages in the log |

The daemon exits 1 when another one runs already, and on Linux when it cannot build the [sandbox](../sandbox.md). What it polls and how often is under [Scheduler](../configuration/scheduler.md).

For development, [`istota serve`](istota.md#setup-and-serve) runs it together with the web server.

A single pass also does one round of polling, so it reads mail and messages and creates tasks from them. With `--dry-run` it does not.

## Used by

- [Scheduler](../../development/internals/scheduler.md)
- [Development setup](../../development/setup.md)
