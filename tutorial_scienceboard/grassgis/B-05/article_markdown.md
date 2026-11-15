### Primary Method: Using the GUI Layer Tree and Properties

1. **Locate the Major Roads Layer:**
   - In the **Data** panel (top-left), scroll down the list of maps under the expanded **PERMANENT** mapset (or use the **Search** bar above the tree) to find the major roads vector layer (typically named `roads_major`, `roadsmajor`, or `roads`).

2. **Load the Layer into the Display:**
   - Right-click the major roads layer and select **Display layer** (or drag and drop it into the **Layers** panel below). 
   - *Alternatively:* Click the **Add vector map layer** icon (the line vector icon with a green plus) on the toolbar above the **Layers** panel, choose the major roads vector map from the dropdown, and click **OK**.

3. **Open Layer Properties:**
   - In the **Layers** panel (bottom-left), double-click the newly added major roads layer (or right-click it and select **Properties**). This opens the vector display options dialog (`d.vect`).

4. **Change Color to Pure White:**
   - Navigate to the **Colors** tab.
   - Click the color selection button next to **Line color** / **Color** (or type `white` or `255:255:255` directly into the color input box).
   - In the color picker window, select pure white (`#FFFFFF` or RGB: `255, 255, 255`) and click **OK**.

5. **Apply and Render:**
   - Click **OK** (or **Apply**) in the layer properties window.
   - If the map display does not refresh automatically, click the **Re-render map** button (the blue circular arrow icon) in the **Map Display 1** toolbar to display the major roads in pure white.

---

### Alternative Method: Using the Command Console

1. In the bottom-right panel, switch from the **Tools** tab to the **Console** tab.
2. In the command entry line at the bottom, type the following command (replace `<map_name>` with the exact road vector name, such as `roads_major` or `roadsmajor`):
   ```text
   d.vect map=<map_name> color=255:255:255
   ```
3. Press **Enter** to add the layer to the display rendered in pure white.
