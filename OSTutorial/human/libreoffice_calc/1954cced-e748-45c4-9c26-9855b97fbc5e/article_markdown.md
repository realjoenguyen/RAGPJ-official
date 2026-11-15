# Create a Pivot Table to Count Invoice Numbers
Follow these detailed steps to generate a Pivot Table in **Sheet2** that counts the occurrences of each **Invoice No.**.
### 1. Select the Data Range
1. Open the **Invoices.xlsx** file.
2. Highlight all the data including the headers. You can do this quickly by clicking any cell with data and pressing `Ctrl` + `A`.
### 2. Insert the Pivot Table
1. Go to the top menu and select **Insert > Pivot Table...**.
2. In the **Select Source** dialog, ensure "Current selection" is chosen and click **OK**.
### 3. Configure the Pivot Table Layout
The **Pivot Table Layout** dialog will appear. Drag the fields into the following areas:
1. **Row Fields**: Drag and drop the **Invoice No.** field here. This will list each unique invoice number in a column.
2. **Data Fields**: Drag and drop the **Invoice No.** field here as well.
   * By default, it might show "Sum - Invoice No.". 
   * **Double-click** on "Sum - Invoice No." (or whatever function is displayed) in the Data Fields box.
   * In the **Data Field** dialog, select **Count** from the list of functions.
   * Click **OK**.
### 4. Set the Destination to Sheet2
1. Look at the bottom of the Pivot Table Layout dialog and expand the **Source and Destination** section by clicking the plus (+) or arrow icon next to it.
2. Under **Destination**, change the selection to **- new sheet -**. 
   * *Note: LibreOffice will create a new sheet. You can rename this tab to **Sheet2** by right-clicking the new tab at the bottom and selecting **Rename Sheet...**.*
3. Click **OK**.
### 5. Finalize the Sheet Name
1. Locate the newly created sheet tab at the bottom (likely named "Pivot Table_Sheet1_1").
2. Right-click the tab.
3. Select **Rename Sheet...**.
4. Type `Sheet2` and click **OK**.