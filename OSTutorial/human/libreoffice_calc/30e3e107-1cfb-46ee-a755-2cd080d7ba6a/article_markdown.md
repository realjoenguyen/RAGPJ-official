# Create a Demographic Profile Summary in Sheet2
Follow these detailed instructions to set up your formatted header and stacked percentage pivot tables in LibreOffice Calc.
### 1. Create and Format Sheet2
1. Click the **+** icon at the bottom of the window to add a new sheet.
2. Right-click the new tab and rename it to **Sheet2**.
3. Select cells **A1:C1**.
4. Go to **Format > Merge Cells > Merge and Center Cells**.
5. **Apply Colors**:
   * Click the **Background Color** (paint bucket) icon and select **Blue (#0000ff)**.
   * Click the **Font Color** icon and select **White**.
6. **Apply Style**: Press `Ctrl + B` to make the text **Bold**.
7. Type `Demographic Profile` into the merged cell and press **Enter**.
---
### 2. Create the Sex Percentage Pivot Table
1. Go back to the sheet containing your data and select the entire data range (e.g., `A1:D100`).
2. Select **Insert > Pivot Table...** and click **OK** for the current selection.
3. In the Layout Dialog:
   * Drag **Sex** to **Row Fields**.
   * Drag **Sex** to **Data Fields**.
4. **Change to Percentage**:
   * Double-click **Sex** in the Data Fields box.
   * Click the **Options** (or "Displayed value") button.
   * Under **Type**, select **% of total**. Click **OK**.
5. **Set Destination**: Expand **Source and Destination**, choose **Sheet2**, and set the cell to **$A$3**. Click **OK**.
---
### 3. Create the Civil Status Percentage Pivot Table
1. Go back to your data sheet and select **Insert > Pivot Table...** again.
2. In the Layout Dialog:
   * Drag **Civil Status** to **Row Fields**.
   * Drag **Civil Status** to **Data Fields**.
3. **Change to Percentage**:
   * Double-click **Civil Status** in Data Fields.
   * Select **Options** and set **Type** to **% of total**. Click **OK**.
4. **Set Destination**: Set the destination to **Sheet2** and pick a cell at least one blank line below the previous table (e.g., **$A$8**). Click **OK**.
---
### 4. Create the Education Percentage Pivot Table
1. Go back to your data sheet and select **Insert > Pivot Table...** a final time.
2. In the Layout Dialog:
   * Drag **Highest Educational Attainment** to **Row Fields**.
   * Drag **Highest Educational Attainment** to **Data Fields**.
3. **Change to Percentage**:
   * Double-click the field in Data Fields, click **Options**, and set **Type** to **% of total**. Click **OK**.
4. **Set Destination**: Set the destination to **Sheet2** and pick a cell at least one blank line below the Civil Status table (e.g., **$A$15**). Click **OK**.
---
### 5. Final Adjustment
If the tables overlap because of varying data lengths, simply click inside a pivot table, look for the gray border, and drag the entire table to a lower cell to maintain the one-line blank gap.