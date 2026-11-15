## Instructions for Setting Up the Web Extension Project
1. **Configure Extension Settings:**
* Navigate to the open tab at `https://webext.eu`.
* Locate the **Extension Name** field and enter `happy-extension`.
* Find the **Version** field and enter `0.0.1`.
* Ensure the **Description** field remains empty.
2. **Select Project Features:**
* Check the box or toggle for **Background Script**.
* Check the box or toggle for **Browser Action**.
* Ensure all other feature options (such as Options Page, Content Scripts, etc.) are deselected.
3. **Generate and Download:**
* Click the button to generate the project (usually labeled **Download** or **Generate Project**).
* Save the resulting `.zip` file to your `Downloads` directory.
4. **Extract Project Files:**
* Open a terminal and navigate to the directory where the file was saved.
* Execute the command to unzip the file into the target directory:
`unzip <filename>.zip -d ~/Projects/happy-extension`
* *(Note: Replace `<filename>` with the actual name of the downloaded zip file.)*
5. **Verify Setup:**
* Switch to the already open **Nautilus** (File Manager) window.
* Confirm that the `happy-extension` folder exists within `~/Projects` and contains the generated manifest and script files.