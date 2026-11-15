## Instructions to Export Document Image and Set Desktop Background
1. **Locate the Target Email:**
* Open **Thunderbird** and navigate to the **Notes** folder in the account sidebar.
* Sort the messages by **Date** to identify the most recent email.
* Click on the email to view its contents and verify it contains a `.doc` or `.docx` attachment.
2. **Save the Attachment:**
* Right-click the document attachment at the bottom of the email pane and select **Save As**.
* Save the file to a known location, such as `/home/user/Downloads/document.doc`.
3. **Extract the Image from the Document:**
* Open the saved document using **LibreOffice Writer**.
* Locate the **first image** within the document body.
* Right-click the image and select **Save...** or **Compress...** (depending on the version) to export the raw image file.
* Alternatively, right-click the image, select **Save as Image**, and save it as `background.png` in your **Pictures** folder.
* If a **PNG Options** dialog appears after saving, simply click **OK** to accept the default export settings.
4. **Set the Image as Desktop Background via GUI:**
* Open the **Settings** application from the Ubuntu app menu.
* Navigate to the **Appearance** or **Background** tab.
* Click **Add Picture** or the **+** icon and select the `background.png` file you just saved.
* Select the newly added image to apply it as your wallpaper.
5. **Set the Image as Desktop Background via Terminal (Alternative):**
* Open a terminal and execute the following command, replacing the path with your actual image location:
```bash
gsettings set org.gnome.desktop.background picture-uri 'file:///home/user/Pictures/background.png'
```