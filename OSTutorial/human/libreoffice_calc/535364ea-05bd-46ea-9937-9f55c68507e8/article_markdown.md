# Create Pivot Tables for Revenue Analysis in LibreOffice Calc
### 1. Create and Rename Sheet2
1. Click the **+** icon at the bottom of the window to add a new sheet.
2. Right-click the new sheet tab and select **Rename Sheet...**.
3. Type `Sheet2` and click **OK**.
### 2. Create Revenue by Product Pivot Table
1. Navigate back to the sheet containing the summer sales data.
2. Select the entire data range including headers by clicking any cell in the data and pressing `Ctrl` + `A`.
3. Go to the top menu and select **Insert > Pivot Table...**.
4. In the **Select Source** dialog, ensure "Current selection" is selected and click **OK**.
5. In the **Pivot Table Layout** dialog:
   * Drag the **Product** field into the **Row Fields** box.
   * Drag the **Revenue** field into the **Data Fields** box. 
   * Confirm that it shows **Sum - Revenue**. If it shows another function, double-click the field and select **Sum**.
6. Click the **Source and Destination** arrow at the bottom to expand the options.
7. Under **Destination**, select **Sheet2**.
8. In the selection box for the cell, enter `$A$1`.
9. Click **OK**.
### 3. Create Revenue by Sales Channel Pivot Table
1. Return to the sheet with the original data and ensure the data range is selected.
2. Go to **Insert > Pivot Table...** and click **OK**.
3. In the **Pivot Table Layout** dialog:
   * Drag the **Sales Channel** field into the **Row Fields** box.
   * Drag the **Revenue** field into the **Data Fields** box.
   * Confirm that it shows **Sum - Revenue**.
4. Expand the **Source and Destination** section.
5. Under **Destination**, select **Sheet2**.
6. In the selection box for the cell, enter a location below the first table (e.g., `$A$15`) to ensure they do not overlap.
7. Click **OK**.