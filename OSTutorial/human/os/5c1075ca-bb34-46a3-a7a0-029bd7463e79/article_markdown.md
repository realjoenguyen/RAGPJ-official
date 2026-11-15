### Instructions for Copying Failed Notebooks
1. **Create the destination directory**:
Ensure the target folder exists by running:
`mkdir -p ./fails`
2. **Locate and copy the files**:
Use the `find` command to search the current directory tree for any files ending in `failed.ipynb` and copy them to the `./fails` directory while recreating the source path structure:
`find . -name "*failed.ipynb" -not -path "./fails/*" -exec cp --parents {} ./fails/ \;`
3. **Verify the transfer**:
List the contents of the new directory to confirm the files and their parent folders were successfully copied:
`ls -R ./fails`