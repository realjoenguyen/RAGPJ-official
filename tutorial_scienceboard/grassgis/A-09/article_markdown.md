### Method 1: Using the GRASS GIS GUI Data Catalog (Most Direct)

1. In the GRASS GIS main window, look at the **Data** panel on the left side of the screen.
2. Under the root entry `/home/user/grassdata`, locate the project/location listed as `grassdata_piemonte_utm...`.
3. Click the small arrow/toggle icon (`>`) to the left of `grassdata_piemonte_utm...` to expand its contents.
4. Click the small arrow/toggle icon (`>`) next to the `PERMANENT` mapset to expand it.
5. Inspect the map layers listed directly under `PERMANENT`:
   - **Raster maps** are indicated by a grid/checkerboard icon.
   - **Vector maps** are indicated by a vector geometry icon (nodes/polylines/polygons, identical to the icon displayed beside `coastlines` or `countries` in the open `natural_earth_dataset` mapset).
6. Count the total number of raster maps and the total number of vector maps listed.
7. Determine which count is higher:
   - If there are more raster maps than vector maps, submit: `ANS raster`
   - If there are more vector maps than raster maps, submit: `ANS vector`

---

### Method 2: Inspecting the GRASS Database via the Linux Terminal

1. Open a terminal by clicking the terminal icon (`>_`) on the Ubuntu application dock on the far left, or press `Ctrl + Alt + T`.
2. Count the number of raster maps in the mapset directory by running:
   ```bash
   ls -1 /home/user/grassdata/grassdata_piemonte_utm32n_wgs84_grass7/PERMANENT/cell 2>/dev/null | wc -l
   ```
3. Count the number of vector maps in the mapset directory by running:
   ```bash
   ls -1 /home/user/grassdata/grassdata_piemonte_utm32n_wgs84_grass7/PERMANENT/vector 2>/dev/null | wc -l
   ```
4. Compare the resulting numbers:
   - If the raster count is higher, submit: `ANS raster`
   - If the vector count is higher, submit: `ANS vector`

---

### Method 3: Using the GRASS GIS Command Console

1. In the bottom-right panel of the GRASS GIS interface, click on the **Console** tab (located next to the **Tools** tab).
2. In the console command input field at the bottom, switch the current project and mapset to the target mapset by typing the following command and pressing **Enter**:
   ```bash
   g.mapset project=grassdata_piemonte_utm32n_wgs84_grass7 mapset=PERMANENT
   ```
3. List the raster maps in the mapset by typing:
   ```bash
   g.list type=raster
   ```
4. List the vector maps in the mapset by typing:
   ```bash
   g.list type=vector
   ```
5. Compare the number of raster maps and vector maps listed in the output:
   - If there are more raster maps, submit: `ANS raster`
   - If there are more vector maps, submit: `ANS vector`
