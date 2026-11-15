Here is a step-by-step tutorial on how to accomplish this in your Ubuntu terminal. 
We will use the `find` command, which is perfect for filtering files by their modification date, alongside `tar` for compression. 
### Step 1: Open Terminal and Navigate to the Directory
First, open your terminal (`Ctrl` + `Alt` + `T`) and change your current directory to the target folder. Doing this ensures the files inside your compressed archive won't have long, messy absolute paths.
```bash
cd /tmp/test_files
```
### Step 2: Create the Destination Folders
Create the `old_files` and `new_files` directories. The `-p` flag ensures it doesn't throw an error if the folders already exist.
```bash
mkdir -p old_files new_files
```
### Step 3: Compress the 30-Day-Old Files
We will find all files that are 30 days old or older, and pipe them directly into a new `.tar.gz` compressed archive located in your `old_files` folder. 
Run this command:
```bash
find . -maxdepth 1 -type f -mtime +29 -print0 | tar -czvf old_files/archive.tar.gz --null -T -
```
* **`-maxdepth 1`**: Ensures we only look at files directly inside `/tmp/test_files` and don't accidentally dig into subdirectories.
* **`-type f`**: Ensures we only target files, not directories.
* **`-mtime +29`**: Finds files modified 30 days ago or more. *(Note: Linux calculates this in 24-hour chunks, so `+29` strictly means 30 days or older).*
* **`-print0` and `--null -T -`**: This is a safe way to pass the filenames to `tar`, ensuring that files with spaces in their names don't break the command.
### Step 4: Delete the Original Old Files
Now that the older files are safely compressed inside `old_files/archive.tar.gz`, you can remove the original loose files from the main directory:
```bash
find . -maxdepth 1 -type f -mtime +29 -delete
```
### Step 5: Move the Remaining (Newer) Files
Since the old files are gone, the only files left in `/tmp/test_files` are the ones modified within the last 29 days. You can move all of these remaining files into your `new_files` folder:
```bash
find . -maxdepth 1 -type f -exec mv {} new_files/ \;
```
---
### The All-In-One Script
If you want to do this all at once in the future, you can copy and paste this combined block:
```bash
cd /tmp/test_files && \
mkdir -p old_files new_files && \
find . -maxdepth 1 -type f -mtime +29 -print0 | tar -czvf old_files/archive.tar.gz --null -T - && \
find . -maxdepth 1 -type f -mtime +29 -delete && \
find . -maxdepth 1 -type f -exec mv {} new_files/ \;
```