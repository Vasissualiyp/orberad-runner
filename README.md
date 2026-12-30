# orberad-runner

<img src="docs/orberad.svg" align="right" width="72" alt="The logo of Orberad">

Write one prompt per task into a file and run it. The runner starts the tasks as agents, a few at a time.
A plugin of [Orberad](https://github.com/Vasissualiyp/orberad).

![orberad runner run: tasks of a file start as agents, two at a time, and finish](docs/screenshots/run.png)

## What it does

- Starts the tasks of a file as agents, with caps on how many run at once and start per hour.
- Holds new starts while a usage limit is reached or nearly so, and sends `continue` to agents that hit
  one, once it has ended.
- Goes on after it is interrupted or the machine restarts.
- Tells you when a run is finished: a journal line and a note on your devices.

It never ends an agent, never answers a permission prompt and never forces anything.

## What you need

- Orberad, interface 1.13 or newer (below 2), with a harness that can start agents.
- Optional plugin: [orberad-limits](https://github.com/Vasissualiyp/orberad-limits). Without it, starts are
  held only while an agent is limited, `--hold-at` has no effect, and a limited agent whose reset is not
  known gets `continue` after `continue_after_s`.
- Optional: `git`, for tasks that ask for a worktree.

## Install

1. Install [Orberad](https://github.com/Vasissualiyp/orberad) and check it with `orberad doctor`.
2. Add the plugin. It shows what it declares and asks before it installs:

   ```
   orberad plugin add https://github.com/Vasissualiyp/orberad-runner
   ```

3. The runner is off until you turn it on in `~/.config/orberad/config.toml`:

   ```toml
   [plugins.runner]
   enabled = true
   ```

4. If the web server runs, `orberad web restart`.
5. See that it works: `orberad runner status` answers, and `orberad runner run FILE --dry-run` shows what a
   task file would start.

**From a checkout** instead of step 2:

```toml
[plugins]
paths = ["~/src/orberad-runner"]
```

**Update, switch off, remove** (restart the web server after each):

```
orberad plugin update runner
orberad plugin disable runner     # back on: orberad plugin enable runner
orberad plugin remove runner      # --purge also deletes its state and settings
```

Agents that a run started go on when the runner is switched off or removed. End one with `orberad kill`.

## Use it

1. Write `tasks.toml`:

   ```toml
   max_parallel = 2

   [[task]]
   id = "glossary"
   prompt = "Write a glossary of the terms in docs/. Change nothing else."
   cwd = "~/src/demo"

   [[task]]
   id = "typos"
   prompt = "Fix typos in README.md."
   cwd = "~/src/demo"
   ```

   All keys of a task (harness, machine, model, worktree, group): [docs/task-files.md](docs/task-files.md).

2. Look, then run. The dry run also says for each task whether its start would wait now, and why:

   ```
   orberad runner run tasks.toml --dry-run
   orberad runner run tasks.toml
   ```

3. Watch with `orberad runner status` or in Orberad's web app, where the agents are ordinary agents. The plugin has no
   page of its own.

## Commands

```
orberad runner run FILE [--max N] [--hold-at PCT] [--detach] [--dry-run] [--json]
orberad runner resume RUN_ID [--detach] [--json]
orberad runner status [RUN_ID] [--json]
orberad runner stop RUN_ID [--json]
```

`run` prints one line for each change of a task and ends when no task is pending, held, running or limited. A task
whose agent waits for you is `blocked` and is left to you. Ctrl-C stops driving; `resume` goes on. `--detach` drives
the run from a background process and names its log. `stop` starts no further task of the run; agents that run are
left alone. That means that they go on: the runner still follows them, and one that hits a usage limit is still told to
`continue` when the limit has ended. To end an agent, use `orberad kill`. `status`, `stop` and `--dry-run` work
while the runner is off.

A new start waits (`held`) in these cases, the first that applies: the limits plugin reports a window of the harness
as used up; its 5-hour window is at `hold_at` or above; its week, or any other window the plugin names (a month, say),
is at 98 % or above; an agent of that harness is limited. A window or a limit whose reset has passed holds nothing,
nor do old numbers of a window without a reset. `--dry-run` says `would be held:` and the reason on such a task
(`would_hold` with `--json`). It does not check the caps of the settings.

A task is `pending`, `starting`, `held`, `running`, `limited`, `blocked`, `done`, `error` or `stopped`. An agent that
has ended its turn but still has background work counts as running. Exit codes are those of `orberad`: 2 bad file or
arguments, or the runner is off; 3 the run is driven already, or 10 runs are unfinished; 4 no such run; 130
interrupted.

## Settings

`[plugins.runner]`. "Config only" settings can be changed in the config files and nowhere else; the Settings page shows
them read-only. They are read again before every start and every `continue`: `enabled = false`, or a lower cap, holds at
once, also for a driver or a server that already runs (its tasks wait as `held`, its agents are left alone), and so does
a config file that cannot be read. The other settings take effect after a restart of the server; a run in the background
keeps those it started with.

| Key                 | Default | Meaning                                                     | Changed in    |
| ------------------- | ------- | ----------------------------------------------------------- | ------------- |
| `enabled`           | `false` | agents are started from task files                          | config only   |
| `max_running`       | `6`     | agents of all runs at once (1-20)                           | config only   |
| `starts_per_hour`   | `30`    | starts of all runs in an hour (1-200)                       | config only   |
| `max_parallel`      | `2`     | default for task files (1-20)                               | web or config |
| `hold_at`           | `90`    | default for task files (1-100)                              | web or config |
| `tick_s`            | `20`    | seconds between looks at the agents (5-300)                 | web or config |
| `continue_after_s`  | `1800`  | unknown reset and no `limits`: wait this long (60-604800)   | web or config |
| `offline_give_up_s` | `1800`  | a task whose machine stays down this long fails (60-604800) | web or config |
| `adopt`             | `true`  | the web server drives runs that nobody drives               | web or config |
| `keep_days`         | `30`    | finished runs are removed after this many days (1-3650)     | web or config |

A cap is not an error: the task is `held` until there is room. A run that an agent creates also counts under core's
limit of starts by agents, and its agents are that agent's.

## Privacy and security

- Kept under `<state>/plugins/runner/`, readable by you only: each run (prompts, directories, your refs, the agents'
  names and the end of a finished agent's answer), the times of recent starts, lock files and background logs. The
  logs and the note of a finished run hold no prompt.
- Nothing leaves the machine by itself. A task that names another machine is started there over core's ssh transport.
- Turning the runner on lets anything that can run `orberad runner` as you start agents, agents included. The caps of the
  config files hold for every run, whoever made it.
- Every start and `continue` is made as the plugin, never as a person, in the name of whoever created the run, whoever
  resumes it. Core's rails apply. The agents of a run that a reading agent (tools "read") created may only read too.
- Who created a run is what core says of the process that ran the command. A program with your rights can hide that it
  is an agent or name another one, so nothing rests on it alone: the caps count all runs together.
- After a crash, an agent is taken over only when its record carries the random token stored before that start, and
  the machine, kind and directory asked for. Every agent and every paired device can read the token of a record. For a
  task that has its agent it is worth nothing; only between a crash and the next look at the run could an agent that
  can write records put its own in the place of the lost one.
- An agent on another machine that proves itself but works in another directory, as behind a symbolic link, is not taken
  over: the task becomes `error` and names it, so that the work is not done twice.
- The plugin adds no web route.

## Limits and what is not verified

- Tested with core's stand-in agent and stand-ins for usage limits. No real model was run, and no real
  usage limit was hit.
- A second machine was tested with stand-ins only.

## For other plugins

Agents started by the runner have `origin` `runner`, the refs `runner_run` and `runner_task`, and
`x.runner = {run, task, token}`. The journal gets `runner.finished` with `{run, counts}`. The plugin offers no service.
It uses the service `limits.windows` 1.x when present.

## Development

```
git clone https://github.com/Vasissualiyp/orberad-runner && cd orberad-runner
python -m venv .venv
.venv/bin/pip install -e "<orberad checkout>[dev]" -e ".[dev]"
.venv/bin/python -m pytest      # browser tests included; no PYTHONPATH needed
PYTHON=.venv/bin/python scripts/check full
```

The browser tests need Playwright's browsers (`.venv/bin/python -m playwright install chromium`, or core's
`nix develop`) and `tmux`. The tests start only core's stand-in agent and never leave the machine.

## Licence

AGPL-3.0-or-later. See [LICENSE](LICENSE).
