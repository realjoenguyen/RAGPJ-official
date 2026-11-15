### Method 1: Using the ChimeraX Command Line (Most Effective Method)

1. Click inside the **Command:** input bar at the bottom of the ChimeraX window.
2. Enter the following command to measure the angle with the terminal oxygen `OXT` as the central vertex:
   ```
   angle /A:4@OE1 /A:4@OXT /A:3@OE1
   ```
   *(Alternatively, explicitly including the model ID `#1`: `angle #1/A:4@OE1 #1/A:4@OXT #1/A:3@OE1`)*
3. Press **Enter** to execute the command.
4. Locate the **Log** panel in the upper-right portion of the ChimeraX window.
5. Find the printed measurement line reporting the angle in degrees between the three atoms.
6. Note the numerical value and round it to two decimal places (formatted as a pure number, e.g., `XX.XX`).

---

### Method 2: Visual Selection and Measurement

1. In the **Command:** bar at the bottom, ensure all relevant atoms and labels are visible by typing:
   ```
   show /A:3,4 atoms; label /A:3,4 text "{name}"
   ```
   and press **Enter**.
2. Select the three atoms sequentially in the exact order (ensuring `OXT` is the vertex):
   - Type in the command bar:
     ```
     select /A:4@OE1; select add /A:4@OXT; select add /A:3@OE1
     ```
     and press **Enter**.
   - Alternatively, hold **Ctrl** and click on `/A:4@OE1`, then hold **Shift+Ctrl** and click `/A:4@OXT`, then hold **Shift+Ctrl** and click `/A:3@OE1` in the 3D graphics display.
3. In the command bar, type:
   ```
   angle sel
   ```
   and press **Enter**.
4. Read the resulting angle value in degrees displayed in the **Log** panel and record the value rounded to two decimal places.
