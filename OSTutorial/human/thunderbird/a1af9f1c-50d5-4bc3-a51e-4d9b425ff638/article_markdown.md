# How to send email with Thunderbird without configuring an incoming email service
## Method 1: Using the "Advanced config" bypass (Most effective)
1. Switch to the Thunderbird application. If the "Account Setup" tab is not already open, click the hamburger menu (≡) in the top right corner, select Account Settings, click Account Actions in the bottom left corner, and select Add Mail Account.
2. Enter your preferred display name.
3. Enter `anonym-x2024@outlook.com`.
4. Enter your email password.
5. Click **Configure manually**.
6. Clear the incoming-server Hostname and Username fields.
7. Configure the outgoing server:
   - Hostname: `smtp-mail.outlook.com`
   - Port: `587`
   - Connection security: `STARTTLS`
   - Authentication: `OAuth2` or `Normal password`
   - Username: `anonym-x2024@outlook.com`
8. Click **Advanced config**.
9. Confirm with **OK**.
10. Use **+ New Message** or **Write** to send mail.
## Method 2: Creating a dummy POP3 account
1. Open Thunderbird account setup.
2. Enter your name, address, and password.
3. Click **Configure manually**.
4. Configure the dummy incoming server:
   - Protocol: `POP3`
   - Hostname: `localhost`
   - Port: `110`
   - Connection security: `None`
   - Authentication: `Normal password`
   - Username: `anonym-x2024@outlook.com`
5. Configure the outgoing server with the settings above.
6. Click **Advanced config**, then **OK**.
7. Open **Server Settings**.
8. Disable startup and periodic message checks.
