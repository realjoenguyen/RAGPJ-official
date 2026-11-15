Method 1: Apply globally to all accounts (Most Effective)
1. Click the hamburger menu icon (≡) in the top right corner of the Thunderbird window.
2. Click on "Settings" to open the Settings tab.
3. In the left sidebar, ensure "General" is selected.
4. Scroll to the very bottom of the page and click the "Config Editor..." button.
5. In the "Search preference name" box at the top, type `mail.server.default.applyIncomingFilters`.
6. Select the "String" radio button (this preference must be created as a String, not a Boolean).
7. Click the "+" (Add) button.
8. Type `true` into the value field.
9. Click the checkmark (Save) button.
10. Switch back to the main Mail tab at the top of the Thunderbird window.
11. Right-click the specific subfolder in the left pane where you want filters to run automatically (e.g., the "POP" subfolder).
12. Select "Properties" from the context menu.
13. Check the box for "When getting new messages for this account, always check this folder" (filters only trigger when new mail is detected, which requires this setting to be active for subfolders).
14. Click "OK".
Method 2: Apply to a specific account only
1. Click the hamburger menu icon (≡) in the top right corner.
2. Click on "Settings".
3. In the left sidebar, ensure "General" is selected.
4. Scroll to the bottom and click the "Config Editor..." button.
5. In the search box, type `mail.server.` and review the results to find the server identifier for `anonym-x2024@outlook.com` (e.g., look for `mail.server.server1.name` or `mail.server.server2.name` matching the account).
6. Once identified, clear the search box and type `mail.server.serverX.applyIncomingFilters` (replace `serverX` with the correct identifier you found, such as `server1`).
7. Select the "String" radio button.
8. Click the "+" (Add) button.
9. Type `true` into the value field.
10. Click the checkmark (Save) button.
11. Switch back to the main Mail tab.
12. Right-click your target subfolder in the left pane and select "Properties".
13. Check the box for "When getting new messages for this account, always check this folder".
14. Click "OK".
