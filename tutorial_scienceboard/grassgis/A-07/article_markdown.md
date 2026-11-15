### Primary Method: Using Map Display Settings and "Go to XY coordinates"

1. **Open Map Display Settings:**
   * In the **Map Display 1** toolbar (located directly above the map canvas), click the **Map display settings** icon (the monitor with a gear symbol, second icon from the right).
   * *(Alternatively: click **Settings** in the top menu bar > **Map Display** > **Map display settings**.)*

2. **Enable Go to XY coordinates mode:**
   * In the **Map Display settings** dialog window, find the **Status bar** options.
   * Select the **Go to XY coordinates** radio button.
   * Click **OK** (or **Apply**) to close the dialog.

3. **Input the coordinates:**
   * In the status bar now showing the **Go to XY coordinates** input box (at the bottom of the Map Display / main window), click on the text entry field.
   * Type:
     ```text
     25, 20
     ```
     *(or `25 20`)*
   * Press **Enter** to center the map display on 25°E, 20°N.

---

### Alternative Method: Using the Computational Region via the GUI Command Console

1. Click the **Console** tab in the lower-right panel (next to the **Tools** tab).
2. Enter the following command into the command prompt line to set the computational region bounds centered at 25°E, 20°N while keeping the current extent/span (or defining a window around it), then press **Enter**:
   ```bash
   g.region n=25 s=15 e=30 w=20
   ```
3. In the **Map Display 1** toolbar, click the **Zoom to computational region extent** icon (the magnifying glass with a red outline box) to center the display.
