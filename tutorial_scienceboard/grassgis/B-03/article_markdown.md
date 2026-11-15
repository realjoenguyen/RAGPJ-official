### Method 1: Via Vector Layer Properties Dialog (Recommended)

1. In the **Layers** panel (bottom-left corner), double-click on the active vector layer `boundary_region@PERMANENT` (or right-click `boundary_region@PERMANENT` and select **Properties**).
2. In the `d.vect` properties window that appears, ensure you are on the **Required** tab.
3. Locate the **Display** parameter section and enable the following checkboxes:
   - Check **Display category numbers of features** (`cat`).
   - Check **Display topology information (nodes, edges)** (`topo`).
   *(Keep **Display geometry of features** (`shape`) checked so feature boundaries remain visible).*
4. Click **OK** (or **Apply**).
5. If the map does not update automatically, click the **Re-render map** button (the refresh icon with arrows) on the **Map Display 1** toolbar or ensure **Render** is checked.

---

### Method 2: Via the GRASS GIS Console

1. In the lower-right panel, click the **Console** tab (located next to **Tools** and **History**).
2. In the command entry prompt at the bottom of the console, type or paste:
   ```bash
   d.vect map=boundary_region@PERMANENT display=shape,cat,topo
   ```
   *(Alternatively, to retain the existing fill and boundary styling:)*
   ```bash
   d.vect map=boundary_region@PERMANENT color=0:29:57 fcolor=0:103:204 width=0 icon=basic/x size=5 type=point,line,area,face display=shape,cat,topo
   ```
3. Press **Enter** to execute the command and display the updated layer on the map canvas.
