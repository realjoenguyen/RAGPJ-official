### Method 1: Using LibreOffice Extension Manager and Web Browser (Recommended)

1. **Open the Extension Manager in LibreOffice:**
   * In the open LibreOffice Writer window, click on **Tools** in the top menu bar.
   * Select **Extension Manager...** (or press `Ctrl + Alt + E`).

2. **Download the LanguageTool Extension:**
   * In the **Extension Manager** dialog, click the **Get more extensions online...** link at the bottom (this will launch Google Chrome to `https://extensions.libreoffice.org`).
     * *Alternatively:* Open Google Chrome from the Ubuntu dock on the left, navigate to `https://extensions.libreoffice.org`, and search for **LanguageTool**.
   * On the LanguageTool extension page, click the download button/link to download the latest `.oxt` file (e.g., `LanguageTool-*.oxt`) into your **Downloads** folder.

3. **Install the Extension:**
   * Return to the **Extension Manager** window in LibreOffice.
   * Click the **Add...** button on the right side.
   * In the file picker dialog, navigate to the **Downloads** folder, select the downloaded `.oxt` file, and click **Open**.
   * If prompted with an Extension Installation option, choose **Only for me** (or **For all users** if desired).
   * If the Extension Software License Agreement window appears, scroll to the bottom of the license text and click **Accept**.
   * Verify that **LanguageTool** is now listed in the Extension Manager list.
   * Click **Close**.

4. **Restart LibreOffice:**
   * Close LibreOffice Writer and reopen it so that the LanguageTool extension is fully initialized.

---

### Method 2: Via Terminal and `unopkg`

1. **Open the Terminal:**
   * Press `Ctrl + Alt + T` or open the terminal from the application menu.

2. **Ensure Java Runtime Environment is installed (required by LanguageTool extension):**
   ```bash
   sudo apt update && sudo apt install -y default-jre libreoffice-java-common
   ```

3. **Download the LanguageTool `.oxt` file:**
   ```bash
   cd ~/Downloads
   wget -O LanguageTool.oxt "https://languagetool.org/download/LanguageTool-stable.oxt"
   ```
   *(If the redirect or link changes, download the `.oxt` file directly via browser from `https://extensions.libreoffice.org` to `~/Downloads`)*.

4. **Install the extension using LibreOffice package manager (`unopkg`):**
   ```bash
   unopkg add ~/Downloads/LanguageTool.oxt
   ```

5. **Verify in LibreOffice:**
   * In LibreOffice Writer, navigate to **Tools > Extension Manager...** to confirm **LanguageTool** is active.
   * Restart LibreOffice Writer for changes to take effect.
