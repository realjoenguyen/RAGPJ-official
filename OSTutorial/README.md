# OSTutorial

Step-by-step tutorials for OSWorld tasks, used as retrieval context by the
GTA1 RAG modes (`--rag_policy`, `--rag_judge`, R-WoM). ScienceBoard tutorials
are separate and stay in `tutorial_scienceboard/`.

## Layout

```text
OSTutorial/
├── human/<domain>/<task_id>/    # default tutorial root
├── gemini/<domain>/<task_id>/   # Gemini-generated tutorials, --ai_tutorials
├── tasks/                       # our changed and added OSWorld task JSON, task splits, exclusions
└── task_lists/                  # tasks_with_human_tutorials.txt, updated_tutorial_tasks.txt
```

`human/` is the default root and holds more than human-written tutorials. Its
`meta.json` `source_type` is `human_with_url` for 119 tutorials (written by
people, crawled from the web) and `ai_generated` for 258. `gemini/` holds 122
`gemini_generated` tutorials. `task_lists/tasks_with_human_tutorials.txt`
lists the 111 tasks with a human-written tutorial.

A tutorial folder contains some or all of:

```text
article_markdown.md  # tutorial text
meta.json            # task and source metadata (see below)
images.json          # downloaded-image manifest
images/              # local tutorial images, incl. images/post_setup.png
raw.json             # raw crawl or generation response
input_prompt.md      # generation prompt (gemini/ only)
```

Most folders are named by task id. A few older folders use `<row_id>_<slug>`
and are matched through `url_by_category_all.csv`.

## meta.json

Common fields: `id` (task id), `category` (OSWorld domain), `source_type`,
`url` / `urls` (sources), `instruction` (the task instruction the tutorial was
written for, when stored) and `paths` (files of this tutorial).

- **Paths are relative to the repo root**, e.g.
  `OSTutorial/human/chrome/<task_id>/images/x.jpg`. Code resolves them against
  the repo root, not the working directory.
- **`task_sha256`** is the SHA-256 of the task JSON the task resolver finds
  (`OSTutorial/tasks/examples/` first, then the upstream submodule) when the
  tutorial was last checked. The JSON is re-serialized with sorted keys first,
  so formatting does not count. If a task changes, the hash no longer matches.

## Using it

- Runs use `OSTutorial/human` by default (`--tutorial_osworld_dir`).
  ScienceBoard runs (`--dataset scienceboard`) default to `tutorial_scienceboard/`
  and `scienceboard_url_lookup.csv` instead.
  `--ai_tutorials` switches to `OSTutorial/gemini`, and
  `--ai_tutorials_for_human_tutorial_tasks` adds
  `--task_ids OSTutorial/task_lists/tasks_with_human_tutorials.txt`.
- The older directory names (`tutorial_osworld`, `tutorial_osworld_gemini`,
  `tutorial_firecrawl`, bare `tasks_with_human_tutorials.txt`) are still
  accepted as aliases.

## Gemini tutorial generation

The generator (not part of this release) fills `GTA1_scripts/prompt_tutorial.md`
per task and calls Gemini with the `google_search` tool. One template serves
OSWorld and ScienceBoard. It asks for:

- one primary method, without relaunching an app that is already open;
- changing only what the task asks;
- no invented names, and complete, valid typed input;
- covering the whole object, and answering question tasks;
- an end state that matches the target.

Two slots vary per task:

- `<step budget>` states the task's `steps` (ScienceBoard). It is empty for
  OSWorld, whose tasks have no `steps` and whose runs use 15 or 50.
- `<start files>` lists the files written by the task's `initialize` `touch`
  steps (path and text, cut at 6000 characters), such as TeXstudio
  `main.tex`. Edits are located by quoted text, not line number.

The code also prepends the no-answer-key rule, the no-false-infeasible rule
and a search instruction.

Search is billed per query, and Gemini picks the count itself. A prompt cap
like `--max-search-calls` is not enforced. ScienceBoard tasks averaged about 29
queries per task, and OSWorld about 10.

`tutorial_scienceboard/`: all 169 tutorials are Gemini output
(`source_type: ai_generated`) from gemini-3.8-flash. Celestia C-03's tutorial
is only the answer (`Submit the answer: 1966-047A.`). `generated_from` in
`meta.json` names the prompt round. Lean B-05 and B-07 say "Infeasible",
although no ScienceBoard task is infeasible.

## Tasks

`OSTutorial/tasks/` holds our changed and added OSWorld task JSON, task splits
and exclusions. `task_changes.jsonl` has one row per changed task, and
`CHANGES.md` is the rendered change record.
