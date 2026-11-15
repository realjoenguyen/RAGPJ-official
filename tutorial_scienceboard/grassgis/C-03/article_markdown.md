### Method 1: Using the Built-in Console (Most Effective)

1. At the bottom-right corner of the GRASS GIS window, click on the **Console** tab (located next to the **Tools** tab).
2. In the command prompt line at the bottom of the Console tab, type the following command:
   ```bash
   v.db.select map=firestations
   ```
3. Press **Enter** to execute the command.
4. Review the tabular output printed in the console. Locate the record containing `Corso Regina Margherita` in its address column, and note the corresponding fire station name in the name column.

---

### Method 2: Using the Attribute Table Manager (GUI)

1. In the **Data** tree panel on the left side, locate the active mapset `PERMANENT (current)`.
2. Right-click on the vector layer named **`firestations`**.
3. From the context menu, select **Show attribute data** to open the **Attribute Table Manager**.
4. In the table that appears, scroll through the rows or look across the address/location column (e.g., `indirizzo` or `address`) to find the entry for `Corso Regina Margherita`.
5. Identify and note the name of the fire station in that row (e.g., from the `nome`, `name`, or `denominazione` column).

---

### Method 3: Using the `v.db.select` Tool Dialog

1. In the **Tools** panel on the right side of the window, click on the search bar labeled **S...** / **Search...**.
2. Type `v.db.select` into the search bar and press **Enter** (or navigate the tree via **Vector** → **Database connection** → **v.db.select**).
3. In the **v.db.select** dialog window:
   - On the **Required** (or **Main**) tab, click the dropdown or browse button for **Name of vector map** and select **`firestations`**.
4. Click the **Run** button at the bottom of the dialog.
5. Switch to the **Command output** tab within the dialog or view the console output to find the row where the street/address specifies `Corso Regina Margherita`, and read the fire station name.
