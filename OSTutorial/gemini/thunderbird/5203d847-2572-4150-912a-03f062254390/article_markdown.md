### Method 1: Using the Account Central Dashboard (Most Direct)

#### Step 1: Create the "Promotions" Local Folder
1. In the left folder pane, locate and right-click on **Local Folders**.
2. Click **New Folder...** from the context menu.
3. In the **New Folder** dialog:
   - Enter `Promotions` in the **Name** field.
   - Verify that **Create as a subfolder of:** is set to **Local Folders**.
   - Click **Create Folder**.

#### Step 2: Create the Message Filter
1. In the main account dashboard area, click **Manage message filters** (located under `anonym-x2024@outlook.com`).
2. In the **Message Filters** window:
   - Verify that the **Filters for:** dropdown at the top is set to `anonym-x2024@outlook.com`.
   - Click the **New...** button on the right.
3. In the **Filter Rules** window:
   - Enter a name in the **Filter Name** field (e.g., `Promotions` or `Discount`).
   - Under **Apply filter when:**, ensure **Getting New Mail** is checked (this automatically targets incoming inbox messages).
   - In the rule criteria row:
     - First dropdown: select **Subject**.
     - Second dropdown: select **contains**.
     - Text field: enter `discount`.
   - Under **Perform these actions:**:
     - Select **Move Message to** from the action dropdown.
     - Click the folder selection dropdown, navigate to **Local Folders**, and select **Promotions**.
   - Click **OK** to save the rule.
4. In the **Message Filters** window, ensure the checkbox next to the newly created filter is checked (enabled).
5. To apply the filter immediately to existing messages currently in the Inbox:
   - Ensure the dropdown at the bottom next to **Run selected filter(s) on:** is set to **Inbox** (or `Inbox on anonym-x2024@outlook.com`).
   - Highlight the filter in the list and click **Run Now**.

---

### Method 2: Using the Application Menu

#### Step 1: Create the "Promotions" Local Folder
1. In the left folder pane, right-click on **Local Folders**.
2. Select **New Folder...**.
3. Type `Promotions` in the **Name** field, confirm the parent is **Local Folders**, and click **Create Folder**.

#### Step 2: Create the Message Filter
1. Click the **Application Menu** button (the three horizontal lines `≡` located in the top-right corner of the Thunderbird window).
2. Hover over or click **Tools**, then click **Message Filters**.
3. Ensure **Filters for:** displays `anonym-x2024@outlook.com`.
4. Click **New...** to open the **Filter Rules** dialog.
5. Configure the filter:
   - **Filter Name:** Type `Promotions` (or any preferred identifier).
   - **Apply filter when:** Leave **Getting New Mail** enabled.
   - Set the condition row to: `Subject` | `contains` | `discount`.
   - Under **Perform these actions:**, set the rule to `Move Message to` and select **Local Folders** -> **Promotions**.
6. Click **OK**.
7. Verify the filter is enabled, select **Inbox** next to **Run selected filter(s) on:**, and click **Run Now** to filter existing emails in the Inbox.
