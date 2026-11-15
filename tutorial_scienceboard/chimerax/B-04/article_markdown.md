### Method 1: Using the Command Line (Recommended)

1. **Select all water molecules**:
   * Click inside the **Command** entry box at the bottom of the ChimeraX window.
   * Type the following command and press **Enter**:
     ```text
     select solvent
     ```
     *(Alternatively: `select :HOH`)*

2. **Generate the centroid with a radius of 1 Å**:
   * In the **Command** box, type the following command and press **Enter**:
     ```text
     define centroid sel radius 1
     ```
     *(Note: Alternatively, this can be performed directly without pre-selection using `define centroid solvent radius 1`)*.

---

### Method 2: Using the Graphical User Interface (Menu and Tools)

1. **Select all water molecules**:
   * In the top menu bar, click on **Select**.
   * Navigate to and select **Solvent** (or **Structure** → **solvent** / **Residue** → **HOH**).
   * Confirm that the water molecules are highlighted in green outline in the main display.

2. **Open the Axes/Planes/Centroids tool**:
   * In the top menu bar, click on **Tools**.
   * Navigate to **Structure Analysis** and click on **Axes/Planes/Centroids**.

3. **Define the centroid**:
   * In the **Axes/Planes/Centroids** dialog window, click the **Define centroid...** button.
   * In the configuration pop-up:
     * Locate the **Radius (Å)** input field.
     * Change the value to `1` (or `1.0`).
   * Click **OK** (or **Apply**) to draw the centroid marker.
