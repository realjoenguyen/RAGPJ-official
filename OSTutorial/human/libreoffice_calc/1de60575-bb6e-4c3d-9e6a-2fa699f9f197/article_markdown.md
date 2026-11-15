# Summarize Revenue by Promotion Type using Pivot Tables
Follow these detailed steps in LibreOffice Calc to create a summary of total revenue where promotion names serve as column headers.
### 1. Select the Data
1. Open the **EntireSummerSales.xlsx** file.
2. Click any cell within your data set.
3. Press `Ctrl` + `A` to select the entire table including headers.
### 2. Open the Pivot Table Dialog
1. Go to the top menu and select **Insert > Pivot Table...**.
2. In the **Select Source** dialog, ensure "Current selection" is highlighted.
3. Click **OK**.
### 3. Configure the Pivot Table Layout
The **Pivot Table Layout** window will open. Arrange the fields as follows:
1. **Column Fields**: Click and drag the **Promotion** field into the **Column Fields** box. This ensures each promotion type appears as a separate column header.
2. **Data Fields**: Click and drag the **Revenue** field into the **Data Fields** box.
   * By default, it should display "Sum - Revenue". 
   * If it shows something else (like Count), double-click the field and select **Sum** from the list of functions.
3. **Row Fields**: Leave this empty if you only want a single row of totals across the columns.
### 4. Set Destination and Create Sheet2
1. Click the **Source and Destination** arrow at the bottom of the layout dialog to expand the options.
2. Under **Destination**, select **- new sheet -**.
3. Click **OK**. LibreOffice will generate the Pivot Table on a new tab.
### 5. Rename the New Sheet
1. Locate the new tab created at the bottom of the screen (it will have a default name like "Pivot Table_Sheet1_1").
2. Right-click the tab and select **Rename Sheet...**.
3. Type `Sheet2` and click **OK**.