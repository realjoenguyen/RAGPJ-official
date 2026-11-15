If you must stay inside **LibreOffice Writer**, you can use **Regular Expressions (Regex)** to strip the extra data and then sort/deduplicate.
#### Step A: Extract the Train IDs
1. Press `Ctrl + H` to open **Find & Replace**.
2. In **Find**, enter: `^[^,]+,\s*([^,]+),.*$`
> *This identifies the second field (the train ID) and ignores the rest.*
3. In **Replace**, enter: `$1`
4. Check **Regular expressions** under the "Other options" section.
5. Click **Replace All**. You now have a list of *only* train IDs.
#### Step B: Remove Duplicates
1. Select all the IDs.
2. Go to **Tools > Sort...** and click **OK** to put identical IDs next to each other.
3. Open **Find & Replace** again.
4. In **Find**, enter: `^(.*)$\n^\1$`
5. In **Replace**, enter: `$1`
6. Ensure **Regular expressions** is still checked.
7. Click **Replace All** multiple times until the message says "Search key not found." Each click removes one layer of duplicates.