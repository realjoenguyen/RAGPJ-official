### Method 1: Using the VLC Graphical Interface (Recommended)

1. In the currently open VLC Media Player window, click on **Media** in the top menu bar and select **Convert / Save...** (or press `Ctrl + R`).
2. In the **Open Media** window under the **File** tab, click the **Add...** button.
3. In the file selection browser:
   - Click on **Desktop** in the left sidebar (or navigate to `/home/user/Desktop/`).
   - Select the file `Baby Justin Bieber.mp4`.
   - Click **Open**.
4. At the bottom of the **Open Media** window, click the **Convert / Save** button.
5. In the **Convert** dialog box:
   - Under the **Settings** section, click the **Profile** drop-down menu and select **Audio - MP3**.
   - Under the **Destination** section, click the **Browse** button.
6. In the file chooser dialog:
   - Select the **Desktop** directory.
   - Set the file name to `Baby Justin Bieber.mp3` in the name field.
   - Click **Save**.
7. Click the **Start** button in the Convert dialog.
8. Monitor the timeline/progress bar at the bottom of the VLC window as the media is transcoded; wait until it finishes reaching the end and returns to an idle state. The converted file `Baby Justin Bieber.mp3` will appear on the Desktop.

---

### Method 2: Using the Command Line (Terminal)

1. Open the Terminal by pressing `Ctrl + Alt + T`.
2. Convert the MP4 file to MP3 directly using `ffmpeg`:
   ```bash
   ffmpeg -i "$HOME/Desktop/Baby Justin Bieber.mp4" -vn -acodec libmp3lame -q:a 2 "$HOME/Desktop/Baby Justin Bieber.mp3"
   ```
   *(Alternatively, use the VLC command-line tool)*:
   ```bash
   cvlc -I dummy "$HOME/Desktop/Baby Justin Bieber.mp4" --sout '#transcode{acodec=mp3,ab=128,channels=2,samplerate=44100}:std{access=file,mux=raw,dst="'"$HOME"'/Desktop/Baby Justin Bieber.mp3"}' vlc://quit
   ```
3. Press `Enter` and wait for the command to finish executing. The converted `Baby Justin Bieber.mp3` will be placed on the Desktop.
