### Method 1: Via wxGUI Layer Manager / Module Dialog (Recommended)

1. In the **Layers** pane (bottom-left panel), click the **Add vector map layer** button on its toolbar (the 3rd icon from the left, depicting a vector line with nodes).
2. In the **d.vect** properties dialog window that appears:
   - In the **Selection** (or **Required**) tab, set **Name of vector map** to `hospitals` (or select `hospitals@PERMANENT` from the dropdown list).
   - Click the **Symbols** tab.
   - Change the **Symbol size** (or **size**) value to `10`.
3. Click **OK** (or **Run**).
4. The `hospitals` vector layer will be added to the layer list and rendered on the Map Display with marker size 10.

---

### Method 2: Via Data Catalog and Layer Properties

1. In the **Data** pane (top-left panel), scroll down the tree list under `PERMANENT (current mapset)` to find `hospitals`.
2. Right-click on `hospitals` and select **Display layer** (or drag and drop `hospitals` into the **Layers** pane below).
3. In the **Layers** pane, right-click the newly added `hospitals` layer and select **Properties** (or double-click the layer name).
4. In the dialog window, go to the **Symbols** tab.
5. Change **Symbol size** from `5` to `10`.
6. Click **OK** (or **Apply**).

---

### Method 3: Via GRASS GIS Console

1. In the bottom-right tab bar, switch from the current tab to the **Console** tab.
2. In the command input field at the bottom of the console, enter the following command:
   ```bash
   d.vect map=hospitals size=10
   ```
3. Press **Enter**. The map layer will automatically appear in the active Map Display with a marker size of 10 and be added to the Layers tree.
