### Primary Method

1. In the **ChimeraX** window, click on the **Command:** input line at the bottom.
2. Type `info residues /A:6` and press **Enter**.
3. Look at the **Log** panel in ChimeraX to read the residue name displayed for `/A:6` (it will indicate `ASN` / Asparagine).
4. Click on the **TeXstudio** window in the background to bring it into focus.
5. In the open `main.tex` editor, locate the LaTeX table containing the `???` placeholder in the row corresponding to residue index `6`. Note the case/format used in the neighboring table rows (e.g., uppercase three-letter code `ASN`).
6. Replace `???` with the residue name (e.g., `ASN`) to match the existing table format.
7. Save the file by pressing **Ctrl + S** (or clicking **File** > **Save**).

---

### Alternative Method

1. In the ChimeraX command bar, type `select /A:6` and press **Enter**, or type `sequence #1` to open the Sequence Viewer. 
2. Hover over the selected residue in the 3D viewer or locate position 6 in chain A in the Sequence Viewer to identify the residue name (`ASN`).
3. Switch to TeXstudio, press **Ctrl + R** to open Find & Replace, enter `???` into the find field, enter the residue name into the replace field, click replace, and save with **Ctrl + S**.
