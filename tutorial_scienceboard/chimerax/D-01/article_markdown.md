### Method 1: Using the ChimeraX Command Line (Recommended)

1. Click into the **Command:** input box at the bottom of the ChimeraX window.
2. Enter the following command:
   ```
   clashes #1 overlapCutoff 0.3
   ```
   *(Alternatively, running `clashes overlapCutoff 0.3` targets all active models by default).*
3. Press **Enter** to execute. The detected clashes with VDW overlap ≥ 0.3 Å will be displayed as pseudobonds on the structure, and details will be printed in the **Log** panel.

---

### Method 2: Using the Graphical User Interface (GUI)

1. In the top menu bar, click on **Tools**.
2. Hover over **Structure Analysis** and select **Clashes**.
3. In the **Clashes** dialog window that opens:
   - Locate the input field next to **VDW overlap ≥** (default is typically set to `0.6` Å).
   - Change the value to `0.3`.
4. Click **Apply** or **OK** at the bottom of the dialog to run the clash detection.
