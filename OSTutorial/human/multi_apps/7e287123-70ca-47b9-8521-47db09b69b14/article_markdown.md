### Instructions for Organizing GRF Application Data
1. **Locate the Source Files**: Open the file manager and navigate to `/home/user/Documents/Fundings/grf`. You will find PDF files named `grf19.pdf` through `grf23.pdf`, representing the years 2019 to 2023.
2. **Extract Data for Each Year**: Open each PDF file (2019, 2020, 2021, 2022, and 2023) and locate the statistics for the **Computer Science** (or "Computer Science and Information Technology") departments across all participating schools. For each year, sum the following two values across all institutions:
* The total number of applications submitted (**#Applied**).
* The total number of applications funded/supported (**#Supported**).
3. **Calculate Success Rates**: For each year, calculate the success rate using the following formula:
$$\text{Success Rate} = \left( \frac{\text{#Supported}}{\text{#Applied}} \right) \times 100$$
Ensure the resulting value is rounded to **two decimal digits**.
4. **Create the Spreadsheet**:
* Open **LibreOffice Calc** (or your preferred spreadsheet application).
* In the first row, set the following headers:
* Column A: **Year**
* Column B: **#Applied**
* Column C: **#Supported**
* Column D: **Success Rate**
* Enter the aggregated data for the years 2019, 2020, 2021, 2022, and 2023 into the subsequent rows.
5. **Format the Table**: Ensure the "Success Rate" column is displayed as a percentage or clearly shows the two decimal places as requested (e.g., 25.45).
6. **Save the File**:
* Go to **File > Save As**.
* Set the file name to `GRF-p5y.xlsx`.
* Select the destination as `/home/user/Desktop`.
* Ensure the file format is selected as **Microsoft Excel 2007-365 (.xlsx)**.