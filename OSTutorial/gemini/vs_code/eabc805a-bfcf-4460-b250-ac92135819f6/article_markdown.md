### Method 1: Install via the Extensions View (Recommended)

1. Open the Extensions view by doing one of the following:
   - Click the **Extensions** icon on the Activity Bar on the far left (the icon depicting four squares with one square detached).
   - Press the keyboard shortcut **`Ctrl + Shift + X`**.
   - Select **View** > **Extensions** from the top menu bar.
2. In the search box at the top of the Extensions sidebar, type `Python`.
3. Locate the official **Python** extension published by **Microsoft** (Extension ID: `ms-python.python`).
4. Click the blue **Install** button located on the Python extension card.
5. Wait for the installation to finish; the **Install** button will change to a gear icon (Manage), confirming installation.

---

### Method 2: Install via the Command Palette

1. Press **`Ctrl + Shift + P`** (or **`F1`**, or select **View** > **Command Palette...**) to open the Command Palette.
2. Enter the following command in the input prompt:
   ```text
   Extensions: Install Specific Version of Extension...
   ```
   *Alternatively*, type:
   ```text
   ext install ms-python.python
   ```
3. Press **Enter** to initiate and complete the installation.

---

### Method 3: Install via the Integrated Terminal

1. Open the integrated terminal in VS Code by selecting **Terminal** > **New Terminal** from the top menu bar (or by pressing **`Ctrl + Shift + \``** / **`Ctrl + \``**).
2. Run the following command in the terminal prompt:
   ```bash
   code --install-extension ms-python.python
   ```
3. Press **Enter** and wait for the message confirming the extension has been successfully installed.
