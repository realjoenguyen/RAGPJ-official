### Method 1: Using Settings (Recommended)

1. Click **Activities** in the top-left corner of the screen (or press the **Super** / Windows key).
2. Type `Bluetooth` in the search bar.
3. Click on the **Bluetooth** icon from the search results to open the Settings panel.
4. At the top of the Bluetooth settings panel, click the toggle switch to set it to the **ON** position.

---

### Method 2: Using the System Menu (Top Bar)

1. Click on the system menu status area located in the top-right corner of the screen (the cluster containing network, volume, and battery/power icons).
2. Click on the **Bluetooth** item in the drop-down menu.
3. Select **Turn On**.

---

### Method 3: Using the Terminal

1. Press `Ctrl` + `Alt` + `T` to open a terminal window.
2. Unblock the Bluetooth adapter by running:
   ```bash
   sudo rfkill unblock bluetooth
   ```
3. Power on the adapter using `bluetoothctl`:
   ```bash
   bluetoothctl power on
   ```
