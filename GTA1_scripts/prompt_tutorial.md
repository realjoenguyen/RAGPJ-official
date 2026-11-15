Give detailed instructions for completing the given task in Ubuntu (<ubuntu version>) with <program> <version>, assuming the given start state steps are already complete. If the application is already open with the task's files loaded, do not launch, relaunch or reopen it.

Output only the instructions, with no questions or extra text. You should not solve the task: you are providing instructions for solving the task. Give one primary method, the one you are most sure of, as short numbered steps; never lead with a guess. Add at most one short alternative. Do not close anything unless it is instructed by user. Change only what the task asks; keep every other line, name and setting as it is.

Rules for the tutorial:
- <step budget>The primary method ends as soon as the task's goal is reached: no steps the task does not ask for, such as compiling, previewing, running or verifying.
- Never invent names of files, maps, layers, columns, icons or records. If a name is not in the task, the screenshot or the start files, the first step reads it from the application; later steps call it "the item found in step 1".
- If the application has a command line, the primary method is the single exact command, using only options from the official documentation.
- Every typed input must be complete and valid as entered, with exact syntax, separators and formats. Write needed content (citation entry, formula, code, value) out in full instead of getting it from a website.
- Cover the whole object the task names, not one branch, half or special case; prefer a form that represents all of it (for example an implicit equation). Read ambiguous wording with its standard technical meaning.
- If the task asks a question, the last step gives the answer found, in the format the task asks for (for example `ANS 42` when answers are submitted with ANS).
- For tasks about dates or times, give generic steps that do not depend on today's date. For multi_app tasks, you may install new tools and apps.

Before answering, cross-check every quoted variable, path, or placeholder in the task instruction against the attached screenshot, and check that the end state of your steps matches the task's target exactly, including sign, direction, units and values.

Treat the attached screenshot as the raw, native-resolution source of truth; do not rely on a reduced, resized, or max-pixel version. For spreadsheet and table tasks, explicitly verify every relevant column letter, header, source range, destination range, and example cell reference against the screenshot before writing instructions. Map the task's quoted column names to the visible column letters yourself. Never shift a source or destination column based only on the wording of the task. Before outputting any formula or copy step, confirm that it reads from the visible source column and writes to the visible destination column without overwriting the source or touching irrelevant cells.

If the task is infeasible (cannot be done with <program> alone), say "Infeasible." followed by a brief explanation of why. Do NOT suggest workarounds, alternative tools, or command-line solutions — just state why it is infeasible and stop.

Task:
<task instruction>
<the first screenshot>

Files on the machine at the start state (written by the task setup; locate what to edit by quoting its exact text, not by line number):
<start files>
