### Method 1: Using the Data Catalog Panel (GUI)

1. **Switch to `natural_earth_dataset`**:
   - In the **Data** panel on the left, click the arrow (`▶`) next to `natural_earth_dataset` to expand it.
   - Right-click on the `PERMANENT` mapset that appears under `natural_earth_dataset`.
   - In the context menu, click **Switch mapset**.
   - Verify that the window title bar at the top updates to reflect `natural_earth_dataset/PERMANENT - GRASS GIS`.

2. **Load `countries@PERMANENT`**:
   - In the **Data** panel, click the arrow (`▶`) next to `PERMANENT` under `natural_earth_dataset` to expand its contents (expand the **vector** category if categorized).
   - Locate `countries`.
   - Right-click on `countries` and select **Display map** (or double-click `countries`, or drag and drop it into the **Layers** panel below).
   - Alternatively, in the **Layers** panel toolbar, click the **Add vector map layer** button (icon with a green `+` and lines/points), select `countries` from the dropdown list or browse dialog, and click **OK**.

---

### Method 2: Using the Command Console

1. In the lower-right area of the GRASS GIS interface, switch to the **Console** tab (located next to **Tools**).
2. Type the following command to switch the project/location and mapset, then press **Enter**:
   ```bash
   g.mapset project=natural_earth_dataset mapset=PERMANENT
   ```
   *(Note: `g.mapset location=natural_earth_dataset mapset=PERMANENT` also works)*
3. Type the following command to load and display the vector layer, then press **Enter**:
   ```bash
   d.vect map=countries@PERMANENT
   ```
4. Verify that `countries` is added to the **Layers** panel and displayed in **Map Display 1**.

---

### Method 3: Using the Top Menu Bar

1. Click **Settings** in the top menu bar, navigate to **GRASS working environment**, and select **Change mapset** (or run `g.mapset` from the **Tools** search box).
2. In the dialog:
   - Set **Project (location)** to `natural_earth_dataset`.
   - Set **Mapset** to `PERMANENT`.
   - Click **Run** or **OK**.
3. Once the mapset is switched, go to the top menu and select **Vector** > **Develop vector map** > or in the **Layers** pane toolbar click **Add vector map layer**.
4. In the layer properties dialog, select `countries` (or `countries@PERMANENT`) as the vector map and click **OK**.
