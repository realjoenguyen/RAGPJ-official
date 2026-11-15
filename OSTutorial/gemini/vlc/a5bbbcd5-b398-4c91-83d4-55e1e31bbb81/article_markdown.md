### Method 1: Via VLC Preferences & View Menu (Recommended)

1. **Open Preferences:**
   * In the open VLC window, click **Tools** in the top menu bar and select **Preferences** (or press `Ctrl + P`).

2. **Enable Persistent Minimal View:**
   * In the Preferences window, make sure the **Interface** tab is selected (selected by default).
   * Under the **Look and feel** section, check the box labeled **Start in minimal view mode**.
   * Click the **Save** button in the bottom right corner of the Preferences dialog.

3. **Apply Minimal View Immediately:**
   * In the main VLC window, click **View** from the top menu bar and select **Minimal View** (or press `Ctrl + H`).
   * The bottom playback controls/toolbar will now be hidden, and this minimal interface mode will persist across VLC restarts.

---

### Method 2: Via Configuration File (`vlcrc`) & Hotkey

1. **Update VLC Configuration File:**
   * Open a terminal window (`Ctrl + Alt + T`).
   * Run the following command to permanently enable the minimal view in your user configuration:
     ```bash
     sed -i 's/^#*qt-minimal-view=.*/qt-minimal-view=1/' ~/.config/vlc/vlcrc
     ```
     *(If the line does not exist, append it: `echo "qt-minimal-view=1" >> ~/.config/vlc/vlcrc`)*

2. **Toggle the Current Window:**
   * Switch to the running VLC window and press `Ctrl + H` to immediately enter minimal view mode.
