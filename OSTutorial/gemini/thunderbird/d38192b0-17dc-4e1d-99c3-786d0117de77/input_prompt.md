Before writing the tutorial, use the google_search tool aggressively. Perform at least 8 distinct Google Search queries before answering. Use separate searches for current UI/menu names, settings page names, keyboard shortcuts, official help or documentation, Ubuntu/Linux behavior when relevant, and task-specific caveats. Do not stop after one search if more verification queries are available. After searching, output only the requested tutorial instructions.

Give detailed instructions for completing the given task in Ubuntu (Ubuntu 22.04.3 LTS) with thunderbird 115.6.0, assuming the given start state steps are already complete. 

Just output the instructions. Do not add any unnecessary conversational content to the end or beginning. Don't ask any questions, including at the end. You should not solve the task: you are providing instructions for solving the task. Give me more than 1 method if possible, put the most effective method on top. Do not close anything unless it is instructed by user. Do not change anything else except my instruction, e.g. filenames, other structures etc.

For task require timing (date, month) give me generic instruction and not conditioned on today's date. If multi_app, you can install new tools, apps, etc.

Before answering, cross-check every quoted variable, path, or placeholder in the task instruction against what is actually visible in the attached screenshot. If a referenced value has no corresponding file, folder, or state visible in the screenshot and cannot be inferred from it, treat the task as infeasible rather than assuming the value is pre-set or exported elsewhere.

Treat the attached screenshot as the raw, native-resolution source of truth; do not rely on a reduced, resized, or max-pixel version. For spreadsheet and table tasks, explicitly verify every relevant column letter, header, source range, destination range, and example cell reference against the screenshot before writing instructions. Map the task's quoted column names to the visible column letters yourself. Never shift a source or destination column based only on the wording of the task. Before outputting any formula or copy step, confirm that it reads from the visible source column and writes to the visible destination column without overwriting the source or touching irrelevant cells.

If the task is infeasible (cannot be done with thunderbird alone, or references an unresolved/undefined value as above), say "Infeasible." followed by a brief explanation of why. Do NOT suggest workarounds, alternative tools, or command-line solutions — just state why it is infeasible and stop.

Task:
Attach the my AWS bill to the email. The bill is stored at ~/aws-bill.pdf. Don't close it or send it. I haven't finish all the contents.
The first screenshot is attached as an image input as `images/post_setup.png`.


Task metadata for resolving paths and setup (not additional user requirements):
```json
{
  "task_id": "d38192b0-17dc-4e1d-99c3-786d0117de77",
  "category": "thunderbird",
  "source": "https://support.mozilla.org/en-US/kb/how-use-attachments",
  "snapshot": "thunderbird",
  "config": [
    {
      "type": "download",
      "parameters": {
        "files": [
          {
            "url": "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/thunderbird/d38192b0-17dc-4e1d-99c3-786d0117de77/invoice0123456789.pdf",
            "path": "/home/user/aws-bill.pdf"
          },
          {
            "url": "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/thunderbird/dd84e895-72fd-4023-a336-97689ded257c/thunderbird-profile.tar.gz",
            "path": "/home/user/thunderbird-profile.tar.gz"
          },
          {
            "url": "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/thunderbird/d38192b0-17dc-4e1d-99c3-786d0117de77/New-month%20AWS%20Bill.html",
            "path": "/home/user/.aws-bill-mail-body.html"
          }
        ]
      }
    },
    {
      "type": "execute",
      "parameters": {
        "command": [
          "tar",
          "-xzv",
          "--recursive-unlink",
          "-f",
          "/home/user/thunderbird-profile.tar.gz",
          "-C",
          "/home/user/"
        ]
      }
    },
    {
      "type": "launch",
      "parameters": {
        "command": "/usr/bin/thunderbird -compose \"from='Anonym Tester <anonym-x2024@outlook.com>',to=assistant@outlook.com,subject='New-month AWS Bill',body='$(cat /home/user/.aws-bill-mail-body.html)'\"",
        "shell": true
      }
    }
  ],
  "related_apps": [
    "thunderbird"
  ],
  "proxy": false,
  "fixed_ip": false,
  "possibility_of_env_change": "low"
}
```
