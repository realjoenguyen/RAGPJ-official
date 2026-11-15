### Method 1: Inspecting via the Celestial Browser in Celestia GUI

1. **Switch to Deep Sky Objects Tab:**
   - In the **Celestial Browser** panel docked on the left, click on the **Deep Sky Objects** tab located at the top (to the right of the *Solar System* and *Stars* tabs).

2. **Filter for Open Clusters:**
   - Locate the category checkboxes beneath the list view. Uncheck all other deep-sky object categories (e.g., *Galaxies*, *Globular clusters*, *Nebulae*) so that only **Open clusters** remains checked.
   - Alternatively:
     - Type `open cluster` into the **Filter** input box and click **Refresh** (or press `Enter`).
     - Or check the **Group objects by class** checkbox at the bottom to group the deep sky objects into collapsible folders, then expand the **Open cluster** folder.

3. **Count the Listed Entries:**
   - Review the filtered table/tree view showing the open clusters under the **Name** and **Type** columns.
   - Count the total number of rows/items listed under the open cluster category. You can click on the first item and press the down arrow key (`Down Arrow`) repeatedly while counting down to the final entry to determine the exact number recorded.

---

### Method 2: Verifying via the Terminal from Celestia's Deep Space Catalog Files

1. **Open a Terminal:**
   - Press `Ctrl` + `Alt` + `T` (or click the terminal icon in the Ubuntu dock/application menu). Do not close the Celestia window.

2. **Count the Open Cluster Declarations:**
   - In Celestia, deep sky objects are cataloged in `.dsc` files where open clusters are declared with the `OpenCluster` directive. Run the following command in the terminal to count every recorded open cluster:
     ```bash
     grep -rhiE '^[[:space:]]*OpenCluster\b' /usr/share/celestia/ /usr/local/share/celestia/ ~/.local/share/celestia/ ~/.celestia/ 2>/dev/null | wc -l
     ```
   - The terminal output will display the integer corresponding to the number of open clusters defined in the Celestia catalog files.
