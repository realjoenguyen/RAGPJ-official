### Method 1: Using the Command Line (Primary Method)

1. Click into the **Command:** input box at the bottom of the ChimeraX window.
2. Type the following command and press **Enter**:
   ```
   lighting flat
   ```
   *(Note: In ChimeraX, the `flat` preset configures ambient-only lighting by turning off directional key and fill lights).*

---

### Method 2: Using the Graphics Toolbar

1. Click on the **Graphics** tab located in the top ribbon menu (between **Nucleotides** and **Map**).
2. In the lighting/shadows section of the Graphics toolbar, click the **Flat** lighting button (represented by a flat gray circle/blob icon).

---

### Alternative: Custom Ambient Lighting via Command Line

If you need to explicitly eliminate directional lights while keeping ambient light active without altering outline/silhouette settings:
1. Type `lighting intensity 0 fillIntensity 0` into the **Command:** box and press **Enter**.
