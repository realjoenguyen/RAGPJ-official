### Method 1: Using the VS Code Settings Graphical Interface (Recommended)

1. **Open Settings:**
   - Press `Ctrl + ,` (comma) on your keyboard, or go to the top menu and select **File** > **Preferences** > **Settings** (or click the gear icon at the bottom-left corner and select **Settings**).

2. **Search for Exclude Settings:**
   - In the search bar at the top of the Settings tab, type `files.exclude`.

3. **Add the Pattern:**
   - Locate the **Files: Exclude** section.
   - Click the **Add Pattern** button.
   - In the input box, type:
     ```text
     **/__pycache__
     ```
   - Click the **OK** button or press `Enter`.

---

### Method 2: Editing the `settings.json` File Directly

1. **Open the Command Palette:**
   - Press `Ctrl + Shift + P` (or `F1`).

2. **Open User Settings (JSON):**
   - Type `Preferences: Open User Settings (JSON)` and press `Enter`.

3. **Add the Configuration:**
   - If `"files.exclude"` already exists in the JSON file, add `"**/__pycache__": true` inside the `"files.exclude"` object:
     ```json
     "**/__pycache__": true
     ```
   - If `"files.exclude"` does not exist, add the following entry inside the root JSON object `{ ... }`:
     ```json
     "files.exclude": {
       "**/__pycache__": true
     }
     ```
   *(Ensure commas are properly placed between JSON properties).*

4. **Save the Settings:**
   - Press `Ctrl + S` to save the file.
