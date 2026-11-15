### Method 1: Via the System Menu (Quickest)

1. Click on the system status area in the top-right corner of the screen (where the network, volume, and power icons are located) to open the system menu.
2. Locate the volume slider with the speaker icon near the top of the menu.
3. Click and drag the slider knob completely to the far-right end (100%).

---

### Method 2: Via Sound Settings (Includes Over-Amplification Boost)

1. Click the system menu in the top-right corner and select **Settings**.
2. In the left navigation sidebar of the Settings window, select **Sound**.
3. In the **Output** section, drag the **Volume** / **Output Volume** slider all the way to the right.
4. If you need additional loudness beyond standard 100% volume:
   - Scroll down to or locate the **Over-Amplification** toggle switch.
   - Click the toggle switch to set **Over-Amplification** to **ON**.
   - Drag the volume slider further to the right into the extended orange/red section to reach the maximum amplified level (up to 150%).

---

### Method 3: Via Terminal Command

1. Press `Ctrl` + `Alt` + `T` to open a Terminal window.
2. Enter the following command and press `Enter` to set the master volume to 100%:
   ```bash
   pactl set-sink-volume @DEFAULT_SINK@ 100%
   ```
3. *(Optional)* To reach the maximum over-amplified volume (150%), enter:
   ```bash
   pactl set-sink-volume @DEFAULT_SINK@ 150%
   ```
   and press `Enter`.
