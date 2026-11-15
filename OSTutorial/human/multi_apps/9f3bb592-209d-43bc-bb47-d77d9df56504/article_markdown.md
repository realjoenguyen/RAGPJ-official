### Method 1: Using FFmpeg via Terminal (Most Effective)
1. Open the **Terminal** application by pressing `Ctrl + Alt + T`.
2. Install the FFmpeg media framework by running the following command: `sudo apt update && sudo apt install ffmpeg -y`
3. Navigate to the directory where your video is saved. For example, if it is in the Downloads folder, run: `cd ~/Downloads` (adjust the path as needed to match the video's actual location).
4. Extract the embedded subtitles into a new file named `subtitles.srt` in the same directory by running:
`ffmpeg -i video.mp4 -map 0:s:0 subtitles.srt`
5. Create a new version of the video with the subtitles completely removed by running:
`ffmpeg -i video.mp4 -c copy -sn temp_video.mp4`
6. Overwrite the original video file with the new subtitle-free version by running:
`mv temp_video.mp4 video.mp4`
### Method 2: Using CCExtractor and FFmpeg via Terminal
1. Open the **Terminal** application by pressing `Ctrl + Alt + T`.
2. Install the necessary extraction and processing tools by running: `sudo apt update && sudo apt install ccextractor ffmpeg -y`
3. Navigate to the directory containing `video.mp4` (e.g., `cd ~/Downloads`).
4. Extract the closed captions or subtitles to the required file by running:
`ccextractor video.mp4 -o subtitles.srt`
5. Strip the subtitle track from the original video container by running:
`ffmpeg -i video.mp4 -c copy -sn temp_video.mp4`
6. Replace the original file with the processed, subtitle-free file by running:
`mv temp_video.mp4 video.mp4`