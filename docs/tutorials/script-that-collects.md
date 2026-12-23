# Have Istota write a script that collects data

We will have Istota write a small program that fetches the weather of Lisbon once a day, adds a row to a table in our folder, and writes a short note about today. Then we make it a job that runs every morning. The model writes the program once. After that it runs without the model, costs nothing, and does the same thing each time.

You need a finished install with a working model, and the sign-in of its first user or another administrator, because only an administrator may schedule a program. Allow about half an hour.

The data comes from [Open-Meteo](https://open-meteo.com/), a weather service that needs no account and is free for private use. It learns the coordinates of Lisbon and the address of your server.

## Ask for the script

Choose **Chat** in the menu bar and send this:

> Write a Python script called weather.py in your scripts folder. Use only what comes with Python. Do not run it: programs you start in a chat cannot reach this website. I will run it as a scheduled job.
>
> It fetches this address:
> `https://api.open-meteo.com/v1/forecast?latitude=38.72&longitude=-9.14&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,sunrise,sunset&timezone=auto&past_days=6&forecast_days=1`
>
> The answer has a list for each name under "daily", with the dates under "time". The last date is today.
>
> The script keeps a table in weather.csv, directly in my own folder: the folder Users, then the value of ISTOTA_USER_ID, below the path in NEXTCLOUD_MOUNT_PATH. Read both from the environment. The columns are date, high_c, low_c, rain_mm, sunrise, sunset, in this order. There is one row for each date, oldest first. A date that is already in the table gets the new values and no second row. Rows of older dates stay.
>
> Then it writes weather-today.md in the same folder, new each time. The first line is "# Weather in Lisbon, " and today's date, like 2026-01-31. Below it are four lines, each beginning with "- ": today's high and low; today's rain; how much warmer or colder the high is than yesterday's; the time of sunrise and sunset.
>
> If the website cannot be reached, the script ends with an error and leaves both files as they were. At the end it prints one line with the number of rows in the table. Put one line at the top that says what the script does.

We say this much because other things will read these files later. The names of the files and columns must not be left to chance. The dates are those of Lisbon, so near midnight, or far from Portugal, the newest one can be a day off from yours.

When the answer says that the script is there, we look ourselves.

1. Choose **Files** in the menu bar.
2. In the list at the side, choose **Scripts**, under the bot's name.

The script **weather.py** is in the list. Open it. You do not have to understand the program. Find the address in it, and the names `weather.csv` and `weather-today.md`.

## Make it a job

1. Open **Settings** and choose **Scheduled jobs** in the list at the side.
2. Choose **New job**.
3. For **Name**, write `weather`.
4. For **Schedule**, write `10 6 * * *`. It means every day at 6:10 in your time zone.
5. For **Kind**, choose **Command**.
6. For **Command**, write this line:

   ```bash
   python3 "$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID/istota/scripts/weather.py"
   ```

   If you gave the bot another name in the setup, `istota` in the line is the name of the bot's folder under Files, My files. Write it as it is there.

7. For **Delivery**, leave **Web**. The line that the script prints then arrives in your chat.
8. Leave **Access** at **Limited**, and choose **Create job**.

The job "weather" is in the list. For up to a minute it says "Waiting for the next sync".

## Run it and be refused

1. Open the job, and choose **Run now**. A message says "weather started."
2. Wait half a minute and load the page again.

Look at the card **Network access**. Under **Refused while running** is `api.open-meteo.com`. The script knocked at that address and was not let out. A job reaches a new website only [after you allow it](../explanation/network-access.md), whoever wrote the program.

There is also a notice under the bell. It says "A scheduled job or assignment asks for access".

If the list is still empty after two minutes, open **Last error** on the job's page, copy what it says into the chat, and ask Istota to repair weather.py. The job tries again by itself. If the list is still empty five minutes after you chose **Run now**, choose it once more: before that, the job refuses.

## Let it reach one host

Choose **Add** beside `api.open-meteo.com`.

The host is now under **Approved**. This job, and no other, may exchange data with that one host. It stays allowed when the command or the script changes, until you choose **Remove** or delete the job.

Nothing else has to be done for the next run. A job that fails is started again after one minute, and once more four minutes later. So this can take up to five minutes. Load the page again now and then, until **Last success** has a time.

If it still has none after that, choose **Run now** once more.

## Look at what it made

Choose **Files**, then **My files**. Two new files are there.

- Open **weather.csv**. Below the names of the columns are seven rows: today and the six days before.
- Open **weather-today.md**. It has today's date in Lisbon in the first line and the four short lines below it. The high and low are the ones in the last row of the table.

In **Chat**, the room **general** has the line that the script printed. It says seven.

## Run it a second time

A script that runs every day must not spoil the table when it runs twice.

1. Wait until five minutes have passed since the last run. Before that, the job refuses to start.
2. On the job's page, choose **Run now**, wait half a minute, and open **weather.csv** again.

There are still seven rows, unless a new day has begun in Lisbon since the first run. Each day adds one.

## What you have now

You have a table that grows by one row a day, and a note about today that is new every morning. This is a pattern you can use again: one part writes a file, and another part reads it. Any program or question can read `weather.csv` from now on. In a month, ask in the chat which day was the warmest.

To make it about your own place, ask Istota to change the two coordinates and the name of the city in weather.py, and to delete both weather files. The next run makes them again.

To undo what we did:

- **The job and its approval:** on the job's page, choose **Delete**. What you allowed goes with it.
- **The script:** under Files, open **My files**, then the bot's folder and `scripts`, and delete `weather.py`.
- **The data:** delete `weather.csv` and `weather-today.md` under Files, My files.

From here:

- [Give Istota a project of its own](first-assignment.md)
- [Build a start page for your day](daily-dashboard.md), which reads `weather-today.md`
- [How to schedule a job](../how-to/automate/schedule-a-job.md)
