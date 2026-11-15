### Method 1: Using the Ubuntu Settings App (Recommended)

1. **Open Settings**:
   - Click the system menu in the top-right corner of the top panel (the area with network, volume, and power icons) and click **Settings**.
   - *Alternatively*, click the **Show Applications** icon (the grid of nine dots) at the bottom-left of the dock, type `Settings`, and click the **Settings** icon.

2. **Navigate to Power Settings**:
   - In the left sidebar of the Settings window, scroll down and click **Power**.

3. **Disable Screen Dimming**:
   - Locate the **Power Saving** / **Power Saving Options** section in the right pane.
   - Find the toggle for **Dim Screen** (or **Dim screen when inactive**).
   - Click the toggle switch to set it to **Off**.

---

### Method 2: Using the Terminal

1. **Open the Terminal**:
   - Press <kbd>Ctrl</kbd> + <kbd>Alt</kbd> + <kbd>T</kbd>.

2. **Run the GSettings Command**:
   - Type the following command and press <kbd>Enter</kbd>:
     ```bash
     gsettings set org.gnome.settings-daemon.plugins.power idle-dim false
     ```

3. *(Optional)* **Verify the Change in Settings**:
   - To open the Settings app directly to the Power panel, run:
     ```bash
     gnome-control-center power
     ```
   - Confirm that the **Dim Screen** switch is set to the **Off** position.
