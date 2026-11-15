### Method 1: Using VLC Media Player (Graphical Interface)

1. **Set the Rotation Effect:**
   - In the running VLC Media Player window, click **Tools** on the top menu bar and select **Effects and Filters** (or press `Ctrl + E`).
   - In the **Adjustments and Effects** window, select the **Video Effects** tab.
   - Click the **Geometry** tab.
   - Check the **Transform** checkbox.
   - From the dropdown menu below it, select **Rotate by 180 degrees** (or the rotation that turns the video right side up).
   - Click **Save** (if enabled), then click **Close**.

2. **Configure Conversion and Output Profile:**
   - In VLC, click **Media** on the top menu bar and select **Convert / Save...** (or press `Ctrl + R`).
   - In the **File** tab under the *Open Media* window, click the **Add...** button.
   - Browse to the Desktop (`/home/user/Desktop`), select `flipped_1984_Apple_Macintosh_Commercial.mp4`, and click **Open**.
   - Click the **Convert / Save** button at the bottom right.

3. **Enable the Video Transformation Filter in the Profile:**
   - In the **Convert** dialog, under *Settings*, ensure the **Profile** is set to **Video - H.264 + MP3 (MP4)**.
   - Click the **wrench icon** (Edit selected profile) next to the Profile dropdown.
   - Navigate to the **Video codec** tab, then select the **Filters** sub-tab.
   - Scroll down through the filter list and check the box for **Video transformation filter**.
   - Select the **Audio codec** tab and check **Keep original audio track** (or ensure the **Audio** checkbox is enabled).
   - Click **Save** to return to the Convert dialog.

4. **Select Destination and Start Export:**
   - In the **Destination** section, click the **Browse** button.
   - Navigate to the **Desktop** (`/home/user/Desktop`).
   - Set the file name to `1984_Apple_Macintosh_Commercial.mp4`.
   - Click **Save**.
   - Click **Start** in the Convert window.
   - Allow VLC to finish processing; the progress slider along the bottom of VLC will move from start to end. The new file `1984_Apple_Macintosh_Commercial.mp4` will appear on the Desktop.

---

### Method 2: Using FFmpeg via Terminal

1. Open the Terminal by pressing `Ctrl + Alt + T` or searching for **Terminal** in Activities.
2. If FFmpeg is not already installed, install it:
   ```bash
   sudo apt update && sudo apt install -y ffmpeg
   ```
3. Run the following command to rotate the video 180 degrees and export it directly to the Desktop:
   ```bash
   ffmpeg -i /home/user/Desktop/flipped_1984_Apple_Macintosh_Commercial.mp4 -vf "hflip,vflip" -c:a copy /home/user/Desktop/1984_Apple_Macintosh_Commercial.mp4
   ```
4. Wait for FFmpeg to finish encoding. The properly oriented video `1984_Apple_Macintosh_Commercial.mp4` will be saved on your Desktop.
