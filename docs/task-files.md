# Task files

```toml
max_parallel = 2          # default: the setting max_parallel; 1-20, cut to max_running
hold_at = 90              # percent of the 5-hour window from which new starts wait; 1-100
worktree = false          # default for the tasks

[[task]]
id = "glossary"           # letters, digits, _ . -; default task-<n>
prompt = "Write a glossary of the terms in docs/. Change nothing else."
cwd = "~/src/demo"        # absolute or ~/...; on the task's machine
kind = "claude"           # default: [agents] default_kind
host = ""                 # "" = this machine; else a machine of your inventory
model = ""                # "" = the harness's default
name = ""                 # "" = a free name
worktree = true           # true = a worktree named after the agent, a text = its name
group = ""                # a group id
join_project = ""         # a project id or name
refs = { ticket = "D-7" } # your own references, kept on the agent
```

At most 500 tasks and 1 MiB. Unknown keys are ignored with a warning: a task cannot pass arguments, environment or
tool rights to its agent. A task that is wrong becomes `error`; the others run.
