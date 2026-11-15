### Method 1: Using VLC Snapshot and the Files App (Most Direct)

1. **Capture the current video frame in VLC:**
   - In the VLC menu bar at the top, click **Video** and select **Take Snapshot** (or press **Shift + S** while VLC is active). 
   - A brief preview thumbnail of the frame will appear in the upper-left of the player, indicating the image has been saved to your `Pictures` directory.

2. **Set the captured snapshot as desktop background:**
   - Click the **Files** icon (the file cabinet/folder icon) on the left Ubuntu dock.
   - In the Files window sidebar, click on **Pictures**.
   - Right-click the newly created snapshot image (named with the prefix `vlcsnap-`).
   - Click **Set as Background...** from the context menu.

---

### Method 2: Using Ubuntu Settings (Appearance)

1. **Capture the frame in VLC:**
   - Click **Video** > **Take Snapshot** in VLC (or press **Shift + S**).

2. **Apply via Settings:**
   - Right-click an empty space on your desktop and select **Change Background...** (or open the top-right system menu, click **Settings**, and select **Appearance** from the left sidebar).
   - In the **Background** section, click the **Add Picture...** button.
   - In the file chooser dialog, navigate to the **Pictures** folder.
   - Select the newly captured snapshot file (`vlcsnap-...`) and click **Open**.
   - Click the newly added picture thumbnail to set it as your wallpaper.

---

### Method 3: Using the Terminal

1. **Capture the frame in VLC:**
   - Press **Shift + S** (or click **Video** > **Take Snapshot**) to save the current frame to `~/Pictures`.

2. **Set via `gsettings`:**
   - Press `Ctrl + Alt + T` to open a terminal window.
   - Run the following commands to find the latest snapshot and set it as your background for both light and dark modes:
     ```bash
     LATEST_SNAP=$(ls -t ~/Pictures/vlcsnap* | head -n 1)
     gsettings set org.gnome.desktop.background picture-uri "file://$LATEST_SNAP"
     gsettings set org.gnome.desktop.background picture-uri-dark "file://$LATEST_SNAP"
     ```
