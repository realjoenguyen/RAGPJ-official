### Instructions for Processing ECS Funding Data
---
1. **Count the ECS Documents**
* Open the **Terminal** in Ubuntu.
* Navigate to the ECS directory: `cd /home/user/Documents/Fundings/ecs`
* List and count the PDF files in the directory by executing: `ls *.pdf | wc -l`
* Note the total count for your records.
2. **Extract Data from ECS PDF Files**
* Open each PDF file in the `/home/user/Documents/Fundings/ecs` directory (e.g., `ecs15.pdf` through `ecs23.pdf`) using the **Document Viewer**.
* Locate the statistical summary tables within each document that list Hong Kong universities and their respective **funding pass rates** or "success rates" for that specific year.
* Keep these files open or jot down the percentages for each institution (e.g., HKU, CUHK, HKUST, etc.) indexed by the year indicated in the filename.
3. **Access the Reference Spreadsheet**
* Switch to the already open **LibreOffice Calc** window displaying `supported_rate.xlsx`.
* Review the existing data structure to identify where the new pass rate information should be integrated.
4. **Organize and Populate the Pass Rate Table**
* Create a new sheet or use a designated area in `supported_rate.xlsx`.
* Set up a table with **Years** (2015–2023) as the columns and **University Names** as the rows.
* Manually input the pass rate percentage found in each PDF into the corresponding cell for that university and year.
* Format the cells as percentages for clarity.
5. **Save the Results**
* Once all data from the ECS files has been transcribed into the spreadsheet, save the file via **File > Save** or `Ctrl+S`.