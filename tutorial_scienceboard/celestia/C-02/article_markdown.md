### Method 1: Locate and Select Hydra via the Celestial Browser (Most Direct)

1. In the **Celestial Browser** docked on the left side of the window, ensure the **Solar System** tab is selected.
2. Below the object tree, check the **Planets and moons** checkbox if it is unchecked.
3. In the tree view:
   - Click the expand arrow `▶` next to **Solar System Barycenter** → **Sol** → **Pluto-Charon** (or **Pluto**).
   - Alternatively, click inside the **Filter** field beneath the list, type `Hydra`, and press `Enter` (or click **Refresh**).
4. Click on **Hydra** to select it.
5. Look at the text overlay in the upper-left corner of the Celestia viewport.
   - If detailed text is not visible, press the `V` key to cycle through the information verbosity levels until full details appear.
6. Find the **Rotation period** line:
   - If it displays the value in hours, note the number.
   - If it displays the value in days, multiply the value by $24$ to convert it to hours ($\text{hours} = \text{days} \times 24$).
7. Round the resulting value to two decimal places.

---

### Method 2: Select Hydra via the Keyboard Search / Navigation Menu

1. Click inside the main 3D starfield viewport to ensure it has focus.
2. Press the `Enter` key (or click **Navigation** in the top menu bar and select **Select Object...**).
3. In the text prompt that appears at the bottom of the viewport, type `Hydra` and press `Enter`.
4. Verify that Hydra is selected by checking the title in the upper-left overlay.
   - If the overlay is hidden or minimal, press `V` until the full info text is displayed.
5. Read the value under **Rotation period**.
   - If given in days, multiply by $24$ to get hours.
6. Round the number to two decimal places.

---

### Method 3: Inspect the Celestia SSC Catalog File via Terminal

1. Open a terminal by pressing `Ctrl + Alt + T`.
2. Search for the rotation period defined for Hydra in Celestia's data files by running:
   ```bash
   grep -rn -A 12 -i '"Hydra"' /usr/share/celestia/data/
   ```
   *(If installed under a custom directory or user directory, search `/usr/local/share/celestia/data/` or `~/.local/share/celestia/`).*
3. In the output block for Hydra, find the `Period` (inside `UniformRotation`) or `RotationPeriod` parameter. In Celestia SSC catalog definitions, rotation periods are natively defined in hours.
4. Round the value to two decimal places.
