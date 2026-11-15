## Convert Text Files to EPUB using txt2epub
### 1. Install Dependencies and Build txt2epub
Open your terminal and run the following commands to install the necessary build tools and compile the utility:
```bash
sudo apt-get update
sudo apt-get install -y make gcc libexpat1-dev
cd /home/user/Documents/Projects/OSWorld/txt2epub
make
```
### 2. Prepare the Source Files
Navigate to the novel directory and combine the individual text chapters into a single file to ensure the correct reading order:
```bash
cd "/home/user/Documents/Novels/Pass Through"
cat *.txt > "Pass Through.txt"
```
### 3. Convert to EPUB
Use the compiled `txt2epub` binary to convert the combined text file into an EPUB format, specifying the title:
```bash
/home/user/Documents/Projects/OSWorld/txt2epub/txt2epub -t "Pass Through" -o "Pass Through.epub" "Pass Through.txt"
```
### 4. Verify the Output
The file `Pass Through.epub` will now be available in the `/home/user/Documents/Novels/Pass Through` directory. You can verify its existence by running:
```bash
ls -l "Pass Through.epub"
```