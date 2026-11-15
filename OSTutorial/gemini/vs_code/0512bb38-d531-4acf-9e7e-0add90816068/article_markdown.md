### Method 1: Using the Command Palette (Most Effective)

1. In Visual Studio Code, press `Ctrl + Shift + P` (or click **View** > **Command Palette...** in the top menu bar) to open the Command Palette.
2. Type `Extensions: Install from VSIX...` into the search field and press `Enter` (or click on **Extensions: Install from VSIX...** from the dropdown).
3. In the file picker dialog that appears:
   - Navigate to `/home/user/` (Home directory).
   - Select `test.vsix`.
   - Click the **Install** button in the bottom-right corner.
4. Wait for the installation notification in the bottom-right corner confirming that the extension was successfully installed.

---

### Method 2: Using the Extensions View Menu

1. Click on the **Extensions** icon in the Activity Bar on the far left side of the window (or press `Ctrl + Shift + X`).
2. Near the top of the **EXTENSIONS** panel, click the **Views and More Actions...** button (the three horizontal dots `...`).
3. From the menu, select **Install from VSIX...**.
4. In the file browser dialog:
   - Browse to `/home/user/`.
   - Select `test.vsix`.
   - Click **Install**.
5. Wait for the installation to finish.

---

### Method 3: Using the Integrated Terminal

1. Open the integrated terminal in VS Code by pressing `Ctrl + ` ` ` (backtick) or by selecting **Terminal** > **New Terminal** from the top menu bar.
2. In the terminal window, run the following command:
   ```bash
   code --install-extension /home/user/test.vsix
   ```
3. Press `Enter` and wait for the terminal to output confirmation that the extension was installed successfully.
