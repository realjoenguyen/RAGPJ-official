## Instructions for Ubuntu (LibreOffice Calc)
* **Create a New Sheet:**
    * Click the **+ (plus)** icon next to the "Sheet1" tab at the bottom of the window to create a new sheet.
    * Right-click the "Sheet2" tab and select **Rename Sheet**. Ensure it is named **Sheet2**.
* **Set Up Headers:**
    * On **Sheet2**, click cell **A1** and type `Total Revenue`.
    * Click cell **B1** and type `Total Expenses`.
* **Calculate Total Revenue:**
    * On **Sheet2**, click cell **A2**.
    * Type the formula `=SUM(Sheet1.A:A)` (or select the specific range in Column A of Sheet1 containing the revenue data).
    * Press **Enter**.
* **Calculate Total Expenses:**
    * On **Sheet2**, click cell **B2**.
    * Type the formula `=SUM(Sheet1.B:B)` (or select the specific range in Column B of Sheet1 containing the expense data).
    * Press **Enter**.
* **Finalize:**
    * Save the document by clicking **File > Save** or pressing **Ctrl + S**.