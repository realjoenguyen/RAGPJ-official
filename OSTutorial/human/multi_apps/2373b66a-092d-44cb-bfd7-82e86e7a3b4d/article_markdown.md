Monitoring system performance is a smart move—it’s like giving your Ubuntu machine a quick health checkup. Since you've already handled the installation of `sysstat`, we can jump straight into the data collection.
The `sar` (System Activity Reporter) command is the gold standard for this. Here is how to gather that CPU data and save it directly to your Desktop.
---
### Step 2: Enable Data Collection
By default, the `sysstat` service might not be active. Run this to ensure the collector is running in the background:
* **Command:** `echo {CLIENT_PASSWORD} | sudo -S systemctl enable --now sysstat`
### Step 3: Run the Monitor and Save Output
To capture CPU statistics every **1 second** for a total of **30 seconds** and write it to your file, use the following command:
* **Command:** `sar -u 1 30 > ~/Desktop/System_Resources_Report.txt`
### Breakdown of the Command:
| Flag/Param | Function |
| --- | --- |
| **`-u`** | Tells `sar` to report CPU utilization specifically. |
| **`1`** | The interval in seconds between each measurement. |
| **`30`** | The total number of measurements to take. |
| **`>`** | Redirects the output from the terminal screen into a file. |
| **`~/Desktop/...`** | The path to save the report to your Desktop. |
---
### Step 4: Verify the Report
Once the 30 seconds are up, you can verify the content of your new report by running:
* **Command:** `cat ~/Desktop/System_Resources_Report.txt`
> **Note:** If you are running this in a headless environment or a specific user session where `~/Desktop` doesn't exist, you may need to create the directory first or save it to your home folder (`~/`) instead.