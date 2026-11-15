Splitting a large textbook into individual chapters is a great way to make reading more manageable! Based on your screenshot, you already have the Table of Contents open, which gives us the exact page numbers we need.
Here is a step-by-step tutorial on how to do this in Ubuntu. I've provided two methods: a visual, click-and-drag method (Great for visual confirmation) and a terminal method (Faster once you get the hang of it).
### Method 1: Using a Graphical Tool (PDF Arranger)
PDF Arranger is a fantastic, lightweight Ubuntu app specifically designed for splitting, merging, and rearranging PDF pages.
**Step 1: Install PDF Arranger**
1. Open your terminal (`Ctrl` + `Alt` + `T`).
2. Type the following command and press **Enter**:
   ```bash
   sudo apt update && sudo apt install pdfarranger
   ```
3. Enter your password if prompted.
**Step 2: Open Your Book in the App**
1. Press your `Super` (Windows) key, search for **PDF Arranger**, and open it.
2. Drag and drop your `Spectral Graph Theory.pdf` file from your `Desktop/book` folder directly into the PDF Arranger window. You will see every page of the book laid out as thumbnails.
**Step 3: Extract and Save Chapter 2**
1. Looking at your Table of Contents, Chapter 2 ("Graph isomorphism") starts on page 18 and ends on page 28 (right before Chapter 3 starts on page 29). 
2. In PDF Arranger, click on page **18**, hold down the `Shift` key, and click on page **28** to highlight the entire chapter.
3. **Right-click** anywhere on the highlighted pages and select **Export selection...**.
4. Navigate to your `Desktop/book` folder.
5. Name the file exactly as you want: `2. Graph isomorphism.pdf`.
6. Click **Save**.
You can repeat Step 3 for the remaining chapters, using the Table of Contents to find the start and end pages.
---
### Method 2: Using the Terminal (pdftk)
If you prefer doing things quickly via command line, `pdftk` is the perfect tool.
**Step 1: Install pdftk**
Open your terminal and install the tool by running:
```bash
sudo apt update && sudo apt install pdftk
```
**Step 2: Navigate to your Book Folder**
Change your terminal's directory to where your files are located:
```bash
cd ~/Desktop/book
```
**Step 3: Extract the Chapters**
You can now extract specific page ranges and create a new file in one simple command. Based on the Table of Contents in your image, here are the commands for the next two chapters:
* **For Chapter 2 (Pages 18-28):**
    ```bash
    pdftk "Spectral Graph Theory.pdf" cat 18-28 output "2. Graph isomorphism.pdf"
    ```
* **For Chapter 3 (Pages 29-43):** *(Assuming Chapter 4 starts on page 44)*
    ```bash
    pdftk "Spectral Graph Theory.pdf" cat 29-43 output "3. Graph polynomials.pdf"
    ```
*Note: The page numbers in the book's Table of Contents might be slightly offset from the absolute PDF page numbers (for example, if the preface took up 5 pages, page "1" of the book might be page "6" of the PDF). You may need to add that offset to your numbers if that's the case!*