### Method 1: Via the Settings UI (Most Effective)

1. In the currently open **Settings** tab, ensure the **User** tab is selected beneath the search bar (selected by default).
2. Click inside the search bar at the top (which currently displays `workspace trust enabled`), clear the existing text, and type:
   ```text
   Editor: Word Wrap Column
   ```
3. In the search results, locate **Editor: Word Wrap Column** (setting ID: `editor.wordWrapColumn`).
4. Click the numeric input box (default is `80`), delete the current value, and enter:
   ```text
   50
   ```
5. Click outside the input box or press `Enter` to commit the change.

*(Optional: To ensure lines wrap at this column width, search for `Editor: Word Wrap` and set it to `wordWrapColumn` or `bounded`)*.

---

### Method 2: Via User `settings.json` in VS Code

1. Open the user configuration file using either of these actions:
   - Click the **Open Settings (JSON)** icon (the file icon with a curved corner/arrow) located in the upper-right corner of the editor title bar.
   - Or press `Ctrl + Shift + P`, type `Preferences: Open User Settings (JSON)`, and press `Enter`.
2. Inside the root JSON object `{ ... }`, add or modify the following line:
   ```json
   "editor.wordWrapColumn": 50,
   ```
   *(Ensure proper JSON formatting with commas separating sibling properties).*
3. Press `Ctrl + S` to save the file.

---

### Method 3: Via Terminal

1. Open a terminal window (`Ctrl + Alt + T`).
2. Run the following command to edit `~/.config/Code/User/settings.json` directly using `jq` (or open it with a text editor):
   ```bash
   python3 -c "import json, os; p=os.path.expanduser('~/.config/Code/User/settings.json'); os.makedirs(os.path.dirname(p), exist_ok=True); data=json.load(open(p)) if os.path.exists(p) else {}; data['editor.wordWrapColumn']=50; json.dump(data, open(p, 'w'), indent=4)"
   ```
3. The change will immediately apply to VS Code.
