## Instructions to Update Personal Information
* **Open the configuration file**: Use a text editor to open the `_config.yml` (or `_config.yaml`) file located in your project directory. You can do this via the terminal with the following command:
`nano ~/Code/Website/_config.yml`
* **Locate the Name field**: Scroll through the file or use a search function (in `nano`, press `Ctrl+W`) to find the key labeled `name:`.
* Change the value following the colon to `"Test Account"`.
* **Locate the Contact/Email field**: Search for the key labeled `email:`. This is typically located under a `author` or `contact` section.
* Change the value following the colon to `"Test@gmail.com"`.
* **Save and Exit**: If using `nano`, press `Ctrl+O` then `Enter` to save the changes, and `Ctrl+X` to exit the editor.
* **Verify changes**: You can confirm the update by running `grep -E "name:|email:" ~/Code/Website/_config.yml` to see the modified lines.