# Sort Data and Create a Line Chart in LibreOffice Calc
Follow these detailed steps to sort your sales data and visualize the quantity over time.
### 1. Sort Data by Column A (Date Time)
1.  Click anywhere inside your data range (e.g., cell **A1**).
2.  Go to the top menu and select **Data > Sort...**.
3.  In the **Sort Criteria** tab:
    * Under **Sort Key 1**, ensure **Date Time** (or Column A) is selected.
    * Select the **Ascending** radio button.
4.  In the **Options** tab:
    * Ensure "Range contains column labels" is checked if your data has headers.
5.  Click **OK**. Your data is now organized chronologically.
---
### 2. Create the Line Chart
1.  **Select the Data**: Highlight the **Date Time** column and the **Quantity** column. 
    * *Tip: If the columns are not next to each other, click the header of the first column, hold **Ctrl**, and then click the header of the second column.*
2.  **Insert Chart**: Go to the top menu and select **Insert > Chart...**.
3.  **Configure the Chart Wizard**:
    * **Step 1: Chart Type**: Select **Line**. Choose the "Points and Lines" variant. Click **Next**.
    * **Step 2: Data Range**: 
        * Ensure **Data series in columns** is selected.
        * Check **First row as label**.
        * Check **First column as label** (this ensures the "Date Time" values appear on the X-axis).
        * Click **Next**.
    * **Step 3: Data Series**: This section confirms your X-axis and Y-axis ranges. Click **Next**.
    * **Step 4: Chart Elements**: 
        * **Title**: Enter a name (e.g., `Sales Quantity Over Time`).
        * **X-axis**: Enter `Date Time`.
        * **Y-axis**: Enter `Quantity`.
4.  Click **Finish**.