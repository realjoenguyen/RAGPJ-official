## Instructions for Creating an Animated GIF
### Part 1: Extract the Clip with VLC
1. In the open **VLC media player**, go to **Media** > **Open File** and select `~/Desktop/src.mp4`.
2. Go to **View** and ensure **Advanced Controls** is checked.
3. Seek the video to the **00:03** mark.
4. Press the red **Record** button in the advanced controls.
5. Let the video play for **5 seconds** (until the 00:08 mark).
6. Press the **Record** button again to stop.
7. The recorded clip is saved automatically in your `~/Videos` folder (usually named `vlc-record...mp4`).
---
### Part 2: Import and Convert in GIMP
1. In the open **GIMP** window, go to **File** > **Open**.
2. Navigate to your `~/Videos` folder and select the newly recorded `.mp4` file.
3. In the "Import Video" dialog, ensure **Frames as Layers** is selected. Click **Import**.
4. (Optional) Go to **Image** > **Scale Image** to reduce the dimensions if the file size is too large for a GIF.
5. Go to **Filters** > **Animation** > **Optimize (for GIF)** to reduce file size.
---
### Part 3: Export as GIF
1. Go to **File** > **Export As...**.
2. Name the file `src_clip.gif` and set the destination to `~/Desktop/`.
3. In the export settings window, check the box **As animation**.
4. Ensure **Loop forever** is checked.
5. Set the "Delay between frames" if desired (default is usually 100ms).
6. Click **Export**.