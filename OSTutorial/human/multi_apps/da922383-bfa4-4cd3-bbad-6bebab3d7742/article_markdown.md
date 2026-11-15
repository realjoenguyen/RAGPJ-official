### Instructions for Saving Open Tabs as PDF in Ubuntu
1. **Ensure Destination Directory Exists**
Open a terminal and verify that the target directory exists. If it does not, create it using:
`mkdir -p /home/user/Documents/Blog`
2. **Access Chrome DevTools Protocol**
Since Chrome is running with remote debugging enabled on port `9222` (via `socat`), you will interface with the browser using a WebSocket client or a command-line tool like `curl` to interact with the JSON endpoints.
3. **Identify Open Tab Metadata**
Run the following command to retrieve a list of all open tabs, including their titles and `webSocketDebuggerUrl`:
`curl http://localhost:9222/json`
4. **Extract Titles and Target IDs**
From the JSON output, identify the objects corresponding to the two URLs:
* `https://lilianweng.github.io/posts/2023-06-23-agent/`
* `https://lilianweng.github.io/posts/2024-02-05-human-data-quality/`
Note the exact `title` string for each to use as the filename.
5. **Trigger Print-to-PDF for Each Tab**
For each identified tab, send a `Page.printToPDF` command through the DevTools Protocol. If using a tool like `chrome-remote-interface` or a Python script with `websockets`, call the following method:
* **Method:** `Page.printToPDF`
* **Parameters:** `{"landscape": false, "displayHeaderFooter": false, "printBackground": true}`
6. **Convert Base64 Data to PDF Files**
The browser will return the PDF content as a Base64 encoded string. Decode this string and save the resulting binary data to the designated path:
* **File 1:** `/home/user/Documents/Blog/[Title_of_First_Article].pdf`
* **File 2:** `/home/user/Documents/Blog/[Title_of_Second_Article].pdf`
7. **Verify File Integrity**
Navigate to `/home/user/Documents/Blog` and list the files to ensure the PDFs were generated correctly and reflect the blog titles accurately.