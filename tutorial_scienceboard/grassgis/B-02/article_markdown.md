### Method 1: Renaming the Layer in the Layers Panel (wxGUI Layer Tree)

1. Locate the **Layers** panel in the lower-left section of the GRASS GIS interface.
2. In the layer list, locate the currently displayed layer: `countries@PERMANENT`.
3. Right-click on `countries@PERMANENT` to open the context menu.
4. Select **Rename layer** (or **Rename**).
5. The layer name will become an editable text field. Type:
   ```text
   country_boundaries
   ```
6. Press **Enter** on your keyboard to apply the new name.

---

### Method 2: Renaming the Vector Map via the Data Catalog

1. In the **Data** panel (upper-left tree view), expand `natural_earth_dataset` and locate the active mapset `PERMANENT (current)`.
2. Under `PERMANENT (current)`, right-click on the vector map named `countries`.
3. Select **Rename map** (or **Rename**) from the context menu.
4. In the dialog that appears, enter:
   ```text
   country_boundaries
   ```
5. Click **OK** to confirm the change.

---

### Method 3: Renaming via the Command Console (`g.rename`)

1. Click on the **Console** tab located at the bottom-right panel (next to **Tools** and **History**).
2. In the command prompt line at the bottom, enter the following command:
   ```bash
   g.rename vector=countries,country_boundaries
   ```
3. Press **Enter** to execute.
