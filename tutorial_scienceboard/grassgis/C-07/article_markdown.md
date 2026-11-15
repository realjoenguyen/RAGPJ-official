### Method 1: Using the Integrated GRASS GIS Console (Most Effective)

1. In the bottom-right panel of the GRASS GIS interface, switch to the **Console** tab (located next to **Render**, **Tools**, and **History**).
2. Click in the command line prompt at the bottom of the Console tab.
3. Check the column structure and query the feature code for "Capanna Margherita" by entering:
   ```bash
   v.db.select -v map=geonames where="name LIKE '%Capanna Margherita%'"
   ```
   *(Note: If the exact column name varies, run `v.info -c map=geonames` first to view column names, or use `v.db.select -v map=geonames where="name LIKE '%Margherita%'"`)*.
4. Press **Enter** to execute the command.
5. Inspect the output printed in the console window. Locate the feature code attribute (typically under `fcode` or `feature_code`) and note the code value in UPPER CASE.

---

### Method 2: Using the Data Catalog and Attribute Table Manager

1. In the **Data** tree panel on the left under `/home/user/grassdata/grassdata_piemonte_utm32n_wgs84_grass7/PERMANENT (current)`, scroll down past `firestations` to locate the `geonames` vector map.
2. Right-click on `geonames` and select **Show attribute data** (or click the table icon on the toolbar to open the **Attribute Table Manager**).
3. In the **Attribute Table Manager** window:
   - Go to the query/filter section at the bottom.
   - Enter the SQL condition:
     ```sql
     name LIKE '%Capanna Margherita%'
     ```
   - Click **Apply** (or **Execute**) to filter the records.
4. Locate the record for **Capanna Margherita** in the table view and look at the column containing the feature code (e.g., `fcode` or `feature_code`).
5. Note the resulting feature code value in UPPER CASE.

---

### Method 3: Using the `v.db.select` Graphical Tool Dialog

1. In the **Tools** panel on the right, click inside the search box (labeled with a magnifying glass / `S...`), type `v.db.select`, and press **Enter** (or double-click `v.db.select` in the tree).
2. In the `v.db.select` dialog window:
   - On the **Required** tab, set **Name of vector map** to `geonames`.
   - Switch to the **Selection** tab, and in the **WHERE conditions of SQL statement without 'where' keyword** field, type:
     ```sql
     name LIKE '%Capanna Margherita%'
     ```
   - Switch to the **Print** tab (or **Optional/Flags** tab) and check the flag for **Vertical output (instead of horizontal)** (`-v`).
   - Click **Run**.
3. View the module output in the console/log display to retrieve the feature code value in UPPER CASE.
