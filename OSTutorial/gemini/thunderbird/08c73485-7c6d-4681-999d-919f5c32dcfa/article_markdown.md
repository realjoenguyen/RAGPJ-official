### Method 1: Enable Automatic Subfolder Filtering Globally via Config Editor (Recommended)

1. **Open Thunderbird Settings**:
   * Click the **gear icon** (Settings) at the bottom-left corner of the Thunderbird window, or click the **Application menu button (≡)** in the upper-right corner and select **Settings**.
2. **Navigate to the Config Editor**:
   * Ensure you are on the **General** tab.
   * Scroll down to the very bottom of the page.
   * Click the **Config Editor…** button.
3. **Enable Incoming Filters on Subfolders**:
   * In the **Search preference name** bar at the top of the Config Editor tab, enter:
     ```text
     mail.server.default.applyIncomingFilters
     ```
   * Below the search bar, select the **String** radio button.
   * Click the **+** (Add) button on the right.
   * Type `true` in the text field and click the **Checkmark** button (or press Enter) to save.
4. **Enable Automatic Synchronization for Non-Inbox Folders**:
   * In the Config Editor search bar, enter:
     ```text
     mail.imap.use_status_for_biff
     ```
   * If present, click the **Toggle** button to set its value to `false`.
   * In the Config Editor search bar, enter:
     ```text
     mail.server.default.autosync_offline_stores
     ```
   * If present, ensure its value is set to `true` (click the **Toggle** button if it is currently `false`).

---

### Method 2: Enable Automatic Filtering for a Specific Account and Subfolder

1. **Open Config Editor**:
   * Click the **gear icon** at the bottom-left or the **menu (≡)** > **Settings**.
   * In **General**, scroll to the bottom and click **Config Editor…**.
2. **Identify Account Server Key**:
   * Type `mail.server.` into the search bar.
   * Locate the server number (e.g., `server1`, `server2`) that corresponds to your email address (visible in preferences like `mail.server.serverX.userName` or `mail.server.serverX.hostname`).
3. **Add Account-Specific Filter Preference**:
   * In the search bar, enter (replace `serverX` with your identified server identifier, such as `server1`):
     ```text
     mail.server.serverX.applyIncomingFilters
     ```
   * Select **String**, click the **+** (Add) button, type `true`, and click the checkmark.
4. **Configure Subfolder Sync Properties**:
   * Switch back to the main Thunderbird mail tab.
   * In the left folder tree, right-click the target subfolder and select **Properties**.
   * Under the **General Information** tab, ensure the checkbox **Check this folder for new messages** is checked.
   * Click **OK**.
