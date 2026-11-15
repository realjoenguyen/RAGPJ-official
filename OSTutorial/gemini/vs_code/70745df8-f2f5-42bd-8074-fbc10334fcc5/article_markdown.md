### Method 1: Via the Settings UI (Recommended)

1. **Open Settings:**
   - Press `Ctrl + ,` on your keyboard, or click **File** in the top menu bar, navigate to **Preferences**, and select **Settings**.
2. **Enable Auto Save:**
   - In the search bar at the top of the Settings tab, type `files: auto save`.
   - Locate the setting titled **Files: Auto Save**.
   - Click the dropdown menu and select **afterDelay**.
3. **Configure the Delay:**
   - Locate **Files: Auto Save Delay** (appearing directly below **Files: Auto Save**, or type `files.autoSaveDelay` in the search bar).
   - Click into the input box and change the value from `1000` to `500`.

---

### Method 2: Via `settings.json`

1. **Open the User Settings JSON:**
   - Press `Ctrl + Shift + P` to open the Command Palette.
   - Type `Preferences: Open User Settings (JSON)` and press `Enter`.
2. **Add or Modify the Settings:**
   - Inside the main enclosing curly braces `{ ... }`, add the following properties (ensure proper JSON comma separation between keys):
     ```json
     "files.autoSave": "afterDelay",
     "files.autoSaveDelay": 500
     ```
3. **Save Changes:**
   - Press `Ctrl + S` to save the `settings.json` file.
