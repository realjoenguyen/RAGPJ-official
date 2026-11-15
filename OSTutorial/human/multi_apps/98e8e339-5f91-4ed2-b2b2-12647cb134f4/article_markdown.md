1. **Locate and Concatenate Files**: Open a terminal and navigate to the VS Code project directory. Use the following command to combine the contents of all `.txt` files into a single temporary text file:
```bash
cat /home/user/Desktop/doc_proc/*.txt > /home/user/Desktop/temp_concat.txt
```
2. **Open with LibreOffice Writer**: Launch LibreOffice Writer by opening the temporary file from the terminal:
```bash
lowriter /home/user/Desktop/temp_concat.txt
```
3. **Select All Text**: Once the document opens, press `Ctrl + A` to highlight the entire content of the document.
4. **Set Font Size**: Locate the **Font Size** dropdown menu in the upper toolbar and set the value to **10**. Alternatively, right-click the selected text, choose **Character**, and set the size to 10 in the Font tab.
5. **Save as .docx**:
* Go to **File > Save As...** in the top menu.
* Navigate to the **Desktop** folder.
* Enter `concat.docx` as the file name.
* Select **Word 2007–365 (.docx)** from the file type dropdown menu.
* Click **Save** and confirm the format if prompted.
6. **Cleanup**: Delete the temporary text file:
```bash
rm /home/user/Desktop/temp_concat.txt
```
