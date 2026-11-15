## Copy file to multiple directories in Unix or Linux
The trick is to use the xargs command or GNU parallel command.
### Copying one file named foo.txt to multiple directories called /tmp/1/, /tmp/2/, and /tmp/3 using xargs
The xargs command construct argument list(s) and execute utility such as cp or mv. The syntax is:
xargs \-n 1 cp \-v filename<<<"/dir1/ /dir2/ /dir3/" 
\## OR ##
echo "/dir1/ /dir2/ /dir3/" | xargs \-n 1 cp \-v filename
In this example copy the [/etc/passwd](https://www.cyberciti.biz/faq/understanding-etcpasswd-file-format/ "Understanding /etc/passwd File Format") to /tmp/1/, /tmp/2/, and $HOME/3/ folder (dir) as follows:  
`$ xargs -n 1 cp -v /etc/passwd<<<"/tmp/1/ /tmp/2/ $HOME/3/"`  
OR use the [echo command](https://bash.cyberciti.biz/guide/Echo_Command "Echo Command - Linux Bash Shell Scripting Tutorial Wiki") as follows with xargs command:  
`$ echo "/tmp/1/ /tmp/2/ $HOME/3/" | xargs -n 1 cp -v /etc/passwd`  
![Fig.01: Copy multiple files in different directories using the Linux/Unix cp command](images/How-can-I-copy-multiple-files-in-different-directories-using-the-Linux-cp-command.jpg)
Fig.01: Copy multiple files in different directories using the Linux/Unix cp command
### Copying one file named foo.txt to multiple directories called /tmp/1/, /tmp/2/, and /tmp/3 using parallel
**Prerequisite**  
By default, parallel command may not be installed on your system. Hence, use the [apk command](https://www.cyberciti.biz/faq/10-alpine-linux-apk-command-examples/ "10 Alpine Linux apk Command Examples") on Alpine Linux, dnf command/[yum command](https://www.cyberciti.biz/faq/rhel-centos-fedora-linux-yum-command-howto/ "How to use the yum command on Linux (CentOS/RHEL)") on RHEL & co, [apt command](https://www.cyberciti.biz/faq/ubuntu-lts-debian-linux-apt-command-examples/ "apt Command Examples for Ubuntu/Debian Linux")/[apt-get command](https://www.cyberciti.biz/tips/linux-debian-package-management-cheat-sheet.html "Ubuntu/Debian Linux apt-get package management cheat sheet") on Debian, Ubuntu & co, zypper command on SUSE/OpenSUSE, pacman command on Arch Linux to install the parallel.
GNU parallel is a shell tool for executing jobs in parallel using one or more computers. The syntax is:
parallel cp fileNameHere ::: /dir1/ /dir2/ /dir3/
In this example copy the [/etc/resolv.conf](https://bash.cyberciti.biz/guide//etc/resolv.conf "/etc/resolv.conf - Linux Bash Shell Scripting Tutorial Wiki") file to /tmp/1/, /tmp/2/, and $HOME/3/ directories (folders) as follows:  
`$ parallel cp -v /etc/resolv.conf ::: /tmp/1/ /tmp/2/ $HOME/3/`  
Sample outputs:
/etc/resolv.conf -> /tmp/2/resolv.conf
/etc/resolv.conf -> /tmp/1/resolv.conf
/etc/resolv.conf -> /Users/vivek/3/resolv.conf
## How to use tee command to copy file to multiple folders
Say you want to copy the [/etc/resolv.conf](https://bash.cyberciti.biz/guide//etc/resolv.conf "/etc/resolv.conf - Linux Bash Shell Scripting Tutorial Wiki") file to /tmp/1/ and /tmp/2/ folders, you run the tee command as follows:  
`$ tee /tmp/1/resolv.conf /tmp/2/resolv.conf < /etc/resolv.conf   $ tee /tmp/1/resolv.conf /tmp/2/resolv.conf < /etc/resolv.conf >/dev/null`  
You need to specify full path like /tmp/1/resolv.conf, otherwise you get the following error:
tee: /tmp/1/: Is a directory
## How to use the find command to copy files to multiple dirs simultaneously
The syntax is as follows for the find command:  
`$ find /dir1/ /dir2/ -maxdepth 0 -exec cp filename {} \;`  
To copy [/etc/hosts](https://bash.cyberciti.biz/guide//etc/hosts "/etc/hosts - Linux Bash Shell Scripting Tutorial Wiki") file simultaneously to /tmp/{1,2}/ and $HOME/3/ folders under a Linux/Unix/MacOS/FreeBSD etc, enter:
find /tmp/1/ /tmp/2/ $HOME/3/ \-maxdepth 0 \-exec cp /etc/hosts {} \\;
Sample outputs:
/etc/hosts -> /tmp/1/hosts
/etc/hosts -> /tmp/2/hosts
/etc/hosts -> /Users/vivek/3/hosts
## Shell loop example
You can [also use bash for loop as follows](https://www.cyberciti.biz/faq/bash-for-loop/):
for dest in /dir1/ /dir2/ ; do cp \-v file "$dest" ; done
for dest in /tmp/1/ /tmp2/ $HOME/3/ ; do cp \-v "/etc/resolv.conf" "$dest" ; done
## Summing up
And, that is how you copy a file to multiple folders or dirs using various Linux and Unix commands. Please read the following manual pages for more info using the [man command](https://bash.cyberciti.biz/guide/Man_command "Man command - Linux Bash Shell Scripting Tutorial Wiki") or [help command](https://bash.cyberciti.biz/guide/Help_command "help command - Linux Bash Shell Scripting Tutorial Wiki"):  
`$ man cp   $ man xargs   $ man find   $ man parallel`