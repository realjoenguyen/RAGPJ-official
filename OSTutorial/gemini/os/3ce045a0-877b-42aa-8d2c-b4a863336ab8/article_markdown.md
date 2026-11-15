### Method 1: Enable "Large Text" via Settings (Recommended)

1. Click on the system menu area at the top-right corner of the screen (showing network, volume, and power icons).
2. Click on **Settings**.
3. In the left-hand navigation pane of the Settings window, scroll down and click **Accessibility**.
4. Locate the **Seeing** section.
5. Find the **Large Text** option and click its toggle switch to turn it **ON**. The interface text will immediately enlarge by 1.2 times.

---

### Method 2: Adjust Text Scaling Factor via Terminal

1. Press `Ctrl + Alt + T` to open a **Terminal** window.
2. To enable large text (equivalent to the system Large Text toggle at 1.25× scale), enter the following command and press `Enter`:
   ```bash
   gsettings set org.gnome.desktop.interface text-scaling-factor 1.25
   ```
   *(Note: You can replace `1.25` with a higher number, such as `1.35` or `1.5`, if you require even larger text. To reset back to default at a later time, set it to `1.0`).*

---

### Method 3: Enable the Accessibility Menu in the Top Bar

1. Open **Settings** and navigate to **Accessibility**.
2. Under the **Accessibility** settings, toggle on **Always Show Accessibility Menu**.
3. An accessibility icon (a silhouette of a person) will appear on the top panel.
4. Click the accessibility icon in the top panel at any time and toggle **Large Text** on or off directly.
