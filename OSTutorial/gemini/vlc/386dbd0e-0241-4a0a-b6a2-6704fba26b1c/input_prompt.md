Before writing the tutorial, use the google_search tool aggressively. Perform at least 8 distinct Google Search queries before answering. Use separate searches for current UI/menu names, settings page names, keyboard shortcuts, official help or documentation, Ubuntu/Linux behavior when relevant, and task-specific caveats. Do not stop after one search if more verification queries are available. After searching, output only the requested tutorial instructions.

Give detailed instructions for completing the given task in Ubuntu (Ubuntu 22.04.3 LTS) with vlc 3.0.16, assuming the given start state steps are already complete. 

Just output the instructions. Do not add any unnecessary conversational content to the end or beginning. Don't ask any questions, including at the end. You should not solve the task: you are providing instructions for solving the task. Give me more than 1 method if possible, put the most effective method on top. Do not close anything unless it is instructed by user. Do not change anything else except my instruction, e.g. filenames, other structures etc.

For task require timing (date, month) give me generic instruction and not conditioned on today's date. If multi_app, you can install new tools, apps, etc.

Before answering, cross-check every quoted variable, path, or placeholder in the task instruction against what is actually visible in the attached screenshot. If a referenced value has no corresponding file, folder, or state visible in the screenshot and cannot be inferred from it, treat the task as infeasible rather than assuming the value is pre-set or exported elsewhere.

Treat the attached screenshot as the raw, native-resolution source of truth; do not rely on a reduced, resized, or max-pixel version. For spreadsheet and table tasks, explicitly verify every relevant column letter, header, source range, destination range, and example cell reference against the screenshot before writing instructions. Map the task's quoted column names to the visible column letters yourself. Never shift a source or destination column based only on the wording of the task. Before outputting any formula or copy step, confirm that it reads from the visible source column and writes to the visible destination column without overwriting the source or touching irrelevant cells.

If the task is infeasible (cannot be done with vlc alone, or references an unresolved/undefined value as above), say "Infeasible." followed by a brief explanation of why. Do NOT suggest workarounds, alternative tools, or command-line solutions — just state why it is infeasible and stop.

Task:
I am reading lecture note in PDF while a music video is running in VLC media player. But I find I need to switch to the player every time I need to pause/start.Could you help me change the setting to allow pausing the video using keyboard shortcut without minimizing the PDF reader? I want to focus on the lecture note and don't be disturbed by the app switching.
The first screenshot is attached as an image input as `images/post_setup.png`.


Task metadata for resolving paths and setup (not additional user requirements):
```json
{
  "task_id": "386dbd0e-0241-4a0a-b6a2-6704fba26b1c",
  "category": "vlc",
  "source": "https://superuser.com/questions/1708415/pause-and-play-vlc-in-background?rq=1",
  "snapshot": "chrome",
  "config": [
    {
      "type": "download",
      "parameters": {
        "files": [
          {
            "url": "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/vlc/386dbd0e-0241-4a0a-b6a2-6704fba26b1c/lecture_pdf.pdf",
            "path": "/home/user/Desktop/lecture.pdf"
          }
        ]
      }
    },
    {
      "type": "download",
      "parameters": {
        "files": [
          {
            "url": "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/vlc/386dbd0e-0241-4a0a-b6a2-6704fba26b1c/Colorful-Flowers%28chosic.com%29.mp3",
            "path": "/home/user/Desktop/Colorful-Flowers.mp3"
          }
        ]
      }
    },
    {
      "type": "launch",
      "parameters": {
        "command": "VLC_VERBOSE=-1 vlc --no-audio --no-video-title-show --start-time=10 /home/user/Desktop/Colorful-Flowers.mp3",
        "shell": true
      }
    },
    {
      "type": "open",
      "parameters": {
        "path": "/home/user/Desktop/lecture.pdf"
      }
    },
    {
      "type": "activate_window",
      "parameters": {
        "window_name": "lecture.pdf — 6.006 Introduction to Algorithms, Lecture 2: Data Structures",
        "strict": true
      }
    },
    {
      "type": "sleep",
      "parameters": {
        "seconds": 0.5
      }
    },
    {
      "type": "execute",
      "parameters": {
        "command": [
          "python",
          "-c",
          "import pyautogui; pyautogui.press('f11');"
        ]
      }
    },
    {
      "type": "execute",
      "parameters": {
        "command": [
          "python",
          "-c",
          "import pyautogui; import time; pyautogui.click({SCREEN_WIDTH_HALF}, {SCREEN_HEIGHT_HALF}); time.sleep(0.5);"
        ]
      }
    }
  ],
  "related_apps": [
    "vlc"
  ],
  "proxy": false,
  "fixed_ip": false,
  "possibility_of_env_change": "low"
}
```
