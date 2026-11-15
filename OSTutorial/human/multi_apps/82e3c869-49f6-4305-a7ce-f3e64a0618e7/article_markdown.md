## Instructions for Extracting and Compressing Presenter Photos
1. **Navigate to the event folder:** Open the terminal and change your directory to the event photo location by running:
`cd "/home/user/Desktop/IDS LLM seminar/"`
2. **Create the destination directory:** Create a new folder named `presenter` within the current directory:
`mkdir presenter`
3. **Identify and move specific photos:** Open the file manager or an image viewer to manually review the images in the `IDS LLM seminar` folder. For every image that features the presenter, Tao Yu, move that file into the newly created `presenter` folder.
* *Note: If using the terminal, you can move identified files using `mv [FILENAME] presenter/`.*
4. **Verify the contents:** List the contents of the `presenter` folder to ensure all relevant images have been successfully moved:
`ls presenter`
5. **Compress the folder:** Create a zip archive of the `presenter` folder by running the following command:
`zip -r presenter.zip presenter`
6. **Confirm the archive:** Verify that `presenter.zip` has been created in the current directory:
`ls -l presenter.zip`