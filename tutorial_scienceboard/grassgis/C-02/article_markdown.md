1. In the **Data** tree panel on the left, expand or scroll down under **PERMANENT (current)** to locate the vector layer for provinces or administrative regions.
2. Right-click the item found in step 1 and select **Show attribute table**.
3. In the attribute table window, enter `35.319` into the search or SQL filter field to query the record where the latitude equals `35.319`.
4. Locate the column containing the name in the local language (e.g., local name) for the filtered row.
5. Read and record the provincial administrative region name displayed in that column in the local language.

**Alternative:**
1. Click the **Console** tab in the bottom-right panel of GRASS GIS, run `g.list type=vector` to find the administrative regions map name, and then execute `v.db.select map=<item found in step 1> where="latitude LIKE '35.319%'"` to display the record and its local language name.
