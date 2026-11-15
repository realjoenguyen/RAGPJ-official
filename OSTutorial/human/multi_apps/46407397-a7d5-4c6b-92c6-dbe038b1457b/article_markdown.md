### 1. Locate and Save the Document
* Open **Thunderbird** and navigate to the **Notes** folder.
* Open the email titled **"Lecture Document"**.
* Right-click the `.docx` attachment and select **Save As** to save it to your **Downloads** or **Home** directory.
### 2. Extract Images from the `.docx` File
* Open the **Terminal**.
* Install `unzip` if not already present: `sudo apt update && sudo apt install unzip -y`.
* Navigate to the directory where you saved the file: `cd ~/Downloads`.
* Create a temporary directory: `mkdir temp_doc`.
* Extract the contents of the document (replace `filename.docx` with the actual name): `unzip filename.docx -d temp_doc`.
* The images (charts and graphs converted to images) are located in `temp_doc/word/media/`.
### 3. Rename and Prepare Files
* Navigate to the media folder: `cd temp_doc/word/media/`.
* Rename the files to sequential numbers (e.g., `1.png`, `2.png`):
```bash
count=1; for f in *; do mv "$f" "$((count++)).png"; done
```
### 4. Upload to Google Drive
* Switch to **Google Chrome** where Google Drive is already logged in.
* Navigate to the **figures** folder in your Google Drive.
* Click the **+ New** button and select **File upload**.
* Navigate to `~/Downloads/temp_doc/word/media/` in the file picker.
* Select all the numbered `.png` files and click **Open** to complete the upload.