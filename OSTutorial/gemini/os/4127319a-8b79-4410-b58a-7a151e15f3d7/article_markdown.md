### Method 1: Using `find` and `xargs` with `wc` (Recommended)

1. Right-click any empty space inside the **project** folder in the open file manager window.
2. Click **Open in Terminal** from the context menu to launch a terminal already navigated to `/home/user/project`.
   *(Alternatively, press **Ctrl + Alt + T** to open a new terminal window, then type `cd ~/project` and press **Enter**.)*
3. In the terminal, run the following command:
   ```bash
   find . -name "*.php" | xargs wc -l
   ```
4. Press **Enter**. The terminal will list the line count for each `.php` file recursively, followed by the total line count at the bottom.
5. Leave the terminal window open to keep the result visible.

---

### Method 2: Using `find` with `-exec wc -l {} +`

1. Open the terminal in the current directory (right-click the empty space in the file manager and select **Open in Terminal**).
2. Run the following command:
   ```bash
   find . -type f -name "*.php" -exec wc -l {} +
   ```
3. Press **Enter**. This safely handles file paths with special characters or spaces and outputs the line counts along with the total sum.

---

### Method 3: Using Bash Globstar Recursion

1. Open the terminal in the current directory (right-click empty space in the file manager and select **Open in Terminal**).
2. Run:
   ```bash
   shopt -s globstar
   wc -l **/*.php
   ```
3. Press **Enter**. This enables recursive globbing across all subdirectories and displays line counts for every matching `.php` file and the total count.
