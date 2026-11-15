# Extract Unique Names in LibreOffice Calc
To extract a list of unique names while preserving the original order of their first occurrence, follow these detailed steps.
### 1. Identify the Source and Destination
1.  Locate the column **Names with Duplicates** (Column **B**).
2.  The **Unique Names** header is in Column **D** (cell D1).
---
### 2. Apply the Advanced Filter
LibreOffice Calc's Advanced Filter is the most effective tool for extracting unique records to a new location.
1.  Select all the data in the **Names with Duplicates** column, including the header (cells `B1:B18`).
2.  Go to the top menu and select **Data > More Filters > Advanced Filter...**.
---
### 3. Configure Filter Options
In the **Advanced Filter** dialog:
1.  Click the **Options** button to expand the settings.
2.  Check the box for **No duplications**.
3.  Check the box for **Copy results to...**.
4.  Click the small **Shrink** icon next to the input box under "Copy results to..." and select cell **D1** (the header of your Unique Names column).
5.  Click **OK**.
---
### 4. Verify the Results
The list in the **Unique Names** column will now contain only the first instance of every name found in the original list, maintaining their original relative order.
---
### Alternative Method (Formula)
If you prefer a dynamic formula (for LibreOffice 7.0+), you can enter this in cell **D2**:
`=UNIQUE(B2:B18)`
*Note: This will automatically "spill" the unique values down the column.*