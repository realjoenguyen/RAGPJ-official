### Method 1: Using the Console (Recommended)

1. Click on the **Console** tab located at the bottom-right of the GRASS GIS interface (next to the *Tools*, *History*, and *Render* tabs).
2. In the command prompt line at the bottom of the console, enter the following command:
   ```bash
   v.db.dropcolumn map=boundary_region columns=ISTAT
   ```
3. Press **Enter** to run the command and drop the column.

---

### Method 2: Using the Tools Panel (`v.db.dropcolumn` Dialog)

1. On the right-hand **Tools** panel, click into the search box (labeled `S...`).
2. Type `v.db.dropcolumn` and press **Enter** (or double-click the `v.db.dropcolumn` entry that appears).
3. In the **v.db.dropcolumn** dialog window:
   - Under the **Required** tab, ensure **Name of vector map** (`map`) is set to `boundary_region` or `boundary_region@PERMANENT`.
   - In the **Name of attribute column(s) to drop** (`columns`) field, type or select `ISTAT`.
4. Click the **Run** button at the bottom of the dialog.

---

### Method 3: Using the Attribute Table Manager GUI

1. In the **Layers** pane on the bottom-left, right-click the layer `boundary_region@PERMANENT` and select **Show attribute data** (alternatively, click the **Show attribute data for selected vector map** table icon in the Layers toolbar).
2. In the **Attribute Table Manager** window that opens, switch to the **Manage tables** tab.
3. Locate the column operations section, select or highlight `ISTAT` in the column list, and click **Drop selected column** (or **Drop column**).
4. Confirm the deletion if prompted.
