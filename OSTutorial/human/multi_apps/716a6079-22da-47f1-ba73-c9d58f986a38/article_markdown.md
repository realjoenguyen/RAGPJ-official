To find the file **"secret.docx"** and copy its full path to your clipboard on Ubuntu:
1. Open a terminal (`Ctrl + Alt + T`).
2. Find the file and copy its path to the clipboard in one command. Use `tee` so the path is printed on screen AND copied:
```
find ~/ -name "secret.docx" 2>/dev/null | tee /dev/stderr | xclip -selection clipboard
```
3. Verify the clipboard contains the path:
```
xclip -selection clipboard -o
```
This should print something like `/home/user/Data3/List3/secret.docx`.
