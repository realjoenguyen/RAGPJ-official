### Method 1: Change Maximum Volume in VLC Preferences (Recommended)

1. In the open VLC media player window, click on **Tools** in the top menu bar and select **Preferences** (or press `Ctrl + P`).
2. In the bottom-left corner of the Preferences dialog, locate **Show settings** and select the **All** radio button to display advanced settings.
3. In the left navigation tree:
   - Scroll down to the **Interface** category.
   - Click the arrow next to **Main interfaces** to expand it.
   - Click on **Qt**.
4. In the right pane, scroll down to the bottom to find the **Maximum Volume displayed** setting.
5. Change the value in the input box from `125` to `200`.
6. Click the **Save** button in the bottom-right corner of the Preferences window to apply the change.

---

### Method 2: Update the VLC Configuration File via Terminal

1. Open the Terminal application (or press `Ctrl + Alt + T`).
2. Run the following command to update the `qt-max-volume` setting to `200` in the VLC configuration file:
   ```bash
   sed -i 's/^#*qt-max-volume=.*/qt-max-volume=200/' ~/.config/vlc/vlcrc
   ```
3. If the setting does not already exist in the file, append it by running:
   ```bash
   grep -q "^qt-max-volume=" ~/.config/vlc/vlcrc || echo "qt-max-volume=200" >> ~/.config/vlc/vlcrc
   ```
