Before writing the tutorial, use the google_search tool aggressively. Perform at least 8 distinct Google Search queries before answering. Use separate searches for current UI/menu names, settings page names, keyboard shortcuts, official help or documentation, Ubuntu/Linux behavior when relevant, and task-specific caveats. Do not stop after one search if more verification queries are available. After searching, output only the requested tutorial instructions.

Give detailed instructions for completing the given task in Ubuntu (Ubuntu 22.04.3 LTS) with chrome 130.0.6723.58, assuming the given start state steps are already complete. 

Just output the instructions. Do not add any unnecessary conversational content to the end or beginning. Don't ask any questions, including at the end. You should not solve the task: you are providing instructions for solving the task. Give me more than 1 method if possible, put the most effective method on top. Do not close anything unless it is instructed by user. Do not change anything else except my instruction, e.g. filenames, other structures etc.

For task require timing (date, month) give me generic instruction and not conditioned on today's date. If multi_app, you can install new tools, apps, etc.

Before answering, cross-check every quoted variable, path, or placeholder in the task instruction against what is actually visible in the attached screenshot. If a referenced value has no corresponding file, folder, or state visible in the screenshot and cannot be inferred from it, treat the task as infeasible rather than assuming the value is pre-set or exported elsewhere.

If the task is infeasible (cannot be done with chrome alone, or references an unresolved/undefined value as above), say "Infeasible." followed by a brief explanation of why. Do NOT suggest workarounds, alternative tools, or command-line solutions — just state why it is infeasible and stop.

Task:
Could you help me unzip the downloaded extension file from /home/user/Desktop/ to /home/user/Desktop/ and configure it in Chrome's extensions?
The first screenshot is attached as an image input as `images/post_setup.png`.


Task metadata for resolving paths and setup (not additional user requirements):
```json
{
  "task_id": "6766f2b8-8a72-417f-a9e5-56fcaa735837",
  "category": "chrome",
  "source": "https://support.google.com/chrome/thread/205881926/it-s-possible-to-load-unpacked-extension-automatically-in-chrome?hl=en",
  "snapshot": "chrome",
  "config": [
    {
      "type": "download",
      "parameters": {
        "files": [
          {
            "url": "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/chrome/6766f2b8-8a72-417f-a9e5-56fcaa735837/helloExtension.zip",
            "path": "/home/user/Desktop/helloExtension.zip"
          }
        ]
      }
    },
    {
      "type": "execute",
      "parameters": {
        "command": "command -v unzip >/dev/null 2>&1 || (echo {CLIENT_PASSWORD} | sudo -S apt-get update -y && echo {CLIENT_PASSWORD} | sudo -S apt-get install unzip -y)",
        "shell": true
      }
    },
    {
      "type": "launch",
      "parameters": {
        "command": [
          "google-chrome",
          "--remote-debugging-port=1337"
        ]
      }
    },
    {
      "type": "launch",
      "parameters": {
        "command": [
          "socat",
          "tcp-listen:9222,fork",
          "tcp:localhost:1337"
        ]
      }
    }
  ],
  "related_apps": [
    "chrome"
  ],
  "proxy": false,
  "fixed_ip": false,
  "possibility_of_env_change": "low"
}
```
