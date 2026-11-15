### Method 1: Using Ubuntu System Settings (Recommended)

1. Open **Settings**:
   * Click the system menu in the top-right corner of the top panel (the status area with battery/volume/network icons) and select **Settings**.  
   *(Alternatively, click the **Show Applications** grid icon at the bottom-left of the dock, type `Settings`, and click the **Settings** icon).*
2. In the left sidebar of the Settings window, scroll down and click **Default Applications**.
3. In the right pane, locate the **Video** section.
4. Click the dropdown menu next to **Video**.
5. Select **VLC media player** from the list.
6. The preference is automatically saved.

---

### Method 2: Opening the Settings Panel via Terminal

1. Press `Ctrl + Alt + T` to open a terminal window.
2. Run the command to open the Default Applications configuration panel directly:
   ```bash
   gnome-control-center default-apps
   ```
3. Locate the **Video** entry in the right pane.
4. Click the dropdown menu and select **VLC media player**.

---

### Method 3: Via File Properties in Files (Nautilus)

1. Open the **Files** manager from the dock.
2. Locate any video file (such as `.mp4`, `.mkv`, or `.avi`).
3. Right-click the video file and select **Properties**.
4. Switch to the **Open With** tab.
5. Click **VLC media player** from the list of recommended applications.
6. Click the **Set as default** button at the bottom-right of the window.
