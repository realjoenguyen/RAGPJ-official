### Method 1: Using Terminal (FFmpeg) and LibreOffice Impress (Recommended)

#### Step 1: Extract Audio to `planet.wav`
1. Open the Terminal application (or press `Ctrl` + `Alt` + `T`).
2. Run the following command to extract the audio stream from the video to `planet.wav` on your Desktop:
   ```bash
   ffmpeg -i ~/Desktop/planet.mp4 -vn ~/Desktop/planet.wav
   ```
   *(Note: If `ffmpeg` is not installed, install it with `sudo apt update && sudo apt install -y ffmpeg` or use VLC in Method 2).*

#### Step 2: Set the Audio as Background Music in LibreOffice Impress
1. Switch to the **LibreOffice Impress** window.
2. In the left **Slides** panel, ensure **Slide 1** is selected.
3. On the top menu bar, click **Slide** > **Slide Transition** (or click the **Slide Transition** icon on the far right sidebar).
4. In the **Slide Transition** sidebar that appears on the right:
   - Under the **Modify Transition** section, click the **Sound** drop-down list (currently displaying `[No Sound]`).
   - Scroll down and click **Other sound...**.
   - In the file selection dialog, navigate to your **Desktop**, select `planet.wav`, and click **Open**.
   - Check the **Loop until next sound** checkbox to ensure continuous background playback across the slideshow.
   - **Important:** Do *not* click "Apply Transition to All Slides", as that would restart the music on every slide instead of playing continuously in the background.
5. Save the presentation by clicking **File** > **Save** or pressing `Ctrl` + `S`.

---

### Method 2: Using the VLC Media Player GUI and LibreOffice Impress

#### Step 1: Extract Audio via VLC Media Player
1. Click on the **VLC media player** window (`planet.mp4`).
2. On the VLC menu bar, click **Media** > **Convert / Save...** (or press `Ctrl` + `R`).
3. In the **File** tab, click **+ Add...**, navigate to `/home/user/Desktop/`, select `planet.mp4`, and click **Open**.
4. Click the **Convert / Save** button at the bottom of the dialog.
5. In the Convert dialog:
   - In the **Profile** drop-down menu, select **Audio - CD** (WAV format).
   - Beside **Destination file**, click **Browse**.
   - Navigate to `/home/user/Desktop/`, enter `planet.wav` in the file name field, and click **Save**.
6. Click **Start** to extract the audio to `planet.wav`.

#### Step 2: Set as Background Music in LibreOffice Impress
1. Click on the **LibreOffice Impress** window.
2. Ensure **Slide 1** is selected in the **Slides** pane on the left.
3. Go to the top menu and select **Slide** > **Slide Transition**.
4. In the **Slide Transition** sidebar panel on the right:
   - Click the **Sound** drop-down menu under **Modify Transition**.
   - Select **Other sound...**.
   - Browse to `/home/user/Desktop/`, choose `planet.wav`, and click **Open**.
   - Check **Loop until next sound** (leave "Apply Transition to All Slides" unselected so the soundtrack plays across the presentation).
5. Press `Ctrl` + `S` (or click **File** > **Save**) to save your slideshow.
