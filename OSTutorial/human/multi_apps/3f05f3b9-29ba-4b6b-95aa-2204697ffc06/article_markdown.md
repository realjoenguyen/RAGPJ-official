### Using Kid3 to Fix Meta Data from Filenames
1. **Install Kid3**: Open a terminal and run `sudo apt update && sudo apt install kid3 -y`.
2. **Launch Kid3**: Open the application from your app menu or type `kid3` in the terminal.
3. **Open Music Folder**: In Kid3, go to **File > Open Folder** and select `/home/user/Music`.
4. **Select Files**: Click on the first MP3 in the file list and press `Ctrl + A` to select all files.
5. **Import from Filename**:
* Find the **Tag 2** section (or Tag 1 if preferred).
* Click the **From Filename** button (usually located in the "Tag 2" area).
6. **Configure Format**:
* In the format string box, ensure it matches your filename pattern. For names like "Artist - Title.mp3", use: `%{artist} - %{title}`.
* Click **OK**. You will see the Artist and Title fields populate in the list.
7. **Save Changes**: Click the **Save** icon in the toolbar or press `Ctrl + S`.
---
### Using MusicBrainz Picard to Fix Meta Data
1. **Install Picard**: Open a terminal and run `sudo apt update && sudo apt install picard -y`.
2. **Launch Picard**: Open the application from your app menu.
3. **Add Files**: Click **Add Folder** and select `/home/user/Music`. The files will appear in the "Unmatched Files" pane on the left.
4. **Generate Tags from Filenames**:
* Select all the files in the left pane.
* Right-click and select **Scripts > Generate Tags from Filenames** (if available) or go to **Tools > Tags from Filenames**.
* Enter the matching pattern: `%artist% - %title%`.
* Click **OK**.
5. **Alternative (Lookup)**: If you want to fetch full metadata (Album, Year, Genre) from the internet, select the files and click the **Lookup** button in the toolbar. Drag the matched tracks from the right pane back to your files if necessary.
6. **Save**: Select the files and click **Save** in the top toolbar.