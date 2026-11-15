## Instructions for Processing Stock Data in Ubuntu
### 1. Export Excel Table to CSV
Since the file `stock.xlsx` is already open, use the application's interface to export the data:
* Navigate to **File > Save As** (or **Export**).
* Select **CSV (Comma delimited) (*.csv)** as the file format.
* Save the file as `stock_data.csv` in the `/home/user/Desktop/` directory.
---
### 2. Create the Python Processing Script
Open a terminal and create a script named `process_stocks.py`:
```bash
nano /home/user/Desktop/process_stocks.py
```
Paste the following logic into the script to handle the data transformation:
```python
import pandas as pd
# Load the exported CSV
df = pd.read_csv('/home/user/Desktop/stock_data.csv')
# Identify the price column (ensure the column name matches your CSV headers)
price_col = 'Price' 
# Fill missing values in the price column with the mean of that column
df[price_col] = df[price_col].fillna(df[price_col].mean())
# Calculate the median (middle value) of the prices
median_price = df[price_col].median()
# Save the median value to result.txt
with open('/home/user/Desktop/result.txt', 'w') as f:
    f.write(str(median_price))
```
---
### 3. Execute the Script
Run the script using the Python interpreter in your terminal:
```bash
python3 /home/user/Desktop/process_stocks.py
```
---
### 4. Verify the Output
Confirm the calculation was successful by viewing the generated file:
```bash
cat /home/user/Desktop/result.txt
```
