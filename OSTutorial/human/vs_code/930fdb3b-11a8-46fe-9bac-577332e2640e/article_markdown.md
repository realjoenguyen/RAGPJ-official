**If you want to manually add the bindings to toggle between terminal and editor, do this:**
1.  Open keyboard shortcuts (**Command Palette** > **Preferences: Open Keyboard Shortcuts**)
    ![Open Keyboard Shortcuts](images/4qq35.png)
2.  Find **Terminal: Focus Terminal**, set your preferred keybinding, and set the **When** value to `!terminalFocus` (right-click > **Change When Expression**)
3.  Find **View: Focus Active Editor Group**, set your preferred keybinding (can be same so it acts as a toggle), and set the **When** value to `terminalFocus`.
    ![keyboard shortcuts](images/FCKEA.png)