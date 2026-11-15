# Resize Cells and Export to PDF on One Page
To ensure your spreadsheet fits perfectly on a single page for presentation, follow these detailed steps in LibreOffice Calc.
### 1. Optimize Cell Sizes
Before adjusting the print scaling, resize your cells so the content is clear but compact.
1.  **AutoFit Column Width**: Select all columns (click the box at the top-left intersection of column letters and row numbers), then **double-click** the boundary between any two column headers.
2.  **AutoFit Row Height**: With the sheet still selected, **double-click** the boundary between any two row numbers.
---
### 2. Configure "Fit to Page" Scaling
This step ensures LibreOffice automatically shrinks the spreadsheet to fit on one sheet of paper.
1.  Go to the top menu and select **Format > Page Style...**.
2.  In the dialog box, click the **Sheet** tab.
3.  Under the **Scale** section, change the **Scaling mode** dropdown to **Fit print range(s) on number of pages**.
4.  Ensure **Number of pages** is set to `1`.
5.  Click **OK**.
---
### 3. Set Orientation (Optional)
If your table is wider than it is tall, landscape mode is better:
1.  In the same **Page Style** dialog, go to the **Page** tab.
2.  Under **Orientation**, select **Landscape**.
3.  Click **OK**.
---
### 4. Export to PDF
1.  Go to **File > Export as > Export as PDF...**.
2.  In the **PDF Options** dialog, ensure **Range** is set to "All" (or "Selection" if you only want a specific part). 
3.  Click **Export**.
4.  In the "Save" window:
    * **File Name**: Ensure it is `Resize_Cells_Fit_Page.pdf`.
    * **Location**: Select your **Home** directory (e.g., `/home/user/`).
5.  Click **Save**.