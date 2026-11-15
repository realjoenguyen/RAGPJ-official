1. Open the Terminal application (you can use the keyboard shortcut `Ctrl` + `Alt` + `T`).
2. Navigate to the Desktop directory where the folders are located by typing the following command and pressing Enter:
   `cd ~/Desktop`
3. Run the following command to recursively find all `.jpg` files within the `photos` folder and copy them to the `cpjpg` folder:
   `find photos -type f -name "*.jpg" -exec cp {} cpjpg/ \;`