### Method 1: Using the Sequence Command (Recommended)

1. Click on the **Command** input field at the bottom of the ChimeraX window.
2. Type the following command and press **Enter**:
   ```text
   seq chain /A
   ```
   *(Alternatively: `sequence chain /A` or `seq chain #1/A`)*
3. A **Sequence Viewer** panel will open displaying the sequence of Chain A in 5' to 3' order.
4. Read the sequence letters displayed in upper case across the panel, or right-click within the sequence viewer panel and choose **Edit** > **Copy Sequence** to copy it.
5. Submit the uppercase sequence as required by the task.

---

### Method 2: Listing Residues in the Log Pane

1. Click on the **Command** input field at the bottom of the ChimeraX window.
2. Enter the following command and press **Enter**:
   ```text
   info residues /A
   ```
3. Observe the output printed in the **Log** panel located on the right side of the main window.
4. The log lists all residues belonging to Chain A in order (with their residue numbers and nucleotide abbreviations, such as DC, DT, DG, DA).
5. Note the base letter of each nucleotide from 5' to 3' in upper case (e.g., converting DC $\rightarrow$ C, DT $\rightarrow$ T, DG $\rightarrow$ G, DA $\rightarrow$ A) to construct the complete DNA sequence and submit it.

---

### Method 3: Using the Graphical User Interface (Menu Bar)

1. In the top menu bar, click on **Tools**.
2. Navigate to **Sequence** and click on **Show Sequence Viewer**.
3. If a selection dialog appears, select **Chain A** for model **251d** (ID **1**).
4. Inspect the resulting Sequence Viewer window to read the uppercase nucleotide sequence from 5' to 3'.
5. Submit the uppercase DNA sequence.
