### Method 1: Using the GRASS GIS GUI (Attribute Table Manager)

1. In the **Data** panel on the left, expand **PERMANENT (current)** and scroll down through the available vector maps to locate the schools/POI layer (e.g., `schools`, `scuole`, `points_of_interest`, or similar POI layer).
2. Right-click the identified school/point layer and select **Show attribute data** (or click the **Database** menu in the top menu bar > **Manage databases** > **Show attribute table**).
3. In the Attribute Table window, select the **Filter** (or SQL query) tab.
4. Enter the query to find the school:
   ```sql
   name LIKE '%Rosa%'
   ```
   *(or `name LIKE '%Scuola superiore N.Rosa%'`)*
5. Click **Apply** to filter the records.
6. Check the filtered row for the post code field (e.g., `postcode`, `addr_postcode`, `addr:postcode`, or `cap`) to obtain the code (e.g., `10053` or `10059`).
   *Note:* If the schools layer does not directly include postal codes, display both the school layer and the municipal boundary layer (`confini_comunali`) on the **Map Display**, use the **Query raster/vector map(s)** tool (pointer icon with info mark) to click on the school's location, and inspect the intersected municipality attributes.

---

### Method 2: Using the Built-in Console Tab

1. Click on the **Console** tab located at the bottom-right of the main GRASS GIS window.
2. List available vector maps to identify the relevant point layer by entering:
   ```bash
   g.list type=vector
   ```
3. Query the attribute table of the target layer (e.g., `schools` or `points_of_interest`) for "Rosa":
   ```bash
   v.db.select map=<vector_layer_name> where="name LIKE '%Rosa%'"
   ```
   *(Replace `<vector_layer_name>` with the name of the school/POI map found in step 2).*
4. Read the postal code / CAP value from the output column in the console.
