### Method 1: Via the Vector Layer Properties Dialog (Recommended)

1. **Open Layer Properties:**
   * In the **Layers** panel on the bottom-left, locate the layer `boundary_region@PERMANENT`.
   * Double-click `boundary_region@PERMANENT` (or right-click it and select **Properties**) to open the `d.vect` module dialog window.

2. **Navigate to Colors Tab:**
   * In the `d.vect` dialog window, click on the **Colors** tab.

3. **Set the Area Fill Color:**
   * Locate the field **Area fill color** (corresponding to parameter `fcolor`).
   * In the text entry field for **Area fill color**, replace `0:103:204` with:
     ```text
     191:191:191
     ```
     *(Alternatively, click the color selection button next to the input field, define custom color / RGB values `Red: 191`, `Green: 191`, `Blue: 191`, and click **OK**).*

4. **Apply and Close:**
   * Click the **OK** button (or **Apply**) at the bottom of the dialog window.
   * The Map Display will refresh and display the area filled with the gray color `(191, 191, 191)`. If auto-rendering is paused, click the **Re-render** button (the blue checkmark/render icon on the Map Display toolbar or press the **Render** button).

---

### Method 2: Via the wxGUI Command Console

1. **Switch to the Console Tab:**
   * In the bottom-right panel (behind the Tools/Help area), click the **Console** tab to switch from the Tools list to the GRASS Command Console.

2. **Execute the Update Command:**
   * In the command input line at the bottom of the Console, enter the following command:
     ```bash
     d.vect map=boundary_region@PERMANENT color=0:29:57 fcolor=191:191:191 width=0 icon=basic/x size=5 type=point,line,area,face
     ```
   * Press **Enter** to run the command and re-render the map display with the new area fill color.
