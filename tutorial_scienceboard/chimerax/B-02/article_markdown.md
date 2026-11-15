### Method 1: Using the Command Line (Most Direct)

1. Click on the **Command** entry field at the bottom of the ChimeraX window (where the cursor is currently positioned).
2. Type the following command:
   ```text
   hbonds radius 0.1
   ```
3. Press **Enter** on your keyboard.
4. ChimeraX will detect all hydrogen bonds across the structure, draw the corresponding pseudobonds with a radius of 0.1 Å, and output the summary/details into the **Log** panel.

---

### Method 2: Using the Graphical User Interface (GUI)

1. In the top menu bar, click **Tools** → **Structure Analysis** → **H-Bonds**.
2. In the **H-Bonds** dialog/panel that appears:
   - Find the **Radius** input box (default is typically `0.075`).
   - Change the **Radius** value to `0.1`.
   - Ensure the desired target scope is selected (by default, it will calculate across all unselected/all atoms).
3. Click **OK** (or **Apply**) at the bottom of the dialog.
4. The hydrogen bonds will be generated with a 0.1 Å cylinder radius and displayed in the main 3D viewer, with execution details logged in the Log pane.
