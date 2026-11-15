### 1\. Select the Target Range
-   Click and drag to select the cells from **B1 to E30**.
-   Ensure that the very first cell in your selection (B1) actually contains the data you want to copy downward.
### 2\. Select Only the Blank Cells
-   With the range still highlighted, go to the top menu and select **Edit > Go to Value...** (or press `Ctrl` + `G`).
-   In the dialog box, look for the **Select** section and choose **Blank cells**.
-   Click **OK**. Now, only the empty cells within your range should be highlighted.
### 3\. Enter the "Fill Down" Formula
-   **Do not click anywhere else** with your mouse, or you will lose the selection.
-   Look at which cell is currently "active" (usually the first blank cell in the range, like B2).
-   Type the equals sign `=` and then press the **Up Arrow** key on your keyboard.
    -   _Example:_ If you are in cell B2, the formula should look like `=B1`.
-   **Crucial Step:** Instead of just pressing Enter, hold down the **Alt** key and then press **Enter** (`Alt` + `Enter`).
    -   This "fills" the formula into every single selected blank cell simultaneously.
### 4\. Convert Formulas to Static Text (Optional but Recommended)
Right now, those cells are formulas. To make them permanent values:
-   Keep the range `B1:E30` selected.
-   Copy it (`Ctrl` + `C`).
-   Right-click and choose **Paste Special > Paste Only Text** (or press `Ctrl` + `Shift` + `V` and ensure "Formulas" is unchecked).