### Primary Method (via GUI Menu)

1. In the main menu at the top, navigate to **Raster** > **Reports and statistics** > **Univariate raster statistics** (this opens the `r.univar` module window).
2. Under the **Required** tab, locate the **Name of raster map(s) to calculate statistics from** field (`map`).
3. Click the drop-down menu (or browse button) and select the lake raster map (e.g., `lakes` or `lake`).
4. Click the **Run** button at the bottom of the window to calculate and display the univariate statistics.

---

### Alternative Method (via GRASS GIS Console)

1. Click the **Console** tab located at the bottom-right of the interface (beside *Render*, *Tools*, and *History*).
2. Type `r.univar map=lakes` (or `r.univar map=lake` if named singular) into the command line and press **Enter**.
