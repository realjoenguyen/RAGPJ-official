### Method 1: Configure a Global Hotkey via VLC GUI (Recommended)

1. **Activate the VLC window:**
   - Click on the VLC media player window to bring it into focus.

2. **Open VLC Preferences:**
   - In the top menu bar of VLC, click **Tools** and select **Preferences** (or press `Ctrl + P`).

3. **Navigate to Hotkeys Settings:**
   - In the Preferences window, click the **Hotkeys** icon in the sidebar or bottom-left category list.

4. **Assign the Global Play/Pause Key:**
   - In the actions table, find the row labeled **Play/Pause**.
   - Move to the **Global** column (to the right of the "Hotkey" column) on the **Play/Pause** row.
   - Double-click the cell in the **Global** column. A key-press prompt dialog will appear.
   - Press the key combination you wish to use globally (for example: `Ctrl+Alt+P` or `Ctrl+Alt+Space`).

5. **Save Settings:**
   - Click the **Save** button in the bottom right corner of the Preferences dialog.

---

### Method 2: Configure via VLC Configuration File (`vlcrc`)

1. **Open Terminal:**
   - Press `Ctrl + Alt + T` to open a terminal window.

2. **Update the Configuration File:**
   - Run the following command to set the global shortcut for play/pause (example uses `Control+Alt+p`):
     ```bash
     sed -i 's/^#\?global-key-play-pause=.*/global-key-play-pause=Control+Alt+p/' ~/.config/vlc/vlcrc
     ```
   - If `global-key-play-pause` is not present in the file, append it:
     ```bash
     grep -q "global-key-play-pause" ~/.config/vlc/vlcrc || echo "global-key-play-pause=Control+Alt+p" >> ~/.config/vlc/vlcrc
     ```
