### Method 1: Command Line (Recommended)

1. Click on the **Command** input field at the bottom of the ChimeraX window.
2. Enter the following command and press **Enter**:
   ```
   contacts distanceOnly 3.0
   ```
   *(Alternatively: `contacts #1 distanceOnly 3.0` or `clashes distanceOnly 3.0`)*

3. The identified contacts will be calculated and displayed as pseudobond lines between the contacting atom pairs, and the contact summary/details will be recorded in the **Log** panel.

---

### Method 2: Graphical User Interface (GUI)

1. In the top menu bar, click on **Tools** → **Structure Analysis** → **Contacts** (or **Clashes**).
2. In the dialog window that appears, look for the criteria section (e.g., **Find pairs of atoms with:**):
   - Select the option for **center-center distance ≤** (or **distance** / atomic distance) instead of VDW overlap.
   - Set the cutoff threshold value to `3.0`.
3. Ensure the desired scope is set (e.g., leave the model checked or keep intramolecular/intramodel enabled for `#1`).
4. Click **Apply** or **OK** to run the calculation.
