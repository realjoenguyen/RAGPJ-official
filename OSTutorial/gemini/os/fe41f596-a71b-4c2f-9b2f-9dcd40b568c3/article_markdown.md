### Method 1: Enable Battery Percentage via Settings (GUI)

1. Open the system menu by clicking the system status area (network/volume icons) in the top-right corner of the screen.
2. Click on **Settings** (represented by a wrench and screwdriver icon). Alternatively, press the **Super** (Windows) key or click **Activities** in the top-left corner, type `Settings` or `Power`, and open **Settings**.
3. In the left sidebar of the Settings window, scroll down and click **Power**.
4. In the main panel, locate the **Show Battery Percentage** option (found under the battery/power saving section).
5. Click the toggle switch next to **Show Battery Percentage** to turn it **ON**.
6. The battery percentage will immediately appear in the top-right corner of the top bar next to the battery icon.

---

### Method 2: Enable Battery Percentage via Terminal (Command Line)

1. Open the Terminal by pressing `Ctrl` + `Alt` + `T`.
2. In the terminal prompt, type or paste the following command:
   ```bash
   gsettings set org.gnome.desktop.interface show-battery-percentage true
   ```
3. Press `Enter`.
4. The battery percentage indicator will immediately display in the top-right corner of the screen.
