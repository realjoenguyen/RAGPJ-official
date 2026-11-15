### Instructions for Exporting Web Content to Word
1. **Access the Debugging Interface**
Open your browser and navigate to `http://localhost:9222` to interface with the active Chrome instance. Select the tab displaying the Apple Human Interface Guidelines for "Searching."
2. **Extract the Specific Content**
Open the **Developer Tools (F12)** console within that tab. Execute a script to isolate the primary article body. You must identify the DOM container that starts with the "Searching" header and ends before the "Resources" section. Use `document.querySelector` to select this specific element or range of elements.
3. **Copy the HTML Source**
In the console, save the inner HTML of the identified container to a variable or copy it directly to your clipboard using the `copy()` command. Ensure you are only capturing the content within the specified bounds.
4. **Create a Temporary HTML File**
Open a terminal and create a temporary file named `temp_content.html` on your Desktop. Paste the extracted HTML content into this file and save it.
```bash
nano ~/Desktop/temp_content.html
```
5. **Convert HTML to DOCX using Pandoc**
Use the `pandoc` utility to convert the HTML file into the requested Word format. Run the following command in your terminal:
```bash
pandoc ~/Desktop/temp_content.html -o ~/Desktop/notes.docx
```
6. **Verify and Cleanup**
Open `notes.docx` from your Desktop to ensure the formatting and content range are correct. Once verified, delete the temporary HTML file:
```bash
rm ~/Desktop/temp_content.html
```