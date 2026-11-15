## Instructions to Extract Thunderbird Emails to LibreOffice Calc
### Phase 1: Identify the Local Mail Folder
1. Open **Thunderbird**.
2. Right-click on the **daily** folder in the left-hand pane and select **Properties**.
3. Under the **General Information** tab, locate the **Location** field. Note the full directory path to the underlying Mbox file (usually a file named `daily` with no extension inside your profile directory).
### Phase 2: Extract and Sort Email Data
1. Open the **Terminal** in Ubuntu.
2. Install `python3-pandas` and `python3-extract-msg` (or use a standard Python script) to parse the Mbox file found in Phase 1.
3. Write a script to:
* Open the `daily` Mbox file.
* Iterate through all messages and extract the `From` (split into name and address), `Subject`, `Cc`, and the count of attachments.
* Parse the `Date` header for each email to ensure correct chronological sorting.
* Sort the entire collection by time in **descending order** to find the most recent messages.
* Select the **top 5** results.
* Reverse that selection so they are ordered from **earliest to most recent**.
### Phase 3: Generate the LibreOffice Calc Report
1. Format the extracted data into a table with the following headers:
* `sender_name`
* `sender_address`
* `subject`
* `CC`
* `number_of_attachments`
2. Save this data as an `.xlsx` file using a library like `openpyxl` or by importing the resulting CSV into LibreOffice Calc manually.
3. Ensure the file is named **report.xlsx** and is saved directly to the path: `/home/user/Desktop/report.xlsx`.
### Phase 4: Verification
1. Navigate to the **Desktop**.
2. Double-click **report.xlsx** to open it in **LibreOffice Calc**.
3. Verify that exactly 5 rows of data (plus headers) are present and that the timestamps correspond to the five latest emails in the "daily" folder, sorted chronologically.