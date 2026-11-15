### Method 1: Using the Celestial Browser and Info Overlay (Most Effective)

1. **Switch to Deep Sky Objects in the Celestial Browser:**
   - In the **Celestial Browser** panel on the left side of the window, click the **Deep Sky Objects** tab (located next to *Solar System* and *Stars*).

2. **Locate the Closest Galaxy:**
   - Examine the list of deep sky objects. If the objects are grouped into categories, ensure "Group objects by class" is configured to reveal individual entries, or sort the table by the **Distance** column (by clicking the column header) to find the closest galaxy entry.
   - Alternatively, type the name of candidate nearby galaxies (e.g., `Sagittarius`, `Canis Major`, or `LMC`) into the **Filter** box below the list and press **Refresh**.

3. **Select the Galaxy:**
   - Click on the galaxy name in the list to select it as the active target in Celestia.

4. **Read the Apparent Magnitude:**
   - Look at the upper-left corner of the main Celestia viewport where the target information overlay is rendered (which currently displays information for Earth).
   - Locate the line labeled **Apparent magnitude** (or **App. mag**).
   - Record the displayed numerical value formatted to two decimal places (e.g., `X.XX` or `-X.XX`).

---

### Method 2: Using the Navigation Search Functionality

1. **Open the Object Search Field:**
   - Click on the main Celestia viewport to ensure focus, then press the <kbd>Enter</kbd> key (or select **Navigation** from the top menu bar and choose **Find Object...**).
   - A text input prompt will appear.

2. **Search and Target the Galaxy:**
   - Type the name of the closest galaxy to the Milky Way (such as the closest satellite dwarf galaxy or overdensity cataloged in Celestia) and press <kbd>Enter</kbd>.
   - Press <kbd>G</kbd> (or go to **Navigation** > **Go to**) if needed to center and navigate toward the object.

3. **Check the Target Information:**
   - Look at the overlay text in the top-left corner of the Celestia window.
   - Find the **Apparent magnitude** entry and record the value with two decimal places.

---

### Method 3: Querying the Underlying Celestia Catalog via Terminal

1. **Open the Terminal:**
   - Press <kbd>Ctrl</kbd> + <kbd>Alt</kbd> + <kbd>T</kbd> or click the Terminal icon from the application launcher.

2. **Locate Celestia's Deep Sky Catalog Files:**
   - Search the system directories for Celestia's galaxy catalog file (`galaxies.dsc`):
     ```bash
     find /usr -name "galaxies.dsc" 2>/dev/null
     ```

3. **Identify the Nearest Galaxy and Magnitude:**
   - Search within `galaxies.dsc` for galaxy entries sorted by distance:
     ```bash
     grep -E 'Galaxy|Distance|AbsMag' /usr/share/celestia/data/galaxies.dsc | less
     ```
   - Alternatively, select that galaxy within the Celestia GUI using Method 1 or 2 to view Celestia's computed apparent magnitude as seen from the observer position.
