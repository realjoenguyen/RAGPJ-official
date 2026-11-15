### Instructions for Extracting and Merging Colab Python Code
1. **Access the Colab Notebook:**
Ensure the Chrome tab for the Andrej Karpathy GPT-2 tutorial is active and fully loaded.
2. **Locate Python Code Cells:**
Scroll through the notebook to identify all executable code cells. These are identifiable by the `[ ]` play button icon to the left of the cell.
3. **Copy Code and Comments:**
* For each code cell, highlight and copy the entire contents.
* Ensure you include all `#` prefixed comments.
* **Exclude** any text within Markdown cells (the explanatory text blocks) and any multi-line docstrings intended as documentation headers.
4. **Open the Terminal:**
Launch the Ubuntu terminal application.
5. **Create and Open the Target File:**
Run the following command to create and open a new file in your Home directory using the `nano` editor:
`nano ~/gpt_dev_pure_code.py`
6. **Merge the Content:**
* Paste the copied code from the first cell into the editor.
* Add two empty lines to separate logic blocks.
* Return to the browser, copy the next code cell, and paste it into the file.
* Repeat this process until all code cells from the notebook have been appended.
7. **Finalize the File:**
* Review the file to ensure no Markdown text or unrelated headers were accidentally included.
* Save the changes by pressing `Ctrl + O`, then `Enter`.
* Exit the editor by pressing `Ctrl + X`.
8. **Verify the Output:**
Confirm the file exists in the Home directory by running:
`ls ~/gpt_dev_pure_code.py`