### Method 1: Using the Selection Command (Recommended)

1. Click on the **Command:** input bar at the bottom of the ChimeraX window.
2. Type the following command and press **Enter**:
   ```
   select /A:1 & H
   ```
   *(Note: You can also use `select /A:1 & @H*` to select based on atom naming conventions).*
3. Look at the message printed in the **Log** panel (or the status line at the bottom). ChimeraX will report the exact count of selected atoms (e.g., `0 atoms, ... selected` or `X atoms, ... selected`). This count represents the number of Hydrogen atoms in `/A:1`.

---

### Method 2: Listing Atoms in the Residue via `info atoms`

1. Click on the **Command:** input bar at the bottom of the ChimeraX window.
2. To filter and display only hydrogen atoms in the specified residue, type the following command and press **Enter**:
   ```
   info atoms /A:1 & H
   ```
3. Alternatively, to view all atoms belonging to residue `/A:1`, run:
   ```
   info atoms /A:1
   ```
4. In the **Log** panel, inspect the reported atom entries:
   - If `info atoms /A:1 & H` was used, count the number of lines/atoms listed (if none exist, 0 are reported).
   - If `info atoms /A:1` was used, locate each atom entry where the element type is `H` (hydrogen) and count them.

---

### Method 3: Using the Graphical Menu and Selection Inspector

1. Select residue `/A:1` by running `select /A:1` in the **Command:** bar, or navigate to **Select** > **Residue** from the top menu and choose residue `1` of chain `A`.
2. Narrow the selection to hydrogens:
   - In the top menu bar, go to **Select** > **Element** > **H** (or **Hydrogen**).
   - If prompted or configured to modify existing selection, ensure the mode is set to intersect with the current selection.
3. Open the Selection Inspector by clicking the magnifying glass icon located at the bottom-right of the ChimeraX window or by selecting **Actions** > **Inspect** (if available).
4. View the count of selected atoms displayed at the top of the inspector panel.
