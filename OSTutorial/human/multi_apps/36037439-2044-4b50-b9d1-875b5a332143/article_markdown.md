### Tutorial: How to Find a Corresponding Author and Pull Up Their Profile in Ubuntu
This guide explains how to identify an author from a research paper and quickly open their profile using Google Chrome on an Ubuntu system.
#### Step 1: Identify the Corresponding Author
1. **Open the PDF**: Launch your document viewer or browser and navigate to the paper's URL.
2. **Locate Author Information**: Research papers typically list authors at the top of the first page.
3. **Find the Correspondence Marker**: Look for a specific indicator such as an asterisk (*), a dagger symbol (†), or a footnote.
4. **Check the "Correspondence" Section**: Most papers have a dedicated line or footnote stating, "Correspondence to: [Author Name]" followed by an email address. For this paper, it is explicitly stated: "Correspondence to: Tianlin (Tim) Shi".
#### Step 2: Open Google Scholar in Chrome
You can do this using either the graphical interface or the terminal in Ubuntu.
**Method A: Using the Graphical User Interface (GUI)**
1. Click the **Activities** button (or press the `Super` / `Windows` key).
2. Type "Chrome" and click the **Google Chrome** icon.
3. Go to [scholar.google.com](https://scholar.google.com).
4. Type the author's name: `Tianlin Tim Shi`.
5. Look for a profile result that matches their affiliation (e.g., **Stanford University**).
**Method B: Using the Terminal (CLI)**
If you want to quickly open the page directly from your terminal, use the following command:
```bash
google-chrome "https://scholar.google.com/citations?user=qRAQ5BsAAAAJ&hl=en"
```
*Note: If `google-chrome` is not in your path, you can use `google-chrome-stable`.*
#### Step 3: Managing Multiple Apps in Ubuntu
If you are working across multiple applications (e.g., a PDF reader and Chrome), use these Ubuntu shortcuts to improve your workflow:
* **Alt + Tab**: Quickly switch between the PDF viewer and Chrome.
* **Super + Left/Right Arrow**: Snap the PDF to one side of the screen and Chrome to the other for a split-screen view.
* **Ctrl + C / Ctrl + V**: Copy the name from the PDF and paste it into the Scholar search bar.