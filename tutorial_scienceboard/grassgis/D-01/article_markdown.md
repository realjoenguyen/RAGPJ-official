### Method 1: Using the Built-in Console (Fastest & Most Direct)

1. In the bottom-right pane of the GRASS GIS interface, click on the **Console** tab (located next to the *Tools* tab).
2. In the command prompt line at the bottom of the Console tab, type:
   ```bash
   v.db.addcolumn map=boundary_region columns="COLOR varchar"
   ```
3. Press **Enter** to execute the command.

---

### Method 2: Using the Vector / Database GUI Tool (`v.db.addcolumn`)

1. In the GRASS GIS menu bar at the top, navigate to:
   - **Database** → **Vector database connections** → **Add columns**  
   *(Alternatively, in the **Tools** search box on the right pane, type `v.db.addcolumn` and press **Enter**).*
2. In the **v.db.addcolumn** dialog window:
   - Under **Name of vector map**, select or ensure `boundary_region` (or `boundary_region@PERMANENT`) is chosen.
   - In the **Name and type of the new column(s)** field (`columns`), enter:
     ```text
     COLOR varchar
     ```
3. Click the **Run** button at the bottom right of the dialog.
4. Close the tool dialog once execution completes.

---

### Method 3: Using the Attribute Table Manager

1. Right-click on the `boundary_region@PERMANENT` layer in the **Layers** panel (bottom-left) and select **Show attribute data** (or click the **Attribute Table Manager** icon in the toolbar).
2. In the Attribute Table Manager window that opens, switch to the **Manage tables** tab.
3. Locate the **Add column** section:
   - Set the column name to `COLOR`.
   - Set the data type to `varchar` (or `character`).
4. Click the **Add** button to apply the changes.
