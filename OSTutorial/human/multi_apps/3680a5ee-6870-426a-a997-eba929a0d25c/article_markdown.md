## Merge Spreadsheet Columns via Terminal
To concatenate the contents of `file1.xlsx` and `file2.ods` into a single-column CSV and view the result, execute the following commands in your terminal:
1. **Convert the spreadsheets to plain text (CSV) format:**
```bash
libreoffice --headless --convert-to csv file1.xlsx
libreoffice --headless --convert-to csv file2.ods
```
2. **Concatenate the rows from both files into a new output file:**
```bash
paste -d '' file1.csv file2.csv > ~/Desktop/output.csv
```
3. **Open the resulting file in LibreOffice Calc:**
```bash
libreoffice --calc ~/Desktop/output.csv
```