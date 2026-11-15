### Method 1: Using Terminal (Recommended)

1. Open the Terminal by pressing **Ctrl + Alt + T** on your keyboard.
2. Run the following command to enable automatic screen locking:
   ```bash
   gsettings set org.gnome.desktop.screensaver lock-enabled true
   ```
3. *(Optional)* To verify that automatic screen lock is enabled, run:
   ```bash
   gsettings get org.gnome.desktop.screensaver lock-enabled
   ```
   The terminal should return `true`.

---

### Method 2: Using the Settings GUI

1. Open the system menu by clicking the system status icons (network, volume, power) in the top-right corner of the top bar, then click **Settings** (gear icon). Alternatively, click **Activities** in the top-left corner, type `Settings`, and press **Enter**.
2. In the left navigation pane of the Settings window, click **Privacy**.
3. In the right pane under Privacy, click **Screen Lock** (or **Screen**).
4. Toggle the **Automatic Screen Lock** switch to **ON**.
5. *(Optional)* Set your preferred delay under **Automatic Screen Lock Delay**, and adjust **Blank Screen Delay** under **Power** settings if desired.
