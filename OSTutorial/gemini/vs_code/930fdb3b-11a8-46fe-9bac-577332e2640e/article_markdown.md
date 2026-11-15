### Method 1: Edit `keybindings.json` (Recommended)

1. Open the VS Code Command Palette by pressing **Ctrl + Shift + P** (or **F1**).
2. Type `Preferences: Open Keyboard Shortcuts (JSON)` and press **Enter**.
3. In the `keybindings.json` file that opens, add the following object inside the square brackets `[...]` (ensure proper comma separation if other keybindings exist):
   ```json
   [
     {
       "key": "ctrl+j",
       "command": "workbench.action.focusActiveEditorGroup",
       "when": "terminalFocus"
     }
   ]
   ```
4. Press **Ctrl + S** to save the file.

---

### Method 2: Configure via the Keyboard Shortcuts Graphical Interface

1. Open Keyboard Shortcuts:
   - Press **Ctrl + K Ctrl + S**, or
   - Go to the top menu bar and select **File** > **Preferences** > **Keyboard Shortcuts**, or
   - Click the gear icon (Settings) in the bottom-left corner and select **Keyboard Shortcuts**.
2. In the search box at the top, enter:
   ```text
   workbench.action.focusActiveEditorGroup
   ```
   (or search for `View: Focus Active Editor Group`).
3. Double-click the result **View: Focus Active Editor Group** (or select it and click the edit pencil icon on the left).
4. When the input prompt appears, press **Ctrl + J** on your keyboard, then press **Enter**.
5. Right-click the newly set entry and select **Change When Expression** (or press **Ctrl + K Ctrl + E**).
6. Type `terminalFocus` into the input box and press **Enter**.
