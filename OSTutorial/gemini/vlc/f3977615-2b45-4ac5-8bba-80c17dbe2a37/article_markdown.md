### Method 1: Modify VLC Preferences (Recommended)

1. In the open VLC window, click on **Tools** in the top menu bar and select **Preferences** (or press `Ctrl + P`).
2. In the **Simple Preferences** window, ensure the **Interface** category is selected on the left/top.
3. Scroll down to the **Playlist and Instances** section.
4. Uncheck **Allow only one instance**.
5. Uncheck **Use only one instance when started from file manager** (if enabled).
6. Click the **Save** button in the bottom-right corner.
7. Now, launch additional VLC instances or open video files directly; each video will open and play in its own separate window.

---

### Method 2: Open Files Directly Inside Each Running Instance

1. Launch a second instance of VLC.
2. In the first VLC window, click **Media** > **Open File...** (or press `Ctrl + O`) and select the first video.
3. In the second VLC window, click **Media** > **Open File...** (or press `Ctrl + O`) and select the second video.
4. Alternatively, drag and drop the first video file directly into the first VLC window, and the second video file into the second VLC window.

---

### Method 3: Launch Instances via Command Line with Single-Instance Disabled

1. Open the **Terminal** (`Ctrl + Alt + T`).
2. Run each video in a separate instance using the `--no-one-instance` flag:
   ```bash
   vlc --no-one-instance "/path/to/first_video.mp4" &
   vlc --no-one-instance "/path/to/second_video.mp4" &
   ```
