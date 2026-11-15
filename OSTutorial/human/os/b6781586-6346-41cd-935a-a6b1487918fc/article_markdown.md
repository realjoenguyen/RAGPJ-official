## How to Set the Timezone on Ubuntu
In this section, we will show step-by-step how to set the timezone on [Ubuntu](https://www.hostinger.com/au/tutorials/what-is-ubuntu) 22.04 so you can better manage your [Ubuntu VPS](https://www.hostinger.com/au/vps/ubuntu-hosting). Make sure to log in as a **root user** to perform the following actions.
### Using the Graphical User Interface (GUI)
The most convenient way to change the timezone on an Ubuntu system is via the **graphical user interface (GUI)**. Since it is accessible from the desktop, users don’t have to run any commands.
Here’s how to change the timezone using the GUI:
1.  Click on the **System** menu on the top-right corner of the screen.
2.  Select **Settings** and go to the **Date & Time** tab.
![The Date and Time menu of Ubuntu desktop](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/The-Date-Time-menu-of-Ubuntu-1024x576.png)
3.  Turn the **Automatic Time Zone** option to **OFF**. If it is **ON** and the system is connected to the internet, it will automatically set the timezone according to the user’s location.
![The Automatic Date and Time option turned off](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/The-Automatic-Date-Time-option-turned-off.png)
4.  Click on **Time Zone**.
![The date and time menu of Ubuntu with the time zone option highlighted](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/The-Date-Time-menu-of-Ubuntu-with-the-Time-Zone-option-highlighted.png)
5.  A new window will open. Select the new timezone by clicking on the map directly or using the search bar.
![Ubuntu's Time Zone map display](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/Ubuntus-Time-Zone-map-display.png)
6.  Once done, click on the **x** button to close the window.
Check the **Time Zone** box inside the **Date & Time** tab to verify if the new timezone and current date were successfully updated.
![Date Time and Time Zone in Ubuntu desktop changed](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/Date-Time-and-Time-Zone-changed.png)
### Using timedatectl (via the Command Line)
There are two ways to set up a server’s timezone in the command line – using **tzselect** or **timedatectl**. However, the first command only works to change the timezone temporarily.
If you opt for **tzselect**, the timezone will revert to the one set in the **/etc/timezone** file after a reboot. You can still use this command as an alternative way to list the timezone options on the system.
To do so, open **Terminal** or your command-line interface (CLI) and run the `tzselect` command. Then, specify the desired timezone and press **Enter.**
![List timezones option on Ubuntu terminal](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/List-timezones-option-on-Ubuntu.png)
One of the best methods to permanently change the timezone on Ubuntu 22.04 is using the `timedatectl` command. It is a Linux utility that allows users to review and change the configuration of the system clock.
In addition, the **timedatectl** command enables users to modify the system’s current time and date, set a timezone, and automatically synchronize the clock via a remote server.
Here’s how to change the timezone using this method:
1.  Open your CLI. Check the current system’s timezone by running the timedatectl command.
2.  The output below shows that the local time is set to Coordinated Universal Time (UTC).
![Output showing that the system's local timezone is set to UTC](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/The-systems-local-timezone-is-set-to-UTC.png)
3.  Find out the full name of the timezone. Usually, the naming convention uses the Region/City format. Insert the command below to see the timezone list:
timedatectl list-timezones
![List of timezones on Ubuntu terminal](https://www.hostinger.com/tutorials/wp-content/uploads/sites/2/2019/04/List-of-timezones-on-Ubuntu.png)
4.  Alternatively, combine the **timedatectl** command with the [**grep** command](https://www.hostinger.com/au/tutorials/grep-command-in-linux-useful-examples/) to filter the search using the name of a city.
timedatectl list-timezones | grep Paris
5.  Press **CTRL + C** to exit.
6.  Once you have decided which timezone to select, run the following command to make the change. Note that it will not produce any output:
sudo timedatectl set-timezone \[timezone\]
7.  Insert the command below and press **Enter** to verify the update:
timedatectl
The **time zone** and **system clock synchronized** values show that the new local time was updated successfully. The system’s timezone information is stored in the **/etc/timezone** directory, which you can also check to verify the changes.