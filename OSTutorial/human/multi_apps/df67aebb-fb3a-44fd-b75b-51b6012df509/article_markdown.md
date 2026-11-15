### Instructions for Converting DOCX References to BibTeX
1. **Extract Titles from Document:** View the opened `references.docx` in LibreOffice Writer and identify the list of research paper titles.
2. **Search on dblp:** For each paper title identified:
* Go to the browser tab with **dblp.org**.
* Enter the paper title into the search bar.
3. **Select the Published Version:** * Locate the search result that matches the title.
* **Priority Rule:** If multiple versions exist, select the entry for the formal publication (e.g., Conference, Journal, or Book Chapter) rather than the "CoRR" (arXiv) version.
4. **Export BibTeX:**
* Click on the **BibTeX** export icon/link next to the chosen entry.
* Copy the resulting BibTeX text block.
5. **Populate the Bib File:**
* Switch to the VS Code window where `/home/user/Desktop/references.bib` is open.
* Paste the copied BibTeX entry into the file.
* Ensure there is exactly **one blank line** between the end of one entry and the start of the next.
6. **Finalize:** Once all papers from the document have been processed, save the `references.bib` file.