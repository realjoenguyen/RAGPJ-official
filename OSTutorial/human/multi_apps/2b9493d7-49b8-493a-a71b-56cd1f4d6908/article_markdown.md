To force quit LibreOffice Writer on Ubuntu via the command line without restarting your system, follow these steps:
### 1. Open the Terminal
Since you have already maximized a gnome-terminal in your environment, ensure you are focused on that window.
### 2. Identify the Process
You need to find the process ID (PID) or the exact name associated with LibreOffice. Run the following command to list active LibreOffice processes:
```bash
ps aux | grep soffice
```
*Note: LibreOffice runs under the process name `soffice.bin`.*
### 3. Force Kill the Application
You have two primary options to terminate the frozen app:
**Option A: Using `pkill` (Recommended)**
This targets the process by name and is the quickest way to shut down all LibreOffice components.
```bash
pkill -9 soffice.bin
```
**Option B: Using `killall**`
Similar to pkill, this command communicates to the system to terminate every instance of the application.
```bash
killall -9 soffice.bin
```
**Option C: Using `kill` with PID**
If you prefer using the specific Process ID found in Step 2:
```bash
kill -9 [PID]
```
*(Replace `[PID]` with the actual number found in the second column of the `ps aux` output).*
---
### 4. Verify Termination
To ensure the process has successfully closed and released system resources, run:
```bash
pgrep soffice
```
If no numbers are returned, the application is completely closed, and you can safely reopen LibreOffice to attempt file recovery.