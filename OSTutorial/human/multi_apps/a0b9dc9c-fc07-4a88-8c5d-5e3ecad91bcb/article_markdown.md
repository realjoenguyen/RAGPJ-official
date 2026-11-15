## Instructions for Backing Up Thunderbird Emails to Google Drive
1. **Locate the "Bills" Folder in Thunderbird**:
* Open the Thunderbird application.
* In the left-hand folder pane, navigate to the account containing the **Bills** folder.
* Click on the **Bills** folder to display the list of emails.
2. **Select and Export Emails**:
* Select all emails within the **Bills** folder (press `Ctrl + A`).
* Right-click on the selected messages and choose **Save As...**.
* In the file browser dialog, create a temporary local directory (e.g., `/home/user/temp_emails`) to store the exported files.
* Ensure the export format is set to **.eml**.
* Save the files. Thunderbird will automatically use the email subjects as the filenames.
3. **Prepare the Files for Upload**:
* Open a terminal window.
* Navigate to your temporary directory: `cd /home/user/temp_emails`.
* Verify that the filenames consist only of the subject lines followed by the `.eml` extension.
4. **Upload to Google Drive via Browser**:
* Switch to the Google Chrome window already logged into Google Drive.
* Navigate to the folder named **emails** (the one located in the root directory).
* Click the **+ New** button and select **File upload**, or simply drag and drop all `.eml` files from your local temporary directory into the Chrome window.
* Wait for the upload confirmation for all files.
5. **Cleanup**:
* Once the upload is verified in Google Drive, delete the temporary local directory: `rm -rf /home/user/temp_emails`.