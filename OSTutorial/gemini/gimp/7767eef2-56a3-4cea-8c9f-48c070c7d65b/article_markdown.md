### Method 1: Using the Preferences Menu (Recommended)

1. In the GIMP top menu bar, click **Edit**.
2. Select **Preferences** from the dropdown menu to open the Preferences dialog.
3. In the left-hand navigation pane of the Preferences window, locate the **Interface** section. If it is collapsed, click the arrow/plus sign next to **Interface** to expand it.
4. Click on **Theme** under **Interface**.
5. In the list of available themes on the right panel (Dark, Gray, Light, System), click **Light**.
6. Click the **OK** button in the bottom right corner of the Preferences dialog to apply the change.

---

### Method 2: Editing the GIMP Configuration File (`gimprc`)

1. Open the Terminal application (e.g., press `Ctrl + Alt + T`).
2. Run the following command to configure the theme to Light in GIMP's per-user settings:
   ```bash
   mkdir -p ~/.config/GIMP/2.10
   grep -q '(theme ' ~/.config/GIMP/2.10/gimprc 2>/dev/null && sed -i 's/(theme .*/(theme "Light")/' ~/.config/GIMP/2.10/gimprc || echo '(theme "Light")' >> ~/.config/GIMP/2.10/gimprc
   ```
3. Restart GIMP to reload the updated configuration if it does not update dynamically.
