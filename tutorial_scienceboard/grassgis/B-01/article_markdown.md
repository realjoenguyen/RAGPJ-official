### Method 1: Using the Layer Context Menu (Recommended)

1. In the **Layers** panel located at the bottom-left of the GRASS GIS interface, locate the active vector layer: **`countries@PERMANENT`**.
2. Right-click directly on **`countries@PERMANENT`** to open its context menu.
3. Select **Change opacity level** from the dropdown menu.
4. In the **Set opacity of &lt;countries@PERMANENT&gt;** dialog box that appears:
   - Use the slider or the numerical spin box to set the value to **50** (or any value between **48** and **52**).
5. Click **OK** to apply the opacity/transparency setting.
6. If the map canvas does not update automatically, click the **Re-render map** button (the first icon with two blue curved circular arrows) in the **Map Display 1** toolbar or ensure the **Render** checkbox at the bottom right is checked.

---

### Method 2: Using the Python Console

1. On the main top toolbar of the GRASS GIS window, click the **Python** icon (blue and yellow snake icon) or click the **Console** tab at the bottom right to open the interactive console.
2. In the Python prompt, retrieve the layer manager's layer tree and update the layer opacity programmatically by running:
   ```python
   # Access the layer tree and find the layer
   tree = app.GetLayerTree()
   layer = tree.FindItemByData('maplayer', 'countries@PERMANENT')
   # Set opacity to 50% (between 48 and 52)
   tree.SetItemOpacity(layer, 50)
   ```
3. Refresh the display to observe the updated transparency.
