## Instructions to Merge and Upload PDF Attachments
### 1. Extract Attachments from Thunderbird
* In the Thunderbird interface, locate the email with the subject **"Paper Recommendation"**.
* Identify the PDF attachments within this email.
* Save all these PDF files into a single local directory, for example: `~/Downloads/paper_parts/`.
### 2. Merge PDF Files via Terminal
* Open the Ubuntu **Terminal** (`Ctrl+Alt+T`).
* Navigate to the directory containing the saved PDFs:
`cd ~/Downloads/paper_parts/`
* Use the `pdfunite` tool (part of the `poppler-utils` package) to merge all PDFs into a single file named `attachment_full.pdf`. If there are many files, you can use a wildcard:
`pdfunite *.pdf attachment_full.pdf`
*Alternatively, use Ghostscript if `pdfunite` is unavailable:*
`gs -dBATCH -dNOPAUSE -q -sDEVICE=pdfwrite -sOutputFile=attachment_full.pdf *.pdf`
### 3. Upload to Google Drive
* Switch to the **Google Chrome** window already opened and logged into Google Drive.
* Navigate to the **root folder** of Google Drive.
* Click the **"+ New"** button and select **"File upload"**.
* Select the `attachment_full.pdf` file you created in `~/Downloads/paper_parts/`.
* Wait for the upload to complete to ensure the file is present in the root directory.