### Method 1: Via the Settings UI (Most Direct)

1. Click on the search input field at the top of the currently open **Settings** tab (which currently contains `workspace trust enabled`).
2. Clear the search field and type:
   ```text
   workbench.editor.wrapTabs
   ```
   *(Alternatively, searching for `wrap tabs` will also locate the setting).*
3. Locate the setting titled **Workbench › Editor: Wrap Tabs**.
4. Click the checkbox to enable it (a checkmark will appear). The description reads: *"Controls whether tabs should be wrapped over multiple lines when exceeding available space, or whether a scrollbar should appear instead."*

---

### Method 2: Via User Settings (JSON)

1. Open the user configuration file using either option:
   - Click the **Open Settings (JSON)** icon in the upper-right corner of the Settings tab bar (represented by a file icon with a small curved arrow).
   - Alternatively, press `Ctrl + Shift + P` to open the Command Palette, type `Preferences: Open User Settings (JSON)`, and press `Enter`.
2. Inside the root JSON object `{ ... }`, add the following key-value pair (ensuring commas separate existing entries properly):
   ```json
   "workbench.editor.wrapTabs": true
   ```
  
3. Press `Ctrl + S` to save the file.
