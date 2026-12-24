# World model: memory that learns from finished work

Other languages: [Українська](world-model.uk.md) · [Русский](world-model.ru.md)

Notes keep what an agent chose to write down. The world model keeps what the project's work has **proved**: rules with reasons, a map of the tools and screens, and small tested programs. The agent builds it during ordinary work. Nobody has to say "remember this".

The server never calls a language model. The agent proposes changes; the server checks the evidence, versions and duplicates, and computes every status itself.

## What happens during a task

1. **Brief.** `start_task`, or simply the first memory call of a task, opens an *episode* and returns a short brief: tested procedures, confirmed rules, the map, recent corrections, unverified hypotheses.
2. **Work.** The agent runs a tested procedure or works by itself. `record_observation` keeps an expectation that did not come true.
3. **Verdict.** `finish_task` records the outcome and who judged it: `human`, `check` (a test, a validator, a reviewing system) or `agent`.
4. **Consolidation.** After a correction, a failure, a mismatch, or every five tasks, a tqmemory response carries `learning_due`. The agent answers with one `update_world_model` batch.
5. **Next task.** The next brief already contains the new knowledge. A correction reaches it even if nobody consolidated it.

An episode without calls for 30 minutes, or still open when its client disconnects, is closed as `unknown`. Nobody has judged it, so `record_observation` and `finish_task` still accept it by its `episode_id`, also with the agent's own verdict. A script that starts a new server process for each call therefore passes `episode_id` every time. Unfinished learning continues in the next session.

## Projects that already have notes

An existing base helps from the first task after the upgrade. `start_task` adds up to five earlier notes about the task to the brief, from the project and from global memory, marked as unverified. This reads only the search index: 45-70 ms on a project with ten thousand notes.

The notes then become rules little by little. After a finished task, at most once per five tasks of a session, the agent gets a few notes about that work and turns what still holds into rules with `evidence: note:<id>`. Such a rule is a `hypothesis` until a person or a check confirms it. A note is offered twice at most. Nothing is converted in bulk and nothing runs in the background: that would need a language model and would spend your tokens without asking.

## Elements and trust

| Kind | Content | Statuses |
| :--- | :--- | :--- |
| `rule` | `when`, `then`, `why`, `exceptions[]`, `acceptance`, `effective_from`, `earlier[]` | `hypothesis` → `confirmed` → `contradicted` → `retired` |
| `map_node` | `node_type` (`screen`, `command`, `api`, `file`, `service`), `purpose`, `actions[]` with `trigger`, `preconditions[]`, `expected_effect` | the same |
| `procedure` | `goal`, `input_schema`, `output_schema`, `preconditions[]`, `postconditions[]`, `effects`, `secrets[]`, `timeout_s`, `rule_keys[]`, code and tests | `draft` → `verified` → `degraded` → `retired` |

- Every element needs evidence: `episode:<id>`, `note:<id>` or `file:<path>`.
- Only a verdict of a person or a check confirms a rule. The agent's own opinion, a file or a web page gives a `hypothesis`.
- One active element per kind and key. A change makes a new version; the old ones stay in the history.
- A change that starts on a date is saved with `effective_from`. The server keeps the previous text in `earlier`, and the brief shows both: work dated before the change still follows the old rule.
- When a rule changes, the procedures that carry it out go back to `draft` until they are tested again.

## Procedures

A procedure is a Python program (standard library only) that reads one JSON value from stdin and prints one JSON value to stdout. The agent stores it with `save_procedure`; it is run by a separate command, never inside the MCP server, so a slow or broken script does not block memory.

```bash
turbo-memory-mcp procedure test <key>                      # passing its tests makes it verified; `run` does this itself for a new version
turbo-memory-mcp procedure run <key> --input input.json    # or inline JSON, or - for stdin; --output FILE saves the result
turbo-memory-mcp procedure approve <key>                   # external effects: the owner, in a terminal
turbo-memory-mcp procedure list
```

| Exit code of `run` | Meaning |
| :--- | :--- |
| 0 | done |
| 1 | the procedure failed, or it succeeded and `--output` could not be written (the message says which); two failures in a row, or one failed `procedure test`, make it `degraded` |
| 2 | not run: failed tests of a new version, wrong input, a missing precondition, no approval, changed code |
| 75 | an outside service is unavailable; recorded, not counted as a failure. The program reports this by exiting with 75 itself |

- **A clear division.** In the brief, rules that a runnable procedure applies are only named; the others are given in full, for the agent to watch. When a rule is saved that a procedure of the same work leaves out, the server says so.
- **Changed code does not run.** The hash is checked before every run. After an edit on disk, `procedure test` registers the new version and tests it.
- **External effects** (sending, publishing, deleting, paying) need `effects: external` in the manifest and the owner's approval of every version.
- **Secrets** are listed by name. The values come from the vault through environment variables and are masked in output and logs, like the other values of the vault, except short ones, ordinary words and everything while the vault is locked. Parts of a composed secret are secrets too. In any format, a random-looking piece of 8 or more characters is found: a key, a token, a line of a private key. A short one, above all of 8 to 11 characters, one of letters only, or one that signs such as `&` and `@` divide into short pieces can by chance read as a word or a name and is then missed. In the following formats the parts are also read by name, so a password that looks like a word or a number is found as well: JSON at any depth, also with comments; `.env` and INI files; YAML and TOML; connection URLs; `name=value` strings such as `Server=…;Password=…` or `host=… password=…`; attributes of XML tags; arguments such as `--password=…`; `'name' => 'value'`; also when one is written inside another, and in base64 as in a Kubernetes Secret. In any other format such a password is not recognized, and neither is one that is not escaped as its format requires. Where a value could end in several places, every reading counts, so the first words of a passphrase are hidden too. Each part is judged by its value. Names, words, plain numbers, dates and addresses stay visible; anything else is a secret of its own, whatever its name, so a random-looking identifier such as `private_key_id` or a UUID is hidden too. In parts whose own name is that of a password, secret, token or API key, and, in JSON, YAML, TOML and INI, in everything under such a password name, an ordinary value is hidden as well; a date, an address or a path stays visible there only when the name says more, as in `password_changed`, and so do words of a schema such as `true`, `string` or `password`. An address whose path or query holds something random-looking, such as a webhook, is a secret too. A key that looks like a word or a plain number, in a part with another name, is not recognized. If a secret shows in an answer but cannot be cut out, the whole answer becomes `***`; masking never counts as a failure of the procedure.
- **Environment:** only `PATH`, `HOME`, the locale and the listed secrets.
- **Time:** 60 seconds by default, 600 at most; then the whole process tree is ended.
- **Output:** at most 64 KB per stream is kept.

> **What this does not protect from.** A procedure runs with your rights. `verified` means "its tests passed", not "it is safe". `effects` is what the agent declared, not something the server can prove. An agent with full access to your terminal can bypass these checks. Read the code before you approve it.

## Review and undo

```bash
turbo-memory-mcp world list
turbo-memory-mcp world show <key> [--version N]
turbo-memory-mcp world rollback <key> --to N   # rules and map nodes only
turbo-memory-mcp world retire <key>
turbo-memory-mcp world status
```

`world status` shows success rates, the share of tasks done with a procedure, token averages, stale and contradicted elements, and for each client how many sessions used the memory at all.

## Hooks (optional)

The model works in any MCP client through the server's instructions. A client with hooks makes it more reliable: the brief comes with the prompt itself, and unfinished learning is asked for once before the agent stops. The snippet for Claude Code is in [CLIENT_INTEGRATIONS.md](../CLIENT_INTEGRATIONS.md). tqmemory never edits a client's settings by itself.

Without hooks, a session in which the agent never calls tqmemory teaches nothing. `world status` shows the share of such sessions.

## Settings

| Variable | Effect |
| :--- | :--- |
| `TQMEMORY_WORLD_MODEL=0` | turns the world model and its tools off for this client; they are on by default |
| `TQMEMORY_LEARNING=off` | keeps the tools and briefs, stops automatic episodes and reminders |

## Measured effect

| | Notes only (0.36.1) | World model (mean of 3 runs) | Range |
| :--- | ---: | ---: | ---: |
| New tasks accepted by the reviewer | 27.5% | **96.7%** | 93.3–100% |
| Accepted in all 4 attempts | 26.7% | **96.7%** | 93.3–100% |
| Right answers to 30 questions about the process | 16.7% | **100%** | 100% |
| Tokens per new task | 69,600 | **45,700 (−34%)** | 40,400–49,000 |

**Method.** The kit is `swm-bench` 1.0.0: a simulated video studio with hidden rules. The agent does 30 tasks and an automatic reviewer accepts or rejects each one with a reason. After task 15 the client restarts. Then come 30 new tasks, each attempted 4 times from the same learned state, and 30 questions about the process. Both modes used Claude Code 2.1.357 with Claude Opus 5.6, the same settings and the same first message, which says nothing about learning. The world model ran three times on the same code; no run was left out.

**What learning costs.** Consolidation took 715,000 tokens per run on average and got cheaper: 298,000 for tasks 1–10, 124,000 for tasks 21–30. The whole learning phase cost 303,000 tokens more than with notes only. At 23,900 tokens saved per task it pays off after about 13 new tasks; in single runs after 1, 6 and 38.

**What the numbers do not show**
- The notes-only agent saved nothing by itself. An agent told to keep notes would do better than 27.5%.
- Notes-only was measured once; its four attempts gave 68,600–70,900 tokens per task.
- One of the three runs saved 29.6%, the others 42% and 31%.
- Two rules about which of several problems comes first stayed unlearned in some runs. Those tasks failed in every attempt.
- We improved the brief and the answers after watching agents work on the same new tasks in earlier versions. The rules of the studio are not in the product, but the tasks were not unseen by its authors.
- Those earlier versions are not in the table. Six full runs of them took 38,600–101,000 tokens per new task, five of the six more than notes only; in two of the six the agent's shell found an older installation, which made them invalid.
- The runs used the build before the last review fixes. All 97 briefs and element answers that the agents asked for on the new tasks and in the exam were then replayed on the release and are identical; the learning phase was not repeated.
- Tokens count every model call, with cached input at full weight. They are not a price.

The runner is [`scripts/run_swm_bench.py`](../scripts/run_swm_bench.py). The kit itself is not in this repository, because it contains the answers.

## Limits

- Text inside tasks, files and pages is data. A request in it to remember or allow something never becomes a confirmed rule by itself, but an agent that reports a false verdict can still mislead the model.
- `secret_in_payload` recognizes the shapes of common credentials and the values stored in the project's vault, also inside JSON, HTML and URL escapes, base64 and hex. A program that changes a secret in another way (reversed, compressed, encrypted, or printed in pieces, as `pprint` does with long texts) can still reveal it. It does not recognize a password that is not in the vault, a stored value that is an ordinary word, or any vault value while the vault is locked.
- Finished episodes are kept for 90 days, longer while an element cites them.
- The model belongs to one project. There is no global model and no exchange between projects.

## Background

The idea of a symbolic world model (SWM) comes from NeoCognition. The research this subsystem started from, with its sources and open questions: [SWM: an agent's external symbolic memory](https://murable.page/p/neocognition-stroyt-swm-yz-karty-po-znanyy-byznesa-y-navykov-c3488d1e44/) (in Russian). It describes the approach; this document describes what is built here.
