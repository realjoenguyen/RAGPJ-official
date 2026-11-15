To format a numerical value within a text string in LibreOffice Calc, you need to use the FIXED function. This allows you to specify the number of decimal places regardless of how the source cell is formatted.
The value is in cell C1, and the text formula is in cell D1. Follow these steps:
1. Select Cell D1: Click on the cell containing your text "The price is 19.5 euros."
2. Enter the Formula: Replace the existing formula with the following:
   ="The price is " & FIXED(C1; 2) & " euros."
3. Press Enter: The cell will now display "The price is 19.50 euros."
------------------------------
Key Details
* The Ampersand (&): This symbol joins (concatenates) the text parts and the function together.
* The FIXED Function: FIXED(C1; 2) formats the number from C1 to always show two decimal places, even if the number ends in zero.
* Dynamic Updating: If you change the value in C1 to a different number (e.g., 20), cell D1 will automatically update to "The price is 20.00 euros."