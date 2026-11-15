### Method 1: Using the Command Line (Recommended)

1. Click into the **Command** line input field at the bottom of the ChimeraX window.
2. Type the following command and press **Enter**:
   ```text
   define axis /A:107,108
   ```
   *(Note: Alternatively, `define axes /A:107,108` or `define axis /A:107,108 & :HOH` can also be used).*

---

### Method 2: Via Selection and the Axes/Planes/Centroids Tool

1. In the **Command** input line, select the target water molecules by typing:
   ```text
   select /A:107,108
   ```
   and press **Enter**.
2. From the top menu bar, click **Tools** > **Structure Analysis** > **Axes/Planes/Centroids**.
3. In the dialog that appears, set the object type to **Axis** based on the currently selected atoms and click **Define** (or **Apply**).
