### Instructions for Identifying and Renaming Mountain Images
1. **Open the Pictures Directory**
* Open the **Files** application (Nautilus) from the Ubuntu dock or application menu.
* Navigate to the `Pictures` folder located in your Home directory.
2. **Identify the Mountains**
* Double-click `picture1.jpg` to open it in the default **Image Viewer**.
* Use a visual search tool (such as Google Lens) or compare the unique ridges, peaks, and surroundings against online geographical databases to determine the specific name of the mountain.
* Repeat this identification process for `picture2.jpg` and `picture3.jpg`.
3. **Rename the Files via GUI**
* Right-click on `picture1.jpg` and select **Rename...** (or select the file and press `F2`).
* Type the identified name of the mountain (e.g., `Mount_Everest.jpg`) and press **Enter**.
* Perform the same renaming action for `picture2.jpg` and `picture3.jpg` using their respective identified names.
4. **Alternative: Rename via Terminal**
* Press `Ctrl+Alt+T` to open a terminal.
* Navigate to the directory: `cd ~/Pictures`
* Use the `mv` command to rename each file, replacing `[Mountain_Name]` with the actual name you discovered:
* `mv picture1.jpg "[Mountain_Name1].jpg"`
* `mv picture2.jpg "[Mountain_Name2].jpg"`
* `mv picture3.jpg "[Mountain_Name3].jpg"`
5. **Verify Changes**
* Ensure all three files are now named after their corresponding mountains and that the file extensions remain `.jpg`.