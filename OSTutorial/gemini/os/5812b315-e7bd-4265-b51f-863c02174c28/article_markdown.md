### Method 1: Command Line via Terminal (Fastest & Most Reliable)

1. **Open the Terminal:**
   * Press `Ctrl + Alt + T` to open a terminal window.

2. **Create the User Account:**
   * Run the following command to create the user `charles` with `/home/test1` assigned as the home directory without creating standard skeleton files:
     ```bash
     sudo useradd -d /home/test1 -s /bin/bash charles
     ```
   * Enter the administrative password if prompted.

3. **Set the User Password:**
   * Set the password `Ex@mpleP@55w0rd!` non-interactively using `chpasswd`:
     ```bash
     echo "charles:Ex@mpleP@55w0rd!" | sudo chpasswd
     ```

4. **Assign Ownership and Permissions to the Folder:**
   * Ensure `charles` owns `/home/test1` and has write access to it:
     ```bash
     sudo chown -R charles:charles /home/test1
     sudo chmod 755 /home/test1
     ```

---

### Method 2: Interactive Command Line (`adduser`)

1. **Open the Terminal:**
   * Press `Ctrl + Alt + T` to launch the terminal.

2. **Create the User with `adduser`:**
   * Run:
     ```bash
     sudo adduser --home /home/test1 --no-create-home charles
     ```
   * Enter your administrative password if prompted.

3. **Provide Password and Account Details:**
   * When prompted with `New password:`, type `Ex@mpleP@55w0rd!` and press `Enter`.
   * When prompted with `Retype new password:`, type `Ex@mpleP@55w0rd!` and press `Enter`.
   * Press `Enter` to skip each of the informational fields (*Full Name*, *Room Number*, *Work Phone*, *Home Phone*, *Other*).
   * Type `Y` and press `Enter` to confirm the information is correct.

4. **Set Directory Ownership:**
   * Assign directory ownership to `charles`:
     ```bash
     sudo chown -R charles:charles /home/test1
     sudo chmod 755 /home/test1
     ```
