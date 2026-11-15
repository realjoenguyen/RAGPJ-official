### Method 1: Using the Align Tool (Recommended for Exact Centering)

1. **Convert the Floating Selection to a New Layer**
   * From the top menu bar, click **Layer** > **To New Layer** (or press **Shift + Ctrl + N**, or click the green **Create a new layer** icon at the bottom-left of the Layers panel on the right).
   * This converts the floating selection into an independent layer sized exactly to the yellow triangle.

2. **Select the Align Tool**
   * From the top menu, go to **Tools** > **Transform Tools** > **Align** (or press the keyboard shortcut **Q**).

3. **Set the Alignment Reference**
   * In the **Tool Options** panel on the left side, locate the **Align** section.
   * Ensure that **Relative to** is set to **Image**.

4. **Select the Triangle as the Target**
   * Click directly on the yellow triangle on the canvas. Four small square handles will appear around its bounding box to indicate it is selected.

5. **Center the Triangle**
   * In the **Tool Options** panel under **Align**, click:
     1. **Align center of target** (the second icon in the top row, which centers horizontally).
     2. **Align middle of target** (the second icon in the bottom row, which centers vertically).

6. *(Optional)* **Anchor / Merge the Layer**
   * If you want to merge the centered triangle back into the white background layer, go to the top menu and select **Layer** > **Merge Down**.

---

### Method 2: Using Percentage Guides and the Move Tool

1. **Convert the Floating Selection to a New Layer**
   * Go to **Layer** > **To New Layer** (or press **Shift + Ctrl + N**).

2. **Create Center Guides**
   * Go to **Image** > **Guides** > **New Guide (by Percent)...**.
   * Set **Direction** to **Horizontal**, set **Position (in %)** to `50`, and click **OK**.
   * Go to **Image** > **Guides** > **New Guide (by Percent)...** again.
   * Set **Direction** to **Vertical**, set **Position (in %)** to `50`, and click **OK**.

3. **Enable Snapping to Guides**
   * Ensure **View** > **Snap to Guides** is checked.

4. **Move the Triangle to the Center**
   * Select the **Move Tool** by going to **Tools** > **Transform Tools** > **Move** (or press **M**).
   * In the Tool Options panel, make sure the tool is set to **Move the active layer** (or **Pick a layer or guide**).
   * Click and drag the yellow triangle toward the center intersection of the two guide lines until it snaps into place.

5. *(Optional)* **Remove the Guides**
   * Go to **Image** > **Guides** > **Remove all Guides**.
