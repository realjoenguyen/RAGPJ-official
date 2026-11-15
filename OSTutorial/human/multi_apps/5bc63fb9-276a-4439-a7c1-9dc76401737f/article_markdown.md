### Instructions for Processing JSON and Creating Document
---
1. **Extract and Filter Data**
* Open a **Terminal** window.
* Run the following command to extract all values associated with the "Gemini" key and save them to a temporary text file:
`grep -oP '(?<="Gemini": ")[^"]*' ~/Desktop/llm_answers.json > ~/Desktop/temp_gemini.txt`
2. **Filter for Target Keyword**
* Refine the extracted responses to keep only those containing the word "Iliad" by running:
`grep "Iliad" ~/Desktop/temp_gemini.txt > ~/Desktop/filtered_gemini.txt`
3. **Create and Format Word Document**
* Open **LibreOffice Writer**.
* Go to **Insert** > **Text from File...** and select `~/Desktop/filtered_gemini.txt`.
* Ensure each response is on a new paragraph with a blank line separating them. If the import did not automate this, use **Find & Replace** (`Ctrl + H`):
* Find: `$` (representing the end of a line)
* Replace: `\n`
* Click **Replace All** (ensure "Regular expressions" is checked under "Other options").
4. **Highlight Keyword**
* Press `Ctrl + H` to open the **Find & Replace** dialog again.
* In the **Find** box, type `Iliad`.
* Click **Find All**.
* With all instances selected, click the **Highlight Color** icon in the toolbar (usually looks like a marker) to apply a highlight.
5. **Save File**
* Go to **File** > **Save As...**.
* Navigate to the **Desktop** folder.
* Set the Name to `gemini_results.docx`.
* Select **Word 2007–365 (.docx)** from the "File Type" dropdown menu.
* Click **Save**.
6. **Cleanup**
* Delete the temporary files `temp_gemini.txt` and `filtered_gemini.txt` from your Desktop.