### Method 1: Command Line (Recommended)

1. Click on the **Command** input box located at the bottom of the ChimeraX window.
2. Enter the following command and press **Enter**:
   ```
   hbonds distSlop 0.6 color rgb(139,0,0)
   ```
   *(Note: Alternatively, `#8B0000` or `rgb(139,0,0)` can be used as the color specification in ChimeraX).*

3. ChimeraX will calculate and display all hydrogen bonds with a distance tolerance of 0.6 Å colored in RGB (139, 0, 0), and report the identified hydrogen bonds in the **Log** panel.

---

### Method 2: Graphical User Interface (GUI)

1. From the top menu bar, click on **Tools** > **Structure Analysis** > **H-Bonds**.
2. In the **H-Bonds** options dialog that appears:
   - Under the geometric / tolerance options, set **Distance tolerance** (or **Relax constraints: distance**) to `0.6`.
   - Locate the **Color** setting for hydrogen bonds. Click the color swatch or input field and set the color to `rgb(139, 0, 0)` (or enter `#8B0000` / select RGB values `139, 0, 0`).
   - Ensure the scope is set to all models/interactions (or uncheck any restrictive selection filters to detect all bonds).
3. Click **Apply** or **OK** to calculate and render the hydrogen bonds.
