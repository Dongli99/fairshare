# Using fairshare

Every command, message and setting. For what fairshare is and how to install it, see the
[README](../README.md); for why it works this way, [architecture.md](architecture.md).

## Words

- **Hub**: the folder fairshare keeps (default `~/.local/share/fairshare/hub`). It holds one
  Claude Code config folder per account, all linked to one shared set of settings, history and
  skills.
- **Main session**: a session started by `fairshare`. It hears from fairshare only about the
  [handoff stage](#the-two-stages), and decides for itself and its workers.
- **Worker**: a background Claude Code session a main session starts for big or long work.
- **Pickup**: the same session continues on another account, with its whole context (from a
  terminal; in the background, a fresh session that reads its transcript, see [Pickup](#pickup)).
- **Handoff**: a fresh session starts from a note the old one wrote.
- **Switch**: a fresh session starts with nothing carried over but the folder, model and effort.
- **Checkpoint**: a dated note a session writes about where it stands.
- **Launcher**: the `fairshare` process that started a session and stays its parent.

## Setup and accounts

`fairshare setup` asks where to keep the hub (default `~/.local/share/fairshare/hub`), lists the
Claude Code folders it finds (shell aliases that set `CLAUDE_CONFIG_DIR`, and `~/.claude*`
folders Claude Code has run in), and joins each one you pick. Each folder is marked when Claude
Code's own sign-in check says it is signed out or not a subscription login, or when it could not
be checked (`sign-in unknown`). fairshare never writes your folders; to label them it runs Claude
Code's own sign-in check there. A folder with no `.claude.json` is not checked, since the check
would create one.

The prompt says that the first folder joined decides the shared settings, CLAUDE.md and keybindings, and
shows the order `all` would use: signed-in folders first, and among those the default
`~/.claude` first; then the rest. Typing numbers joins in the order you type. On a terminal
each folder joined is first asked a name (`Name for ~/.claude [claude]:`; Enter keeps the
folder's alias or name, and a name that is not a valid id or is already an account's or a hub
folder's is asked again); without a terminal the alias or name is used. When a later
folder's settings differ, the diff is shown, followed by one line naming the file to edit if you
want that folder's settings instead. A file that is new in the hub (fairshare's skill on a first
setup, say) is reported in one line (`installed <what> in <path>`); diffs are kept for changes to
a file that already exists.

Then, while the shared settings say nothing about it, setup asks once whether to turn on Claude
Code's Remote Control for every session (follow and steer them from claude.ai/code or the Claude
app). Enter turns it on, for every account at once, since they share one settings file; `n`
leaves the settings alone. A setting already there, from the folder that seeded them, is kept.

Last, when an alias of yours still starts Claude Code on a folder you just joined, setup offers
to take it over (see [Your own aliases](#your-own-aliases)).

setup always leaves a complete hub, even when it joins nothing; until an account is joined,
`fairshare`, `run` and `status` say ``no accounts yet: `fairshare join <name>` signs one in``
(exit 1). If the `claude` command is not on PATH, setup still writes the config and builds the
hub, then says once that Claude Code must be installed (``no Claude Code command found on
PATH; install it, then run `fairshare setup` again to join accounts``) and joins nothing (exit 1). It
ends with ``start sessions with `fairshare`; plain `claude` still uses ~/.claude, outside the
hub``. fairshare's only edit to a shell file is its block of aliases, shown and asked first.

`fairshare join [ID] [--from FOLDER]` adds one account. It makes the account's folder in the
hub, runs Claude Code's own sign-in there (your browser; fairshare never sees a token), and
checks who signed in. If the `claude` command is not on PATH it says so and stops before
creating any folder. Without an ID, a terminal is asked a name (`Name for the new account
[account-1]:`, or the `--from` folder's alias or name as the default); without a terminal the
default is used. On a terminal it then asks which browser that account's sign-in links open in
(see [Browser per account](#browser-per-account)).

A login that is already another account's shares its quota, so keeping both adds nothing. On a
terminal join says so (`play signed in as the same account as work, so they share one quota:
keeping both adds nothing.`), explains that the browser was usually still signed in to that
account (sign out on claude.ai, or choose another browser profile), and offers `[Enter] sign in
again · k = keep anyway · n = don't add`. Enter runs the sign-in in the same folder again,
offering the browser choice again, and checks again; `k` keeps it; `n` leaves it out (its
folder stays). Without a terminal it is not added, and join says `same login as work: one
quota`. `--from` copies your folder's
history, transcripts, settings, CLAUDE.md, skills, plugins, commands, agents, rules and
workflows into the hub (a clashing file keeps both; the first folder's settings win and later
differences are shown), and, after asking, the per-project trust, your MCP servers, the "first
run done" flags and the Claude in Chrome consent. Never your identity, and never `sessions/`
(each running session's key, stale on arrival). The source folder is never written.

`--from` also records the folder in the account's table (`from = "..."`), so that an alias
naming that folder can be taken over even when the account got another name. When the joined
folder has an alias, or fairshare's block of aliases exists, join offers the new account's line
in the block, with its own yes (see [Your own aliases](#your-own-aliases)).

`fairshare join ID` for an account already joined signs it in again and changes nothing else:
the fix for an expired or lost login.

### Your own aliases

Joining copies a folder into the hub and leaves the folder as it was, so an alias such as
`alias work='CLAUDE_CONFIG_DIR=~/.claude-work claude'` would go on starting the old folder:
its sessions would not be in the hub, and `work agents --json` or `work daemon status` would
answer about the old folder, wrongly and without a word. `fairshare aliases` takes such aliases
over with one block at the end of the shell file where it found them:

```sh
# >>> fairshare aliases >>>
alias work='fairshare run -a work'
# <<< fairshare aliases <<<
```

Being last, the block overrides your own line above it, which stays as it is. It shows the diff
(fairshare's lines only), says which of your aliases it overrides, and asks `Change ~/.zshrc?
[Y/n]` (Enter: yes); the file is backed up beside it first (`.zshrc.bak-fairshare-<time>`). Run
it again and it changes nothing; `fairshare aliases --remove` takes the block out, the same way,
and gives you back the file as it was.

- Which aliases: those that set `CLAUDE_CONFIG_DIR` to a folder joined into the hub, matched by
  the folder (the `from` that join records) whatever the account is named; an account joined
  before join recorded it is matched by name instead. Aliases to other folders, and your other
  aliases, are left alone.
- An alias that passes more than the folder (`... claude --model opus`, or other variables) is
  left alone, with one line giving the alias you could write yourself
  (`alias wm='fairshare run -a work --model opus'`).
- Without a terminal nothing is written: the block is printed with how to apply it. A shell file
  that is a link (a dotfile manager such as stow, chezmoi or home-manager) or cannot be written
  is never written either: paste the printed block into your own source file.
- The shells read: `~/.zshrc`, `~/.zprofile`, `~/.zshenv`, `~/.bashrc`, `~/.bash_profile`,
  `~/.bash_aliases`, `~/.profile`. Only `alias NAME=...` lines are seen, not shell functions.

Through the alias, `work` starts a session on the account `work` (as `fairshare run -a work`),
and Claude Code's own subcommands still work: `work agents --json`, `work rm <id>`,
`work mcp list`, `work daemon status` go straight to Claude Code on that account's hub folder,
with nothing of fairshare around them (see [Starting a session](#starting-a-session)).

`fairshare leave ID` stops routing to an account; its folder and login stay (`--logout` signs it
out too).

`fairshare prefer ID [--for 3h]` prefers one account for a while (default: the rest of today):
launches go to it while it can take work, and to the best account when it cannot. It ends on its
own; `fairshare prefer --off` ends it now, `fairshare prefer` shows it.

<a id="full-reset"></a>**A full reset.** claude.ai may grant an account a full reset (about one a month, with a use-by
date): using it refills the 5-hour and the weekly limit now and keeps the weekly reset day.
fairshare cannot see held resets, so you say which account will use one this week:
`fairshare full-reset ID`. Until the reset is seen used (its usage falls, or a reset time moves)
or the week resets, that account's week counts 100% more room everywhere fairshare weighs room:
the ranking, its handoff stage and whether it can take a moved session. So it is used first and
worked on to its limit: sessions, workers and handoffs go to it until its week shows 100%, not
the 98% (`long_exhausted_pct`) at which a week is otherwise spent. At 100% it takes no new session
until the refill shows. The same holds for its 5-hour limit once too little of the week would be
left behind it for a session to come back to (about 4% on Pro): the reset lifts that limit too.
With more of the week left, the 5-hour window hands off as usual, since a reset used there would
waste the week. You need not tell each session: every session, worker and start reads the plan,
and an agent you tell about a reset plans it (the skill says how).
`fairshare full-reset` shows the plans, `fairshare full-reset ID --cancel` drops one (`--cancel`
alone drops them all); planning again replaces it. An account whose current week fairshare has
not seen yet cannot be planned (`fairshare status` asks for its usage). `status` says the plan
under the account's row, and the status bar marks the week `7d 20% +reset`; once the week by
itself is spent or nearly, or such a 5-hour limit is reached (`7d 99% (Sun 10:00) use reset`),
both say so: work on to the limit, then use it with `/limit-reset`
in a session on that account, or claude.ai's usage page. A `fairshare` that waits for an account
(a handoff, or `[w]ait` at a start) notices within `refresh_minutes` or so that a planned reset
was used, and goes on; without a plan it sleeps until the first regular reset.

## Starting a session

`fairshare` starts a session on the best account. `fairshare run -p "hi"` (or any other
arguments) passes them to Claude Code unchanged. `fairshare run -a work -c` starts the account
`work` instead, skipping the ranking (with a warning if it is near a limit); this replaces a
per-account alias. Only a leading `-a` is fairshare's: `fairshare run -- -a x` passes `-a x` on.
For a shorter name, make your own alias for `fairshare`.

When the first argument is one of Claude Code's own subcommands (`agents`, `attach`, `auth`,
`auto-mode`, `daemon`, `doctor`, `gateway`, `import`, `install`, `logs`, `mcp`, `plugin`,
`purge`, `respawn`, `rm`, `setup-token`, `stop`/`kill`, `ultrareview`, `update`), no session
starts: `fairshare run -a work agents --json` runs `claude agents --json` on `work`'s hub folder
and nothing else (no sign-in check, ranking, warning or record), with Claude Code's own output
and exit code. Without `-a` it is refused (exit 2), since such a command is about one account:
``fairshare: `claude agents` is about one account's folder; name the account: fairshare run -a
ID agents``. `fairshare agents` says the same.

When two accounts are within 10% of each other, a new session goes to the one with fewer
sessions running, so sessions started together spread out. `fairshare status` marks with `>` the
account the next session would start on, and its last line says why that account goes before the
next one: both scores, the rule, and both accounts' reasons (`why a: a before b (score 1.18 vs
0.42: ...)`). Percentages alone can point the other way: room that resets sooner is spent first.
That is for you: the commands an agent runs (`worker`, `handoff`, `pickup`) print only the
account chosen and what happened. A launch starts at once, with one line naming the account.

If the `claude` command is not on PATH, `fairshare`, `run`, `pickup`, `handoff` and `join` say so
first and stop, before any sign-in check or usage probe.

**When no account can take work.** fairshare prints one line per account (why, and when it is
usable again). On a terminal it offers `[w]ait` for the soonest account, `[s]tart` on the top
one anyway, or `[q]uit` (the default). Waiting checks every account again at that time and
re-ranks. Without a terminal it exits 75.

**Signed-out accounts.** If the sign-in check fails, an account is used only when an earlier
check confirmed it as a subscription login (fairshare keeps a yes/no and a time per account,
nothing else). A signed-out account is skipped with a hint (`fairshare join ID` signs it in
again); `fairshare run -a ID` on a signed-out account offers that sign-in on a terminal and then
starts the session. An account whose plan has no plan file, or whose `accounts.toml` entry is
wrong, is left out with the reason; the others keep working. A bad `accounts.toml` is reported
with the file and line, not a traceback.

**The environment.** `fairshare run` starts Claude Code as a child process and passes its exit
code through; Ctrl-C and Ctrl-Z reach Claude Code as usual. It starts Claude Code without the
variables that pick a login or a provider (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`,
`CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`), so the account's own login is used, and
prints one line naming any of them it dropped. It also drops, silently, the state a surrounding
Claude Code session leaves in its children. Everything else passes through, so model, effort and
your other Claude settings are yours. Started from inside a Claude Code session, it names any
other `CLAUDE_*` variable it passes on. Variables set in the shared settings' `env` are not
looked at (see [Known limits](architecture.md#known-limits)).

## Usage at launch

`fairshare`, `fairshare run` and `fairshare status` ask Claude Code for each account's usage
before ranking: one `claude -p "/usage"` per account, all at once, about a second in total. It is
Claude Code's own local `/usage` command, so no model call is made and nothing is spent. Your own
hooks are switched off for it (`--settings '{"disableAllHooks":true}'`), so they do not run once
per account at every launch. Usage spent anywhere (the web app, the desktop app, a session
started outside fairshare) is therefore seen. A window past its reset time is treated as unused.

What the messages mean:
- `usage probe failed for <id> (<reason>); using its snapshot from 14:05`: that account could not
  be asked (a timeout, signed out, an answer fairshare did not understand), so it is ranked on
  what its last session recorded (or as a fresh window, with no snapshot). The launch goes on.
- `(usage as of 14:05)` on a `status` row: those numbers are from a snapshot taken then, not from
  this launch.
- `warning: the usage probe for <id> ran as a model turn ...`: a Claude Code release stopped
  treating `/usage` as a local command, so asking spends usage. fairshare does not use the answer
  and says so every time until you turn the probe off.
- `warning: <id>'s Fable week is spent until Thu 03:00; other models are unaffected`: a per-model
  weekly limit is used up on the account that is starting. Another account with that week left
  is preferred only when it is the model the session starts on; which model you use is up to
  you.
- `<id>: sign-in ends Fri 10:50; \`fairshare join <id>\` signs it in again`: that account's
  sign-in ends within three days.

To turn the probe off for an account, add `usage_args = []` to its table in `accounts.toml`; it
then ranks on its snapshot alone. See [accounts.toml](#accountstoml) for replacing the command.

**Fresher usage in a session.** A snapshot's time says when its numbers were last known to be
current: a status bar that redraws the same numbers does not make them look fresh. When an
account's numbers are older than `refresh_minutes` (default 5), the status bar asks Claude Code's
`/usage` for them again in the background (one at a time per account, never slowing the bar) and
shows `as of 14:05` until they arrive. The bar redraws once a minute (`refreshInterval`, added to
the hub's statusLine when it has none). It also shows a per-model weekly limit once it is nearly
used up (`Fable 96% (Thu 03:00)`).

## When an account runs out

Several sessions on one account share its limit, and the last few percent can go in minutes.
Before the limit, a main session hears of the [handoff stage](#the-two-stages) and hands off. A
session that reaches the limit all the same (it worked on, a [full reset](#full-reset) is planned
there, or `fairshare` did not start it) meets what follows. When Claude Code stops a turn because
the account hit its limit (its `StopFailure` hook, which fairshare wires in the hub's settings),
the session is marked as stopped, and:

- **In a session started by `fairshare`**, the launcher checks that the account really is out (it
  asks every account's usage again; a passing rate-limit error changes nothing). Then, by default,
  it leaves the session alone: Claude Code resumes it by itself at the reset, with its whole
  context (and no re-read when the reset is within the hour Claude Code keeps the conversation
  cached; later, the resume reads it again, as a move would). One line says so once, `fairshare: work is out (5h limit) · Claude Code
  resumes this session at 15:40 · ! fairshare pickup moves it to play now` (or `no account can
  take work now (the soonest: play, usable at 16:10)`), and the status bar reads `out · 5h limit ·
  resumes 15:40 · ! fairshare pickup moves it to play now` until the reset.
- **To move automatically instead**, set `resume_wait_minutes` under `[policy]` in
  `accounts.toml`: the launcher then moves the session when the reset is more than that many
  minutes away (`0` = always), and only when another account can take work; otherwise it waits as
  above. A move stops the session and shows `work hit its limit (5h resets 15:40). Continuing on
  play in 10 s · Enter = now · c = cancel`. The same session is then resumed on the best account,
  in the same folder, with its model and effort, and is told in one line that it was moved. `c`
  stops there and prints how to resume it later (`fairshare run -a work -- --resume <id>`).
  Without a terminal it continues at once. The launcher stays in charge, so the next limit is
  handled the same way.
- **Never back onto an account that is out.** An account whose week or short window is spent
  is never chosen for a launch, pickup, switch or handoff until it resets. Independently of the
  ranking, the launcher remembers which account's limit stopped a session and when it resets,
  and never resumes the session there before then (`fairshare: work's limit stopped this session
  and lifts at 15:40; not resuming it there before then. To resume it later: …`), unless a
  [full reset](#full-reset) lifted the limit early. If the same
  limit stops a session again after a move, the launcher stops instead of trying again, with
  `fairshare: work stopped this session again before its limit lifted (5h resets 15:40); not
  trying again. To resume it later: fairshare run -a work -- --resume <id>`.
- **The status bar** ends in a red `out · ! fairshare pickup` while that account cannot take work.
  Typing `! fairshare pickup` in the session asks its launcher to move it now (no check that the
  account is out, no wait for the reset: you asked), to the [target](#the-two-stages). When there
  is none, it says `fairshare: no account can take the work now; the soonest is play, usable at
  16:10; nothing done` and leaves the session as it is. In a session not started by `fairshare`
  nothing can stop the session, so it refuses and names the way that works: `fairshare handoff
  "<note>"` (a fresh session that reads your note).
- **From a terminal**, `fairshare pickup` resumes a recorded session, see [Pickup](#pickup).

Moving a session to another account reads its whole context once on that account, uncached: that
is the price of keeping its reasoning. For a lean start use a handoff. Each account is its own
organization to Claude Code, so a session resumed on another account goes on under a new id
(fairshare links it to the old one: role, workers, checkpoint note) and Claude Code drops its
earlier thinking with a notice. Resumed on the same account it keeps its id and loses nothing.
Only a terminal can do that move: in the background, Claude Code holds a session resumed on
another account at a dialog that asks a person to approve the account (a fork too), so a
background pickup onto another account starts a fresh session there instead (see
[Pickup](#pickup)).

## Pickup, handoff, switch

Three ways to continue in another session, each with `--model M`, `--effort E` (override the
session's latest, which carry over otherwise) and `-a ID` (that account, skipping the ranking
and the target rule; the folder trust check still applies):

| command | what starts |
|---|---|
| `fairshare pickup` | the same session, resumed on the [target](#the-two-stages), with its whole context (in the background: a fresh session that reads its transcript) |
| `fairshare handoff ["<note>"]` | a fresh session on the target that first reads a handoff note (what was done, what is next, open decisions, files touched); this session's workers on its account move to the target first |
| `fairshare switch` | a fresh session on the best account with nothing carried but the folder, the model and the effort |

`pickup` and `handoff` go to the target: the first account of the start ranking, other than the
session's own, that can take the work (see [The two stages](#the-two-stages)). A handoff starts a
fresh session, so for it the session's own account counts too: with room there and none
elsewhere, it hands off on the same account. To stay on it whatever the ranking says, name it:
`fairshare handoff "<note>" -a <its id>`; its workers there then stay where they are. With no target, pickup changes nothing (`no
account can take the work now; ... nothing done`). Handoff, in a session started by `fairshare`, waits
(next paragraph); in any other session it changes nothing and says what to do instead, in the
words of the handoff stage line (write your checkpoint now, then keep working; when the limit
stops this session, Claude Code resumes it at 15:40). Either way one line says why for each
account (`fairshare: why: b: five_hour 97% used, resets in 13.0h, usable at 08:00; c: same
login as a`).

<a id="handoff-that-waits"></a>**Handoff that waits.** When no account can take the work, the
launcher still stops the session, has its note written when none was given (on the session's
own account while it has any room left: one short turn; when it cannot be written, the fresh
session reads the transcript instead), and then:
- stops each worker of the session that Claude Code lists running on the session's account (one
  that cannot be stopped stays: its limit stops it and Claude Code resumes it at the reset);
- waits, with or without a terminal, until an account can take the work, checking again just
  after the first one may (its window or the session's model week resets; every
  `refresh_minutes` when no reset is known), and says once per
  new time `fairshare: no account can take the work now; waiting: the first account resets at
  10:00 · the handoff note: <path> · Ctrl-C stops waiting` (with a planned full reset due:
  `..., or once the full reset planned on b is used`);
- then continues the stopped workers on that account (as `fairshare pickup <its id>` would; one
  you picked up yourself meanwhile is left alone) and starts the fresh session there, which
  reads the note first.

Keep the terminal open: only this launcher knows what it stopped, so if it is closed, or the
computer restarts, nothing continues by itself (`fairshare pickup` does, by hand).

Ctrl-C in any of these steps starts no fresh session and says how to go on: the note, the stopped
session (`fairshare: to resume the session itself later: fairshare run -a a -- --resume
<id>`) and each stopped worker (`fairshare: to continue its stopped worker 5e55105e: fairshare
pickup <its id>`) not continued yet. To hand off by hand, start a session that reads the note's
path first.

**Handoff moves the workers first.** Each worker of the session that Claude Code lists running
on the session's account is picked up onto the target, when that is another account, as
`fairshare pickup <its id>` would (it is stopped, then continued in the background by a fresh
session under its name that reads its checkpoint note and transcript; one line each says what
happened). A
worker that cannot be moved stays: its limit stops it and Claude Code resumes it at the reset.
Workers on other accounts stay where they are, and become the fresh session's workers.

**Handoff with a note** (what the agent runs) saves the note as the session's checkpoint. When
your project already has its own way to hand off (a handoff file it writes somewhere, say), the
skill tells the agent to follow it and pass that file's path as the note, so the fresh session
reads your file; fairshare only carries the pointer. In a
session started by `fairshare`, the launcher then stops the session and starts the fresh one.
Without a launcher, the fresh one starts in the background: fairshare prints `handing off <id> to
a fresh session on <account>, in the background`, the fresh session is told that the old one
handed over at that time and may still be running, and the command ends with `this session keeps
running: stop here and leave the work to the new session`. fairshare never stops a session it
did not start, so the old agent must stop itself.

Either way the fresh session takes the old one's place: `status`, `watch`, `checkpoint --request`
and `pickup <old id>` find the fresh one, and workers the old session started are now its
workers. It starts in the folder the old session started in, even when the old one's shell had
moved into another (a worktree, say). It is named after the old session, as Claude Code lists it
(`fairshare-6a`, or the name you gave it), with the next handoff number: `fairshare-6a-h2`, then
`fairshare-6a-h3`; when that name cannot be read, after the folder. A worker's fresh session
keeps the worker's name. A switch takes nothing over.

A pickup keeps the session's name: the launcher reads it while the session still runs and gives
it to the resumed one once the old one has stopped; a pickup that stops a background session
first (below) does the same. A background pickup of a session Claude Code no longer lists is
named `pickup-<first 8 of its id>`, and on the session's own account it passes no name at all
(see below). A worker keeps its own name.

**Handoff with no note** (`! fairshare handoff`, you, in the session) has the launcher stop the
session, resume it headless for one turn that writes the note (no tools), then start the fresh
session in the same terminal. Meanwhile one line shows what it is doing, with a spinner and a
clock: checking accounts, reading the session, thinking, writing the note (with its word count so
far), `c = skip`. If the note cannot be written (an error, no answer in 5 minutes, `c`, no
account that can work), it says why in one line and picks the session up instead (a [handoff
that waits](#handoff-that-waits) starts fresh all the same). Handoff
refuses outside a session, and refuses no note in a session `fairshare` did not start (ask the
agent: `/fairshare handoff`).

**A switch** prints how to resume the old session (`fairshare run -a work -- --resume <id>`),
then starts the fresh one. It works only in a session started by
`fairshare`: in any other it says to `/exit` and run `fairshare`. Bare `fairshare` inside a
session is `fairshare status`: it never starts a session inside another, nor ends the one it runs
in (up to 0.5.1 it was the switch).

**The model must be available.** An account whose own week for that model is spent is skipped.
When no account that can work has it, a terminal asks whether to start on the top account with
its default model or quit; without a terminal it refuses, naming `--model`. A session that
names no model is checked against the model it would start on (`ANTHROPIC_MODEL`, or `model` in
your settings): an account with that model's week spent is skipped, and when every account has
it spent, fairshare starts as ranked and prints the per-model warning listed under
[Usage at launch](#usage-at-launch).

`! fairshare ...` and `/fairshare ...` are the same commands by two routes:

| | `! fairshare ...` | `/fairshare ...` |
|---|---|---|
| runs | at once, in your shell | through the agent, which runs `fairshare ...` |
| costs | no model turn | one turn |
| when the account is out | works | does not (the agent cannot answer) |
| `handoff` with no note | the launcher has the session write it | the agent writes it and runs `fairshare handoff "<note>"` |

`fairshare transcript <id> [--tail N]` prints what a recorded session said (the last 40 messages
by default), words only: no tool calls, tool output or thinking. A `!` command you typed shows as
`user ran: <command>` and its output as `output:`, at most 20 lines. A record with no transcript
says `no transcript recorded for <id>`.

### Pickup

`fairshare pickup` continues **the same session, under its own id**; it never makes a copy,
except where Claude Code cannot continue it: a background pickup onto another account starts a
fresh session there, under the session's name, that reads its checkpoint note and transcript, and
takes its place (as a handoff's does). fairshare says so: `fairshare: 0a1b2c3d runs on a, so in
the background it continues on b as a fresh session that reads its transcript (Claude Code would
wait for a person to approve the account); to keep its whole context, pick it up from a terminal:
fairshare pickup <id>`, then prints `continued as session <new id> on b`. It takes `[SESSION]
[-a ID] [--bg] [--model M] [--effort E]`; SESSION is the session id or its first characters.

- **From a terminal**, `fairshare pickup <id>` resumes the session in the foreground, in its
  folder, on the target; `--bg` does it in the background (`claude --bg --resume`; the target
  must trust the folder or get that trust copied from another account; Claude Code prints how
  to attach to it; background sessions open links in the system browser). Inside another
  session, or with no terminal, it runs in the background.
- **A session that may still run** (its account lists it running) is never resumed alongside
  itself, since two processes would write one transcript:
  - a background session, from a terminal: `fairshare: 0a1b2c3d is still running in the
    background. Stop it and continue it here? [Y/n]`. When it is in the middle of a turn, a line
    says first that the turn is lost (its conversation is kept). Yes stops it (as `fairshare run
    -a <account> stop <id>` would), waits a few seconds until Claude Code no longer lists it,
    then continues it under its name (in place; with `--bg` onto another account, fresh). A
    stop that fails, or a session still listed, does nothing. No does nothing.
  - a session open in a terminal is never stopped: `0a1b2c3d is open in a terminal; not picked
    up. Exit it there, then pick it up (it resumes in place)`.
  - with no terminal (an agent, a script), or when Claude Code's list cannot be read, nothing is
    stopped: `0a1b2c3d is still running; not picked up. If it is yours, stop it first
    (fairshare run -a work stop <id>), then pick it up`.
  - **your own worker**, picked up by its main session (or the session that main session went on
    as, after a handoff or a pickup): stopped without asking, since fairshare started it and its
    main session manages it, then continued on the target (fresh, in the background). A worker
    in the middle of a turn gets one line saying that turn is lost (its conversation is kept);
    one stopped by its limit loses nothing. A stop that fails, or a worker still listed, does nothing, as above.
  A session stopped by its limit is no exception: left waiting for its reset, it still runs.
  Nothing is stopped when no account can take the session.
- **On the session's own account (`-a`), a background pickup of a background session passes only
  the resume and its prompt.** Claude Code keeps a background session's own saved name, model and
  effort, and starts a copy if anything else is passed. A session counts as a background one
  when it is a worker, or when Claude Code lists it with that kind among the account's sessions,
  ended ones included (`agents --json --all`); any other keeps its name, model and effort
  passed as before. For a background one, `--model` or `--effort` there is refused; on another
  account they apply to the fresh session. If Claude Code still starts a copy for its own reasons (the
  session runs elsewhere, its saved state cannot be read), fairshare says so, with Claude
  Code's `note:` line, and links the copy; it never claims the session continued in place.
- **The list.** Bare `fairshare pickup` from a terminal, outside a session,
  lists up to 8 recorded main sessions whose folder is still there: those in the current folder
  first, then stopped by their limit first, then the most recently seen:

  ```
    1  0a1b2c3d  api   a  at its limit, resets 10:30                  seen 07:01      "Fix the date parser so that a missing year takes …"
    2  9f8e7d6c  api   b  running in the background, asks to stop it  seen 07:58      "Now add a test for December to January."
    3  5e6f7a8b  docs  c  open in a terminal                          seen 07:50      "Review the changelog"
    4  1f2e3d4c  docs  a  stopped                                     seen Wed 16:00  "Rewrite the install section"
  fairshare: workers are not listed (their main session manages them); fairshare pickup <id> still takes one by id
  Pick up which? [1]:
  ```

  The last column is the last message you typed in that session (from the end of its
  transcript, shown only here; the prompts fairshare itself sends, such as "fairshare moved this
  session …", are skipped). A running row says what picking it does
  (`asks to stop it`, or `open in a terminal`). Enter takes the first row, a number picks one,
  anything else asks again; end of input or Ctrl-C does nothing. Without a terminal the list
  goes to stderr, nothing is asked, and the exit code is 2.

## Workers

Small, short work can go to a subagent as usual (fairshare tells subagents nothing). Big or long
work goes to a worker, which can be stopped, moved and picked up on its own. fairshare installs a
skill in the hub (`skills/fairshare/`) that teaches the main session all of this; you can also
run the commands yourself, from inside a session:

- `fairshare worker --name NAME --model M --effort E "<prompt>"` starts one on the best account
  that has that model's week left (`--account ID` to choose) in the current folder and prints
  `worker fs-watch-stops started on b (session 9f8e7d6c)`. The name is required and unique across
  every recorded worker; the skill has the agent use the task in a few words with a short project
  prefix. The main session chooses the model and effort (both required; `--effort none` for a
  model without effort levels); the skill tells it to fit them to the task. The worker's prompt
  starts with one line telling it to checkpoint when asked.
- `fairshare worker --remove NAME` (the name, or the worker's session id or the start of one)
  is for when the main session is done with a worker, its result merged or used: it runs
  Claude Code's own `rm` for that session on the account the worker runs on (what `fairshare run
  -a ID rm <id>` would run) and marks the worker removed, so `watch` says nothing more about it
  (no checkpoint, turn end, waiting, idle or ended line). It prints `worker fs-parser removed
  (5e55105e on b); watch will not speak of it`. The conversation is kept; a worktree is deleted
  only if Claude Code made it. When `rm` refuses (it would lose unpushed work), its message is
  printed, the worker stays unmarked and the exit status is 1; a name that is none of this
  session's workers exits 2.
- `fairshare watch` waits until something concerns this session and prints one line per event:
  the [handoff stage](#the-two-stages) (its own account's, or a worker's account's), a worker
  wrote a checkpoint (with the note's path), a worker was
  stopped by its limit (with when that limit resets, since Claude Code resumes the worker by
  itself then, and `fairshare pickup <id>` to move it now), a worker ended its turn and is
  waiting (`worker fs-watch-stops ended its turn and is waiting: fairshare transcript 5e55105e --tail 1`;
  when it left background tasks running, the line says how many: it wakes again when one ends),
  a worker waits for an answer only a person can give (a question, a permission prompt or
  another dialog, in the middle of a turn: `worker fs-parser is waiting for an answer (a
  question, a permission prompt or another dialog) that only a person can give: fairshare run
  -a b attach 5e55105e`; said once each time
  it starts waiting; the skill has the main session tell you; when that wait clears, or the
  worker ends in it, watch says once how it ended, read from the worker's transcript: `worker
  fs-parser no longer waits: a person allowed it` (or denied it, or `nobody answered, so it was
  denied (the prompt timed out)`; `(answered, or timed out)` when it cannot tell), so a wait
  that ended is not chased), a worker's context is 75% full, measured against the size at which
  Claude Code compacts it (`worker fs-parser has used 78% of its context before it compacts:
  fairshare checkpoint --request fs-parser`; said once, and again only after it fell below 50%,
  as a compaction does; a checkpoint written first keeps what the compaction's summary may
  drop), or a worker ended or went idle (never for a worker removed with `--remove`). A worker's turn end comes from its own `Stop` hook, which
  fairshare wires in the hub: Claude Code's list of sessions can call a worker busy for hours
  after it stopped. The main session keeps it running as a background command and starts it
  again after each event; `--timeout SECONDS` gives up with `nothing happened`.
- `fairshare checkpoint "<what is done, what is next>"` appends a dated note to this session's
  checkpoint file (in fairshare's state folder) and prints its path; a handoff's fresh session
  reads it first. `fairshare checkpoint --request <worker name | session | all>` asks workers for
  one (each hears it at its next step; `all` skips the workers watch saw end); `--show <worker or
  session>` prints a note.
- When the main session hands off, or is picked up under a new id, its workers follow it (watch
  and `checkpoint --request` reach them from the new session) and each worker hears it once at
  its next step: `fairshare: your main session is now <new id> (<its name>): it continued <old
  id>. Reach it there.` The name is the one Claude Code lists the new session under (messages
  between sessions go by name); without one, the id alone. A pickup under the same id says
  nothing.
- A worker stopped by its limit: wait for its reset, or `fairshare pickup <its session id>`
  from its main session stops it (left waiting for its reset it still runs) and continues it on
  the target, in the background, as a fresh session under its name, with its model and effort,
  that reads its checkpoint note and transcript. To move the main
  session itself: `fairshare pickup` (the same session) or `fairshare handoff "<note>"` (a
  fresh one).
- A worker that fails on its environment rather than its limit (every lookup of a system
  service refused, say, while your own shell on the same account works): Claude Code runs all
  background sessions of an account under one shared process, which keeps ready copies of itself
  for the next start, so a broken one passes the fault to every later worker and background
  pickup on that account. fairshare sees only limits and cannot tell. Recover by hand: stop the
  worker (`fairshare run -a <account> stop <id>`), stop that shared process when no other
  background session of the account needs it (`fairshare run -a <account> daemon stop --any`),
  then `fairshare pickup <id> --bg -a <account>` from a shell that works: the stopped worker
  resumes in place, under a fresh shared process.

## The two stages

fairshare starts every session on the best account (see [Starting a session](#starting-a-session))
and then says nothing to it while its account is in the **continue** stage. It speaks once the
account reaches the **handoff stage**, and only to a main session: a worker never hears from
fairshare about usage (its main session manages it), and a subagent hears nothing.

**When.** An account is in the handoff stage when 10% of a Pro 5-hour window or less is left on
either of its windows, counted in the same unit on every plan: on the 5-hour window, 10% left on
Pro, 2% on Max (5 times Pro), 1% on Ultra (10 times); on the week, one 5-hour window is counted
as 13% of a week (`per_short` in the plan file, measured on real usage), so about 1.3% of a Pro
week. Usage comes in whole percents, so this is the safe side. A limit that resets within 30
minutes is waited out instead: no handoff stage, the limit stops the session and Claude Code
resumes it at the reset ([When an account runs out](#when-an-account-runs-out)). A reset that
frees nothing (the 5-hour resets soon, but the week is nearly out) does not count.
No new session, worker, handoff or pickup starts on an account in the handoff stage while
another account is not in it; alone, or when every account is in it, the account is used as
before.

**The target.** A handoff, and a pickup, go to the first account of the start ranking, other
than the session's own (and the login it shares; a handoff counts its own too), that has the
session's model left and can
take the work: some room, enough to last until its own binding window resets, and, once that
has reset, room to spare so the session does not reach the handoff stage again at once. In
points of a Pro 5-hour window, the room it needs is 30 when its reset is an hour or more away,
20 with 45 minutes to go, 10 with 30 minutes (a straight line through these, capped at 30), and
30 right after its reset.

**What a main session hears**, at its next step (Claude Code's `PostToolUse` and
`UserPromptSubmit` hooks, which fairshare wires in the hub), once per instance of the window
that binds (and once more, as the handoff line, when a target appears after the no-target form
was said):
- with a target: `fairshare: account a is in its handoff stage: write your checkpoint and hand
  off now with fairshare handoff "<what is done, what is next, open decisions, files touched>";
  it moves this session's workers on a and continues the work on b.` The agent runs it;
  fairshare moves the workers and starts the fresh session (see [Pickup, handoff,
  switch](#pickup-handoff-switch)).
- with none, in a session started by `fairshare`: `fairshare: account a is in its handoff stage
  and no account can take the work now: write your checkpoint and hand off all the same with
  fairshare handoff "<what is done, what is next, open decisions, files touched>"; the launcher
  stops this session and your workers on this account, waits until the first account resets and
  continues the work there.` (see [Handoff that waits](#handoff-that-waits)).
- with none, in a session not started by `fairshare`: `fairshare: account a is in its handoff
  stage and no account can take the work now: write your checkpoint now (fairshare checkpoint
  "<what is done, what is next>"), then keep working; when the limit stops this session, Claude
  Code resumes it at 11:00.`
- when the stage ends while the session is still on that account because room came back (the
  window reset, or usage was credited back): `fairshare: the handoff stage on account a is over:
  keep working here.`; because its limit now lifts within 30 minutes (the room is as small as
  before): `fairshare: account a's limit lifts at 11:00: keep working here; if it stops this
  session first, Claude Code resumes it then.`
- for a worker of its own that runs on another account in the handoff stage, when a target
  exists: `fairshare: account b, where worker w-1 runs, is in its handoff stage: run fairshare
  pickup 5e55105e to continue the worker on a.`; with no target, nothing (the worker works on
  into its limit and Claude Code resumes it); and when that stage ends: `fairshare: the handoff
  stage on account b, where worker w-1 runs, is over: no pickup needed.`, or, when its limit now
  lifts within 30 minutes, `fairshare: account b's limit, where worker w-1 runs, lifts at 11:00:
  no pickup needed.` A worker stopped by its limit, ended or removed is not named.

`fairshare watch` says the same lines; whichever of the hook and `watch` comes first says each
once. Numbers older than twice `refresh_minutes` say nothing (fairshare asks for fresh ones
instead). The hook reads only local files; with nothing to say it prints nothing and takes well
under a tenth of a second. `fairshare status` shows each account's stage after its row's reason,
and the status bar shows `handoff` on an account in that stage.

## Who is drawing the quota

`fairshare status` lists, under each account, its live sessions, most recently seen first (at
most 5, then `+N more`). Live means running: a session that exits leaves the list at once (its
`SessionEnd` hook, which fairshare wires in the hub's settings); one that crashed, or was killed
before its hook ran, leaves 10 minutes after it was last seen. A session resumed under its own
id is back on its next status-line redraw:

```
> b   claude-pro   score  2.40  seven_day 40% used, resets in 25h · continue
    session 1f2e3d4c · Opus · api · main
    session 9a8b7c6d · Haiku · api · fs-watch-stops
    session 4d5e6f70 · Sonnet · web · main
```

Each line: the session id's first 8 characters, its model, its folder, and `main` or the
worker's name.

fairshare also records, and never shows or uses, what each session spends (Claude Code's own
running cost in the statusLine, `cost.total_cost_usd`: an estimate at API list prices) and, per
account, a usage log (`usage/<id>.jsonl` in fairshare's state folder: each new snapshot of its
windows with the cost its sessions drew since the one before). When a worker ends, or its cost
has not moved for 30 minutes, its cost and duration are kept on its worker record. This is data
kept for a later study of what a percent of each window costs; nothing in fairshare reads it.

## Status as JSON

`fairshare status --json` prints the same facts as `fairshare status` as one JSON object (indent
2) and nothing else on stdout, for scripts, status bars and other agents. It asks the same
questions, in the same way, and exits as `status` does; an error (no config, no accounts, no hub)
goes to stderr with nothing on stdout. Times are epoch seconds and numbers are raw. Every key is
always present: what does not apply is `null`. `schema` is `3`; it changes only when a key is
removed, renamed or changes meaning, and new keys can appear without it (read what you need and
ignore the rest). Schema 3 (0.5.0): `room`, `full_reset` and the sessions' `cost_last_hour` and
`share_last_hour_pct` are gone, `stage` is new, and sessions are listed most recently seen
first. Schema 2 (after 0.3.1) had `room` count to the limit.

```
{
  "schema": 3,
  "now": 1799999999.5,
  "top": "b",
  "why": "b before a (score 1.60 vs 1.00: ...); b: seven_day 20% used, resets in 50h; a: ...",
  "preference": null,
  "accounts": [ { "id": "b", "state": "ranked", "rank": 1, ... } ]
}
```

| key | meaning |
|---|---|
| `schema` | the version of this shape |
| `now` | the time `status` took its numbers |
| `top` | the id of the account a launch starts on (the `>` row); `null` when no account is ranked |
| `why` | the text after `why <id>:` in `status`; `null` when it prints none (the top account cannot take work, or no other can) |
| `preference` | `null`, or `{"account", "until", "honoured"}`: the account named by `fairshare prefer`, when it ends, and whether it is the one ranked first (`false`: it cannot take work now and the best account is used) |
| `accounts` | one object per account: the ranked ones first (best first), then the left out, then the same-login folders |

Each account:

| key | meaning |
|---|---|
| `id`, `plan` | the account's id and plan name (`null` when its plan has no plan file) |
| `state` | `ranked`; `left_out` (not signed in, not a subscription login, no plan file, ...); or `same_login` (one login in several folders is one quota, ranked once, under another id) |
| `rank` | ranked only: 1 for the best |
| `eligible` | ranked only: `false` when a window is at its limit, or when the account is in its handoff stage and another account is not; `status` marks the row `[avoid]` |
| `score` | ranked only: the policy's score; a spent window is negative |
| `usable_in_hours` | ranked only: hours until it can take work again; 0 when it can now |
| `reason` | ranked only: the reason the row shows (`seven_day 20% used, resets in 50h`) |
| `stage` | ranked only: `continue` or `handoff` (see [The two stages](#the-two-stages)) |
| `left_out` | left out only: why |
| `same_login_as` | same login only: the id ranked for that login |
| `windows` | the usage snapshot as stored, `{"<window>": {"used_pct", "resets_at"}}`, with each per-model week under its own key (`seven_day:<model>`); `null` with no snapshot |
| `usage_as_of` | when that snapshot was captured; `null` with none |
| `sign_in_ends` | when the sign-in ends; `null` when not known |
| `notes` | the lines `status` prints under the account, in order, except the sessions: plan or sign-in remarks, a failed usage probe, a spent per-model week, a sign-in ending soon |
| `sessions` | the live sessions `status` lists for the account (most recently seen first, at most 5): `{"id", "model", "folder", "role"}`: the full session id; its model's name; its folder's last part; `main` or the worker's name; `null` where `status` shows `-` |
| `sessions_more` | how many more live sessions there are than listed (`status`'s `+N more`); 0 for none |

## One assistant: the hub

Every account's folder in the hub links to one shared set of settings, CLAUDE.md, skills,
plugins, commands, agents, history, transcripts and project memory, so a session feels the same
whichever account it runs on. Before each launch fairshare checks the account's links and repairs
them without losing anything: a real folder Claude Code made is merged into the shared one
(clashing files keep both), new history lines are appended, a differing settings file is set
aside in `<hub>/backups/` with its diff shown, and it tells you in one line per item what it
changed. fairshare never deletes.

The usage hook lives in the hub's settings: `fairshare capture --then '<yours>'` records usage
for the account whose folder the session runs in, then runs your own statusLine and prints its
line.

**Moving the hub.** Move its folder, then run `fairshare doctor --fix` (it asks where the hub is
now, or takes `--hub PATH`). It changes `hub` in `accounts.toml`, relinks every account (the
links are relative, so they hold), rewires the usage hook if needed, and shows you every place in
the shared settings that names the old path (your own hooks, say), renaming them only after your
yes. Until then a launch stops with "no hub at <path>" instead of quietly building a new, empty
hub at the old path. On macOS the login lives in the keychain, one entry per config folder, so
after a move accounts may read as signed out: `doctor --fix` names `fairshare join ID` for each.

## Folder trust

Claude Code asks whether you trust a folder, and remembers the answer per account, so a folder
you trusted on one account asks again on the next. When you start a session on a terminal in a
folder that some account does not trust yet, fairshare asks once, before Claude Code starts, with
Claude Code's own warning (it will be able to read, edit and execute files there):
- `[a]` trust it for all accounts that lack it (named);
- `[o]` only the account about to start, which fairshare remembers for this folder: it asks
  again only when a launch lands on an account that still lacks trust there;
- `[n]` no: nothing is written and nothing starts.

There is no default (Enter asks again). When the account about to start already trusts the
folder, `[n]` is not offered and `[o]` leaves the others as they are. `fairshare run -a ID` asks
about that account only. In your home folder itself fairshare never asks or writes (Claude Code
keeps trust there for one session only, by design), and without a terminal it asks nothing and
Claude Code asks for itself. What it writes is exactly what Claude Code's own "Yes, I trust this
folder" writes, in the same place, with a backup in `<hub>/backups/`.

Without a terminal fairshare never creates trust, but it may copy it: `fairshare trust [PATH]`
(default: the current folder) gives every account that lacks trust for that folder the trust
another account already has, one line per account (`b now trusts /path (copied from a)`). It
refuses in your home folder, for a folder where you answered `[o]` only, and when no account
trusts the folder yet (then start a session there from a terminal and answer the question). A
worker start and a background pickup copy trust the same way to the one account about to start.

## Browser per account

If you keep each account in its own browser profile, join (and setup) asks which one opens that
account's sign-in: the default browser, one of your Chrome profiles (listed by name), or a
command. It is stored as one line in the account's table in `accounts.toml` (`browser =
"chrome:Profile 1"` or `browser = "command:/path/to/program"`); edit or remove that line to
change it. fairshare writes a one-line launcher for it in `<hub>/browsers/` and points `BROWSER`
at it for that account's sign-in and sessions. Whether `/login` inside a session honours
`BROWSER` is not verified.

## doctor

`fairshare -v` (or `--version`) prints the installed version and nothing else; it needs no
config.

`fairshare doctor` checks the setup and changes nothing in your folders or settings, nor in
fairshare's own config and state. It runs Claude Code's sign-in check and `/usage` in each
account's hub folder, which are Claude Code's own commands. It checks
that the `claude` command is found (with its version), `accounts.toml` loads, the hub is where it
is configured, and for each account: its plan exists, its sign-in check answers (with the date
the sign-in ends), its usage probe answers (or is off) and its `.claude.json` still holds folder
trust where fairshare expects it. Then: the hub's statusLine still calls capture, its five hooks
(stop-failure, post-tool, prompt, stop, end) still call `fairshare hook`, fairshare's skill in the hub is
current, and the `fairshare` command they call runs. Last, for each alias of yours that still
starts Claude Code on a folder joined into the hub, with no block of fairshare's after it to
override it, a `warn` line (`warn  claude: alias work in ~/.zshrc still starts Claude Code on
your own folder, not on work's in the hub (run `fairshare aliases`)`); a warning does not fail
doctor. One line per check, account ids, alias names and plan names only, so the output can go
into a public issue; exit 0 when all pass.

`fairshare doctor --fix` repairs what it can first (a moved hub, missing links, a stale or missing
hook, a missing or outdated skill, shown as a diff), one line per fix, then runs the checks.

## Uninstall

`fairshare uninstall` changes nothing (there is nothing to undo in your own folders). It prints:
- each shell file that holds fairshare's block of aliases, and that `fairshare aliases --remove`
  takes it out;
- where the config is, and the `accounts.toml.bak-fairshare-*` backups beside it (one per
  `join`, `leave` or `doctor --fix` that changed the file);
- where the state folder is: usage snapshots, session records and checkpoint notes;
- where the hub is and what it holds;
- that the hub's accounts stay signed in (on macOS, one keychain entry per folder), and that
  `fairshare leave --logout <id>` signs one out before you delete the hub;
- how to remove the installed fairshare (`pipx uninstall fairshare-cli`);
- a prompt for your own agent to merge the hub's history back into your own folders. It leaves
  out what join never copies (`sessions/`) and fairshare's own skill.

## accounts.toml

The config lives at `~/.config/fairshare/accounts.toml` (or `$FAIRSHARE_CONFIG`); fairshare's
state (snapshots, session records, checkpoints) at `~/.local/state/fairshare` (or
`$FAIRSHARE_STATE`). `setup`, `join`
and `leave` edit it as text, keeping your comments, with a backup each time. Keys you may edit:

- top level: `hub`, the hub's path (`doctor --fix` changes it after a move);
- per account (one `[[account]]` table each): `id`, `plan` (a plan file's name), `provider` (optional while
  there is one), `capacity` (overrides the plan's;
  kept when the detected plan differs), `browser` (see [Browser per account](#browser-per-account)),
  `status_args`, `usage_args`, and `from` (the folder `join --from` copied, written by join: it
  matches your aliases to the account, see [Your own aliases](#your-own-aliases));
- `[policy]`: `resume_wait_minutes` (unset by
  default: a session stopped by its limit waits for Claude Code's own resume; a number N moves
  it automatically when the reset is more than N minutes away, `0` = always), `refresh_minutes`
  (default 5, at least 1), and the ranking's thresholds `short_hot_pct` (85: a short window this
  full is "nearly full"), `long_exhausted_pct` (98: a week or a short window this full is spent
  and cannot take work until it resets; a week with a planned [full reset](#full-reset): 100) and `grace_hours` (1: a nearly full, not spent, short
  window resetting this soon still takes work, when no other account can; not when its account
  is in the [handoff stage](#the-two-stages) and another account is not). Every number must be finite; `nan` and `inf` are a config error.
  `launch_pause` and `warning_move` are no longer used: an old file that sets them still loads
  (they are ignored), and `doctor` says you may remove them.

`status_args` replaces the sign-in check's arguments and `usage_args` the usage probe's (default
`auth status --json` and `-p --no-session-persistence --output-format json --settings
'{"disableAllHooks":true}' /usage`). Each takes a string, split like a shell would, or a list of
strings; anything else is a config error naming the key and the account. `usage_args = []` turns
the probe off. Without `--output-format json` fairshare can no longer tell whether the answer came
from the model.

## Exit codes

| code | when |
|---|---|
| 0 | done; for `run`, the session's own exit code is passed through (for `run -a ID <subcommand>`, Claude Code's) |
| 1 | an error: a config error, no hub at the configured path, no accounts yet, Claude Code not installed, an account that cannot be used, a failed `doctor` check; a `pickup` refused because the session may still run (or you said no to stopping it, or the stop failed), or nothing picked from the list; a `pickup` or `handoff` with no target |
| 2 | a usage error: an unknown command, account or session id, bare `pickup` with no terminal to ask (the list goes to stderr) or no session to list, `setup` or `join` without a terminal, `full-reset` on an account whose current week is not known, one of Claude Code's own subcommands without `-a` |
| 75 | no account can take work and there is no terminal to ask (or you chose not to wait) |
| 126, 127 | Claude Code could not be started (126) or was not found (127) |
| 128 + N | the session died of signal N |
| 130 | Ctrl-C while waiting for an account |

## Adding a provider or plan

- **Plan:** drop a TOML file in `src/fairshare/plans/` (windows and relative capacity; the short
  window is optional). Adding, removing or renaming a subscription changes only plan files; an
  account that still names a missing plan is left out with a message.
- **Provider:** implement the protocol in `providers/base.py` in a new file under
  `src/fairshare/providers/` and register it. Everything the vendor may rename is a named
  constant in that file. The policy never changes.
