### Method 1: Using the `info residues` Command (Recommended)

1. Click on the **Command** input box located at the bottom of the ChimeraX window.
2. Type the following command and press **Enter**:
   ```text
   info residues /A:6
   ```
3. Look at the **Log** panel in the upper portion of the ChimeraX window.
4. Read the output line describing the residue; the residue name (three-letter amino acid code) will be displayed next to `name`.

---

### Method 2: Displaying the Residue Label in the 3D View

1. Click on the **Command** input line at the bottom of the window.
2. Type the following command and press **Enter**:
   ```text
   label /A:6
   ```
3. Inspect the 3D display window on the left. The residue will be labeled with its name and sequence number.
4. *(Optional)* To remove the label afterward without altering the structure, run:
   ```text
   ~label /A:6
   ```

---

### Method 3: Using the Sequence Viewer

1. Open the sequence viewer for chain A using either of the following:
   * **Via Command Line**: Type `sequence chain /A` in the Command box and press **Enter**.
   * **Via Menu**: Navigate to **Tools** > **Sequence** > **Show Sequence Viewer** and select chain **A**.
2. In the Sequence Viewer panel that opens, locate position **6** along the sequence.
3. Read the amino acid code at position 6 (hovering over the residue in the sequence viewer will also display its full name and number).

---

### Method 4: Selecting and Inspecting Tooltips

1. In the Command line, enter:
   ```text
   select /A:6
   ```
2. In the 3D graphics view, locate the highlighted/outlined residue.
3. Hover your mouse cursor over any atom of the highlighted residue.
4. A tooltip will pop up displaying the residue name, number, and chain identifier (e.g., `RES 6 /A`).
