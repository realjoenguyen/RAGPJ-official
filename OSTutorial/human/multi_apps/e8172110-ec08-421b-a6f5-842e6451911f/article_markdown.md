### Manual Extraction in GIMP
1. **Select the Background**: In the GIMP window containing `character.png`, select the **Fuzzy Select Tool** (Magic Wand) from the Toolbox or press `U`.
2. **Adjust Threshold**: In the **Tool Options** dockable dialog, ensure the **Antialiasing** is disabled and the **Threshold** is set to a low value (e.g., 10) to maintain sharp pixel edges.
3. **Create Selection**: Click on the background area of the image. If there are multiple disconnected background areas, hold `Shift` and click each area until only the character remains unselected.
4. **Invert Selection**: Go to the top menu and select **Select > Invert** (or press `Ctrl + I`) so that the pixel art character is the active selection.
5. **Copy Character**: Go to **Edit > Copy** (or press `Ctrl + C`).
6. **Create New Image**: Go to **File > Create > From Clipboard** (or press `Ctrl + Shift + V`). This creates a new canvas perfectly sized to the character with a transparent background.
7. **Export the File**:
* Go to **File > Export As...**
* Enter the name `character_gimp.png` in the name field.
* Ensure the save location is `/home/user/Desktop/`.
* Click **Export**, and in the PNG settings dialog, click **Export** again.
---
### Automated Extraction via Python Script
1. **Open Terminal**: Open a new terminal window in Ubuntu.
2. **Navigate to Directory**: Change the directory to the Desktop where the script and image are located:
```bash
cd /home/user/Desktop/
```
3. **Run the Script**: Execute the pre-written Python script using the following command:
```bash
python3 test.py
```
4. **Select Extraction Mode**: When prompted in the terminal:
* Type `1` and press `Enter` to select **Automatic Extraction**.
* The script will process `character.png` using various thresholds to match the manual GIMP process.
5. **Verify Output**: Once the script finishes, confirm that `character_code.png` has been generated in the `/home/user/Desktop/` directory.