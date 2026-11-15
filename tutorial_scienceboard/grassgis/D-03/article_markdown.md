1. In the **Data** tab on the left pane, scroll down under `PERMANENT (current)` (or type `poi` into the search box above the tree) to locate the POI vector map layer.
2. Right-click the POI vector map layer found in step 1 and select **Show attribute data** to open the Attribute Table Manager.
3. In the **Browse data** tab of the Attribute Table Manager, scroll horizontally to find the start date column, then find the single record whose date contains both a month and a day.
4. Double-click the start date cell of the record found in step 3, delete the month and day so that only the four-digit year remains, and press **Enter** to save the edit.

Alternative:
Click the **Console** tab at the bottom right of the main window, run `v.db.select` on the POI layer found in step 1 to identify the exact column name and category ID of the record, then run `v.db.update map=<map_name> column=<column_name> value='<year>' where="cat=<cat_id>"` using the identified layer name, column name, year, and category ID.
