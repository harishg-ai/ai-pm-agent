# AI Project Manager Agent: write-up

## The core problem

Extracting tasks from a transcript is easy. What makes this product hard is trust: a project manager will only stop
rewriting the status by hand if the agent is never confidently wrong about the things they are accountable for (who
owns something, when it is due, whether it is really done). Speech is vague ("someone should", "by Friday", "the
login thing is done"), and a plausible guess is worse than a blank, because it gets approved without being read.

## My approach

The obvious build is to let the model do everything: give an agent the transcript and Jira/GitHub tools and let it
decide what to write. I split the work instead. **The model proposes, and code decides what may be shown.**

```
transcript ─▶ one structured AI call (schema-validated) ─▶ deterministic checks ─▶ review queue ─approve─▶ Jira
               (sees Jira issues + linked GitHub work)       (sources, owner, date,     (idempotent writes,
                                                              key exists, PR state)      history, notifications)
```

One schema-constrained call per meeting returns every item with the transcript line numbers that support it. Then
plain code checks each one before a PM ever sees it. An item whose lines don't exist is dropped. An owner is kept
only if that person is named in the cited lines or is the speaker committing themself; otherwise it shows as
*missing*. Deadlines are resolved from the spoken words against the meeting date by rules, not by the model, and
only if those words are actually in the cited lines. A status change must name a real Jira key; GitHub evidence moves
its confidence up (merged PR) or down (open PR), and anything below the threshold is marked for the PM to decide.

All three systems sit behind MCP servers, and the AI sits behind a two-function provider interface. Teams can then
be swapped for an upload, and Claude for a self-hosted model, without touching the pipeline. That was tested for
real: the build was verified on Google's free Gemini tier through the same interface, and it scored 100% on the eval
set (owners, dates, status matches, no invented owners) with no code changes.

## The hardest decision

How much to let the agent act versus how much to constrain it. A tool-using agent loop could look up Jira, check a
PR, then decide, and that is more flexible. But its mistakes are hard to see, its cost and latency vary, and "never
guess" turns into a prompt instruction you hope it follows. I weighed three options: a free agent loop, a pure
rules engine, and a single constrained extraction followed by code checks. I chose the third. The model does
what only it can do (understanding speech and matching "the login thing" to CPR-1). Code does what must be
reliable (dates, provenance, existence, GitHub state, idempotent writes). The cost is some recall: a correct item
with a sloppy citation gets dropped. I accepted that, because a missing item is noticed in the meeting, while a wrong
one ends up in Jira.

## What I left out

* The pre-meeting status check and true per-project learning. Today, past edits and rejections are fed back as
  examples in the prompt. That is a start, not a learning system.
* Teams transcripts are implemented against Graph but were demoed via upload (no transcription licence). Teams
  notifications go to a channel webhook, not to individual chats.
* Matching speakers to people relies on names and aliases. Diarised audio ("Speaker 2") needs a PM to map voices.
* The forecast is throughput-based and simple. It should use Jira history and estimates.
* Next steps: grow the eval set from real PM corrections, run it in CI on every prompt or model change, and add
  Jira webhooks so the record updates within minutes, not on a polling interval.
