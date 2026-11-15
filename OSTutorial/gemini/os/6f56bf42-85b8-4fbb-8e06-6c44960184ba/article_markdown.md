### Method 1: Using the Terminal (Recommended)

Since the terminal is already open at the home directory (`~`):

1. **Option A: Using `xargs` (Single command)**
   Type the following command into the terminal and press **Enter**:
   ```bash
   echo dir1 dir2 dir3 | xargs -n 1 cp file1
   ```

2. **Option B: Using sequential `cp` commands**
   Alternatively, run:
   ```bash
   cp file1 dir1/ && cp file1 dir2/ && cp file1 dir3/
   ```

3. **Option C: Using a Bash loop**
   Alternatively, run:
   ```bash
   for d in dir1 dir2 dir3; do cp file1 "$d/"; done
   ```

4. *(Optional)* Verify that `file1` has been copied into each directory:
   ```bash
   ls dir1 dir2 dir3
   ```

---

### Method 2: Using the Graphical User Interface (Files / Nautilus)

1. Open the file manager by clicking the **Files** icon on the dock (left panel) or pressing the **Super** (Windows) key, typing `Files`, and pressing **Enter**.
2. In the **Home** folder:
   - Locate the file named `file1`.
   - Right-click `file1` and select **Copy** (or click `file1` and press **Ctrl + C**).
3. Copy to **dir1**:
   - Double-click the folder `dir1` to open it.
   - Right-click inside the folder window and select **Paste** (or press **Ctrl + V**).
4. Copy to **dir2**:
   - Click **Home** in the left sidebar or navigation bar.
   - Double-click the folder `dir2` to open it.
   - Right-click inside the folder and select **Paste** (or press **Ctrl + V**).
5. Copy to **dir3**:
   - Click **Home** in the left sidebar or navigation bar.
   - Double-click the folder `dir3` to open it.
   - Right-click inside the folder and select **Paste** (or press **Ctrl + V**).
