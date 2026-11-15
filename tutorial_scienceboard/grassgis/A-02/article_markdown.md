### Method 1: Using the Context Menus (Recommended)

1. **Delete the current layer:**
   - In the **Layers** panel on the bottom-left, right-click on **`natural_earth@PERMANENT`**.
   - Select **Remove** from the context menu (or click the layer and press the <kbd>Delete</kbd> key on your keyboard).
   - If a confirmation dialog appears asking to confirm layer removal, click **Yes**.

2. **Load `countries@PERMANENT`:**
   - In the **Data** panel on the top-left, locate **`countries`** under `/home/user/grassdata` &rarr; `natural_earth_dataset` &rarr; `PERMANENT (current)`.
   - Right-click on **`countries`** and select **Display layer** (or double-click on **`countries`**).

---

### Method 2: Using the Layer Toolbar and Vector Dialog

1. **Delete the current layer:**
   - In the **Layers** panel (bottom-left), click to select **`natural_earth@PERMANENT`**.
   - Press <kbd>Delete</kbd> on your keyboard (or right-click and choose **Remove**).

2. **Load `countries@PERMANENT`:**
   - In the toolbar at the top of the **Layers** panel, click the **Add vector map layer** button (the vector node/line icon, or press <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>V</kbd>).
   - In the dialog window that appears, set the vector map name to **`countries`** (or **`countries@PERMANENT`**) from the dropdown menu.
   - Click **OK**.

---

### Method 3: Using the Command Console

1. **Delete the current layer:**
   - In the **Layers** panel, right-click **`natural_earth@PERMANENT`** and select **Remove**.

2. **Load `countries@PERMANENT`:**
   - Click the **Console** tab at the bottom-right corner of the window.
   - In the console input prompt at the bottom, type:
     ```bash
     d.vect map=countries@PERMANENT
     ```
   - Press <kbd>Enter</kbd>.
