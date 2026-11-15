### Method 1: Using Celestia's Celestial Browser (GUI)

1. **Switch to Deep Sky Objects**:
   - In the **Celestial Browser** panel on the left side of the Celestia window, click the **Deep Sky Objects** tab.

2. **Filter for Globular Clusters**:
   - If class filter checkboxes are visible under the list, uncheck all object types except **Globulars** / **Globular Clusters** (or check **Group objects by class** and expand the **Globular Clusters** section).
   - Alternatively, type `Globular` into the **Filter** input field and click **Refresh**.

3. **Find the Farthest Globular Cluster**:
   - If column headers are displayed (e.g., **Distance**), click the **Distance** column header to sort descending so the most distant globular cluster appears at the top.
   - If distance sorting is not available in the list view, locate the most distant globular in the Milky Way halo (e.g., **AM 1** / **Arp-Madore 1**, or **Palomar 4**).

4. **Retrieve the Radius**:
   - Click the farthest globular cluster in the list to select it.
   - Look at the text overlay in the upper section of the 3D viewport (to the right of the Celestial Browser).
   - Locate the line indicating **Radius** (given in light-years, `ly`).
   - Record the radius value formatted to two decimal places.

---

### Method 2: Inspecting the Celestia Data Files via Terminal

1. **Open the Terminal**:
   - Press `Ctrl + Alt + T` or click on the Ubuntu Applications menu and launch the **Terminal**.

2. **Locate and Query `globulars.dsc`**:
   - Celestia stores its deep-sky catalogs in data directories such as `/usr/share/celestia/data/` or `/usr/local/share/celestia/data/`. Run the following command to find the file and sort globular clusters by distance to identify the farthest one and its radius:
     ```bash
     find /usr/ -name "globulars.dsc" 2>/dev/null -exec awk '
       /^[[:blank:]]*(Globular|Cluster)/ {name=$0}
       /Distance/ {dist=$2}
       /Radius/ {rad=$2; if (dist!="") print dist, rad, name; dist=""; rad=""}
     ' {} + | sort -n
     ```
   - Alternatively, view the entries directly:
     ```bash
     grep -E "(Globular|Distance|Radius)" $(find /usr/ -name "globulars.dsc" 2>/dev/null)
     ```

3. **Identify the Radius**:
   - Find the entry with the highest `Distance` value.
   - Read the corresponding `Radius` value (defined in light-years).
   - Format the number to two decimal places.
