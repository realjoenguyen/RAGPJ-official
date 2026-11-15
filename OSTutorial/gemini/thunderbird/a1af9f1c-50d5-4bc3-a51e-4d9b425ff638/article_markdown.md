Method 1: Using the "Advanced config" bypass (Most effective)
1. Switch to the Thunderbird application. If the "Account Setup" tab is not already open, click the hamburger menu (≡) in the top right corner, select **Account Settings**, click **Account Actions** in the bottom left corner, and select **Add Mail Account**.
2. In the "Set Up Your Existing Email Address" screen, enter your preferred display name in the **Your full name** field.
3. Enter `anonym-x2024@outlook.com` in the **Email address** field.
4. Enter your email password in the **Password** field.
5. Click the **Configure manually** button.
6. In the **INCOMING SERVER** section, clear all text from the **Hostname** and **Username** fields so they are completely blank.
7. In the **OUTGOING SERVER** section, enter the following SMTP settings:
   - **Hostname**: `smtp-mail.outlook.com`
   - **Port**: `587`
   - **Connection security**: `STARTTLS`
   - **Authentication method**: `OAuth2` (or `Normal password`)
   - **Username**: `anonym-x2024@outlook.com`
8. Click the **Advanced config** button at the bottom of the form.
9. A "Confirm Advanced Configuration" warning prompt will appear. Click **OK** to confirm.
10. The account will be created without an incoming server configuration. You can now use the **+ New Message** (or **Write**) button to send emails.

Method 2: Creating a dummy POP3 account and disabling incoming checks
1. Switch to the Thunderbird application and open the Account Setup screen (hamburger menu ≡ -> **Account Settings** -> **Account Actions** -> **Add Mail Account**).
2. Enter your full name, `anonym-x2024@outlook.com` as the email address, and your password.
3. Click the **Configure manually** button.
4. In the **INCOMING SERVER** section, enter dummy details to bypass validation:
   - **Protocol**: `POP3`
   - **Hostname**: `localhost`
   - **Port**: `110`
   - **Connection security**: `None`
   - **Authentication method**: `Normal password`
   - **Username**: `anonym-x2024@outlook.com`
5. In the **OUTGOING SERVER** section, enter the correct SMTP settings:
   - **Hostname**: `smtp-mail.outlook.com`
   - **Port**: `587`
   - **Connection security**: `STARTTLS`
   - **Authentication method**: `OAuth2`
   - **Username**: `anonym-x2024@outlook.com`
6. Click **Advanced config** and then click **OK** on the warning prompt to force the account creation.
7. In the **Account Settings** tab that opens, locate your newly created account in the left pane and click on **Server Settings** underneath it.
8. Uncheck the boxes for **Check for new messages at startup** and **Check for new messages every X minutes**.
9. This ensures Thunderbird will never attempt to connect to the dummy incoming server, effectively making it a send-only account.
