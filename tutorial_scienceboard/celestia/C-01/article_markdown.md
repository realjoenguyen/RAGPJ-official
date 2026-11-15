### Method 1: Using the Celestial Browser (Recommended)

1. **Locate Uranus in the Celestial Browser:**
   - On the left side of the Celestia window, ensure the **Solar System** tab of the **Celestial Browser** is selected.
   - In the object tree under `Solar System Barycenter` → `Sol`, find the entry named **Uranus**.

2. **Group Objects by Class (Optional for clearer grouping):**
   - Check the **Group objects by class** checkbox located below the search/filter area.
   - This organizes objects under each planetary system into folders according to their classification (e.g., `Moon`, `Minor moon`).

3. **Expand Uranus's Orbiting Bodies:**
   - Click the small arrow/triangle icon (`▶`) next to **Uranus** in the tree view to expand its child objects.
   - If **Group objects by class** was enabled:
     - Expand the **Moon** group to reveal only the major moons.
   - If viewing the flat list without grouping:
     - Observe the **Type** column on the right side of the tree view.
     - Identify which items have their **Type** explicitly listed as **Moon**, and exclude any items listed as **Minor moon**.

4. **Count the Major Moons:**
   - Count the total number of items categorized with the type **Moon** (Miranda, Ariel, Umbriel, Titania, and Oberon).
   - Use this count as your final answer.

---

### Method 2: Inspecting Celestia's Data Catalog via Terminal

1. **Open the Terminal:**
   - Press `Ctrl` + `Alt` + `T` or open the terminal from the application launcher.

2. **Query the Solar System Definition File:**
   - Celestia classifies major moons in `solarsys.ssc` with `Class "moon"` and minor moons in `minormoons.ssc` with `Class "minormoon"`.
   - Run the following command to list all bodies orbiting Uranus defined with the `moon` class:
     ```bash
     grep -E 'Class "moon"|"Sol/Uranus"' /usr/share/celestia/data/solarsys.ssc
     ```
     or to search across the entire Celestia data directory:
     ```bash
     grep -rn 'Parent "Sol/Uranus"' /usr/share/celestia/data/solarsys.ssc
     ```

3. **Determine the Count:**
   - Count the number of entries returned in `solarsys.ssc` corresponding to major satellites of Uranus to obtain the final number.
