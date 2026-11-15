Here is a step-by-step tutorial on how to convert your receipt image into a PDF and save it to your desktop in Ubuntu. You can do this using either the Terminal (which is usually the fastest method) or the graphical interface. 
### Method 1: Using the Terminal (Recommended)
This method uses a lightweight tool called `img2pdf`, which perfectly wraps the image into a PDF without losing any quality.
**Step 1: Open the Terminal**
Press `Ctrl` + `Alt` + `T` to open your terminal.
**Step 2: Install the conversion tool**
Type the following command and press **Enter** (you may be prompted for your password):
```bash
sudo apt update && sudo apt install img2pdf
```
**Step 3: Convert and save the file**
Once installed, run the following command. Make sure to replace `your_image.jpg` with the actual filename and extension of your receipt (e.g., `.png`, `.jpeg`):
```bash
img2pdf /home/user/your_image.jpg -o /home/user/Desktop/receipt.pdf
```
Your new PDF should now be sitting right on your desktop!
---
### Method 2: Using the Graphical Interface (Image Viewer)
If you prefer not to use the command line, you can virtually "print" the image to a PDF using Ubuntu's built-in image viewer.
**Step 1: Open the Image**
Open your **Files** app, navigate to `/home/user`, and double-click your receipt image to open it in the default Image Viewer.
**Step 2: Open the Print Menu**
Press `Ctrl` + `P` on your keyboard, or click the hamburger menu (three horizontal lines) in the top right corner and select **Print**.
**Step 3: Print to File**
1. In the Print window, select **Print to File** under the "General" tab.
2. Ensure the Output format is set to **PDF**.
3. Under "File", type `receipt.pdf` as the name.
4. For the save folder, navigate to your **Desktop**.
5. Click the green **Print** button in the top right corner.